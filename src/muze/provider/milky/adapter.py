"""Milky implementation of the ProtocolAdapter seam."""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any, AsyncIterator

from muze.config import MilkyEndpoint
from muze.provider.base import (
    Caps, NotSupported, ProtocolAdapter, ProtocolError, is_ack_timeout,
)
from muze.provider.milky.client import MilkyClient
from muze.provider.milky.models import (
    Event,
    ForwardedMessage,
    Friend,
    Group,
    GroupMember,
    HistoryResult,
    IncomingMessage,
    LoginInfo,
    SendMessageResult,
    out_forward,
    parse_segments,
)

log = logging.getLogger("muze.milky")


def _first_list(data: Any, *keys: str) -> list[dict]:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in keys:
            v = data.get(k)
            if isinstance(v, list):
                return v
    return []


def _unwrap(data: Any, *keys: str) -> Any:
    """Some implementations nest the entity (e.g. {'member': {...}})."""
    if isinstance(data, dict):
        for k in keys:
            v = data.get(k)
            if isinstance(v, dict):
                return v
    return data


def _send_result_data(data: Any) -> dict:
    """Normalize a send response into SendMessageResult input.

    LLBot accepts a send (status ok) yet returns null message_seq/time for
    some peers (live 2026-11-07: friend/3168646*** -- likely stale/non-friend
    on the protocol side). That is a DELIVERED send without a receipt, not an
    error: normalize to 0 instead of letting pydantic's ValidationError blow
    up the caller (it was neither a ProtocolError nor caught anywhere -- the
    morning broadcast 'crashed' on it three times)."""
    if not isinstance(data, dict):
        return {}
    return {
        "message_seq": data.get("message_seq") or 0,
        "time": data.get("time") or 0,
    }


class MilkyAdapter(ProtocolAdapter):
    """Talks to LLBot / Lagrange.Milky over the Milky standard interface."""

    def __init__(self, cfg: MilkyEndpoint) -> None:
        super().__init__()
        self.cfg = cfg
        self.client = MilkyClient(
            cfg.base_url,
            access_token=cfg.access_token,
            request_timeout=cfg.request_timeout,
            reconnect_interval=cfg.reconnect_interval,
        )
        self.caps = Caps()
        self.self_id = 0
        self._friend_names: dict[int, str] = {}
        self._member_names: dict[tuple[int, int], str] = {}
        self._member_lookups: dict[tuple[int, int], asyncio.Future[str]] = {}
        self._member_lists: dict[int, tuple[float, list[GroupMember]]] = {}
        self._group_names: dict[int, str] = {}
        self._connected = asyncio.Event()

    # ------------------------------------------------------------ session
    async def start(self) -> LoginInfo:
        info = await self.get_login_info()
        self.self_id = info.user_id
        await self._probe_caps()
        return info

    async def close(self) -> None:
        await self.client.close()

    @property
    def http(self) -> MilkyClient:
        """Shared HTTP client (also used for media downloads)."""
        return self.client

    # ---------------------------------------------------------- capability
    async def _probe_caps(self) -> None:
        caps = self.caps
        caps.notes.clear()
        try:
            impl = await self.client.call("get_impl_info", {})
            caps.impl_name = str(impl.get("impl_name", "")) if isinstance(impl, dict) else ""
            caps.impl_version = str(impl.get("app_version", "")) if isinstance(impl, dict) else ""
        except Exception as e:
            caps.impl_name = "unknown"
            caps.notes.append(f"impl info probe failed: {e}")

        name = (caps.impl_name or "").lower()
        if "lagrange" in name and "milky" in name:
            # Known gaps in Lagrange.Milky at time of writing.
            caps.incoming_file_segment = False
            caps.forwarded_messages = False
            caps.send_forward = False
            caps.mark_read = False
            caps.resource_temp_url = True
            caps.notes.append("Lagrange.Milky detected: file segment / forwarded / mark-read assumed missing")
        else:
            # LLBot & friends implement the full spec; verified lazily at use.
            caps.incoming_file_segment = True
            caps.forwarded_messages = True
            caps.send_forward = True
            caps.mark_read = True
            caps.resource_temp_url = True
            caps.notes.append("full-spec implementation assumed; degraded lazily on first failure")

        # Probe friend / group roaming with a harmless 1-message pull.
        friends = await self.get_friend_list()
        groups = await self.get_group_list()
        if friends:
            try:
                await self.get_history_messages("friend", friends[0].user_id, limit=1)
                caps.friend_history = True
            except ProtocolError as e:
                caps.notes.append(f"friend roaming probe failed: {e}")
        if groups:
            try:
                await self.get_history_messages("group", groups[0].group_id, limit=1)
                caps.group_history = True
            except ProtocolError as e:
                caps.notes.append(f"group roaming probe failed: {e}")

        # Probe start_message_seq support (only meaningful if history works).
        caps.history_start_seq = False
        if caps.friend_history or caps.group_history:
            peer = friends[0].user_id if friends and caps.friend_history else groups[0].group_id
            scene = "friend" if friends and caps.friend_history else "group"
            try:
                res = await self.get_history_messages(scene, peer, limit=1)
                newest = res.messages[-1].message_seq if res.messages else None
                if newest is not None:
                    await self.get_history_messages(scene, peer, start_message_seq=newest, limit=1)
                    caps.history_start_seq = True
            except ProtocolError:
                caps.history_start_seq = False
        log.info(
            "capabilities probed: friend_history=%s group_history=%s start_seq=%s file=%s",
            caps.friend_history,
            caps.group_history,
            caps.history_start_seq,
            caps.incoming_file_segment,
        )

    def _degrade(self, cap_note: str) -> None:
        self.caps.notes.append(cap_note)
        log.warning("capability degraded: %s", cap_note)

    # ------------------------------------------------------------- events
    async def events(self) -> AsyncIterator[Event]:
        async for raw in self.client.ws_events():
            try:
                ev = Event.from_raw(raw)
            except Exception as e:
                # A single malformed frame must never kill the event loop.
                # Live 2026-11-07: LLBot accepts sends to one peer with
                # status ok but null message_seq/time -- and pushes the
                # message_send echo with the same nulls; the ValidationError
                # escaped events(), ended _consume_events, took run() down
                # and the process exited three times in seven minutes.
                log.warning(
                    "unparseable event frame dropped: %s | %.200s", e, raw
                )
                continue
            if ev.event_type in ("message_receive", "message_send"):
                # Assume file segments actually arrive if one shows up.
                seg_types = {getattr(s, "type", "") for s in ev.data.segments}
                if "file" in seg_types:
                    self.caps.incoming_file_segment = True
            yield ev

    # ------------------------------------------------------------ identity
    async def get_login_info(self) -> LoginInfo:
        data = await self.client.call("get_login_info", {})
        log.debug("get_login_info raw: %r", data)
        return LoginInfo.model_validate(data or {})

    async def get_friend_list(self) -> list[Friend]:
        data = await self.client.call("get_friend_list", {})
        friends = [Friend.model_validate(x) for x in _first_list(data, "friends")]
        for f in friends:
            self._friend_names[f.user_id] = f.display
        return friends

    async def get_friend_info(self, user_id: int) -> Friend:
        data = await self.client.call("get_friend_info", {"user_id": user_id})
        f = Friend.model_validate(_unwrap(data, "friend", "user") or {})
        if f.display:
            self._friend_names[f.user_id] = f.display
        return f

    async def ensure_friend_name(self, user_id: int) -> str:
        name = self._friend_names.get(user_id)
        if name:
            return name
        try:
            f = await self.get_friend_info(user_id)
            return f.display
        except (ProtocolError, Exception) as e:
            log.debug("friend name lookup failed u=%s: %s", user_id, e)
            return ""

    async def get_group_list(self) -> list[Group]:
        data = await self.client.call("get_group_list", {})
        groups = [Group.model_validate(x) for x in _first_list(data, "groups")]
        for g in groups:
            self._group_names[g.group_id] = g.group_name
        return groups

    async def get_group_info(self, group_id: int) -> Group:
        data = await self.client.call("get_group_info", {"group_id": group_id})
        g = Group.model_validate(_unwrap(data, "group") or {})
        if g.group_name:
            self._group_names[g.group_id] = g.group_name
        return g

    async def ensure_group_name(self, group_id: int) -> str:
        name = self._group_names.get(group_id)
        if name:
            return name
        try:
            g = await self.get_group_info(group_id)
            return g.group_name
        except (ProtocolError, Exception) as e:
            log.debug("group name lookup failed g=%s: %s", group_id, e)
            return ""

    async def get_group_member_name(self, group_id: int, user_id: int) -> str:
        key = (group_id, user_id)
        cached = self._member_names.get(key)
        if cached is not None:
            return cached
        fut = self._member_lookups.get(key)
        if fut is not None:
            return await asyncio.shield(fut)
        fut = asyncio.get_running_loop().create_future()
        self._member_lookups[key] = fut
        try:
            data = await self.client.call(
                "get_group_member_info", {"group_id": group_id, "user_id": user_id}
            )
            member = GroupMember.model_validate(_unwrap(data, "member") or {})
            name = member.display
            self._member_names[key] = name
            if not fut.done():
                fut.set_result(name)
            return name
        except Exception as e:
            name = ""
            if not fut.done():
                fut.set_result(name)
            log.debug("member name lookup failed g=%s u=%s: %s", group_id, user_id, e)
            return name
        finally:
            self._member_lookups.pop(key, None)

    async def get_friend_name(self, user_id: int) -> str:
        return self._friend_names.get(user_id, "")

    MEMBER_LIST_TTL = 600  # seconds; multi-group cross-queries are repeat-heavy

    async def get_group_member_list(self, group_id: int) -> list[GroupMember]:
        """Full member roster of one group, cached MEMBER_LIST_TTL seconds.

        Cross-group queries ("which of my groups is uin X in") would otherwise
        re-pull every roster per tool call; the cache also pre-warms the
        per-member display-name cache."""
        now = time.monotonic()
        hit = self._member_lists.get(group_id)
        if hit is not None and now - hit[0] < self.MEMBER_LIST_TTL:
            return hit[1]
        data = await self.client.call("get_group_member_list", {"group_id": group_id})
        members = [GroupMember.model_validate(x) for x in _first_list(data, "members")]
        for m in members:
            if m.display:
                self._member_names[(group_id, m.user_id)] = m.display
        self._member_lists[group_id] = (now, members)
        return members

    def cached_group_name(self, group_id: int) -> str:
        return self._group_names.get(group_id, "")

    def cached_friend_name(self, user_id: int) -> str:
        return self._friend_names.get(user_id, "")

    # ----------------------------------------------------------- messaging
    async def _send_private_raw(
        self, user_id: int, segments: list[dict]
    ) -> SendMessageResult:
        data = await self.client.call(
            "send_private_message", {"user_id": user_id, "message": segments}
        )
        return SendMessageResult.model_validate(_send_result_data(data))

    async def _send_group_raw(
        self, group_id: int, segments: list[dict]
    ) -> SendMessageResult:
        data = await self.client.call(
            "send_group_message", {"group_id": group_id, "message": segments}
        )
        return SendMessageResult.model_validate(_send_result_data(data))

    _FORWARD_FAIL_STRIKES = 2       # consecutive refusals before degrading
    _FORWARD_REARM_SEC = 3600.0     # degraded: one probe attempt per hour

    async def send_forward_message(
        self,
        scene: str,
        peer_id: int,
        nodes: list[list[dict]],
        *,
        title: str = "",
        preview: list[str] | None = None,
        summary: str = "",
        prompt: str = "",
    ) -> SendMessageResult:
        """Merged-forward chain (Milky v1.2+ outbound forward segment).

        Degradation policy (live 2026-11-11: ONE network blip at 02:36 while
        the relay flapped permanently killed merged sends -- every digest
        after it arrived as separate chunk messages): a NETWORK failure says
        nothing about the capability (delivery unknown; the never-double
        policy upstream owns the follow-up) and must not degrade. An explicit
        refusal only degrades after consecutive strikes, and the marker
        re-arms for one probe per hour so a transient storm cannot disable
        chains for the whole process lifetime."""
        if not self.caps.send_forward:
            now = time.monotonic()
            if now - getattr(self, "_forward_degraded_at", 0.0) < self._FORWARD_REARM_SEC:
                raise NotSupported("forward send marked unavailable on this protocol side")
            self.caps.send_forward = True  # re-armed: this call is the probe
            self.caps.notes = [
                n for n in self.caps.notes if "forward send degraded" not in n
            ]
            self.caps.notes.append("forward send re-armed for a probe")
        seg = out_forward(
            nodes,
            user_id=self.self_id,
            sender_name="muze",
            title=title,
            preview=preview,
            summary=summary,
            prompt=prompt,
        )
        try:
            if scene == "group":
                res = await self.send_group_message(peer_id, [seg])
            else:
                res = await self.send_private_message(peer_id, [seg])
        except ProtocolError as e:
            # An ack/echo timeout says nothing about the capability: the
            # chain may be sitting in the group already, and the 2-strike
            # degradation would turn every later long message into loose
            # chunks for an hour (live 2026-11-27/28). Only an EXPLICIT
            # refusal counts, never a retcode= string alone.
            if is_ack_timeout(e) or not e.refused:
                raise
            self._forward_strikes = getattr(self, "_forward_strikes", 0) + 1
            if self._forward_strikes >= self._FORWARD_FAIL_STRIKES:
                self.caps.send_forward = False
                self._forward_degraded_at = time.monotonic()
                self._degrade(
                    f"forward send degraded after {self._forward_strikes} refusals: {e}"
                )
            raise NotSupported(str(e)) from e
        self._forward_strikes = 0
        return res

    async def send_file(self, scene: str, peer_id: int, path: str, name: str = "") -> str:
        """Real file delivery via the upload APIs (LLBot extension; Milky
        outbound segments have no file type)."""
        from muze.store.media import to_file_uri

        api = "upload_group_file" if scene == "group" else "upload_private_file"
        params: dict[str, Any] = {
            "file_uri": to_file_uri(path),
            "file_name": name or Path(path).name,
        }
        if scene == "group":
            params = {"group_id": peer_id, **params}
        else:
            params = {"user_id": peer_id, **params}
        try:
            data = await self.client.call(api, params)
        except ProtocolError as e:
            raise NotSupported(f"file upload failed: {e}") from e
        return str((data or {}).get("file_id", ""))

    async def get_history_messages(
        self,
        scene: str,
        peer_id: int,
        *,
        start_message_seq: int | None = None,
        limit: int = 30,
    ) -> HistoryResult:
        params: dict[str, Any] = {
            "message_scene": scene,
            "peer_id": peer_id,
            "limit": max(1, min(int(limit), 30)),
        }
        if start_message_seq is not None:
            params["start_message_seq"] = start_message_seq
        data = await self.client.call("get_history_messages", params)
        messages = [
            IncomingMessage.from_raw(m) for m in _first_list(data, "messages") if isinstance(m, dict)
        ]
        nxt = (data or {}).get("next_message_seq") if isinstance(data, dict) else None
        return HistoryResult(
            messages=messages,
            next_message_seq=int(nxt) if nxt is not None else None,
        )

    async def get_message(
        self, scene: str, peer_id: int, message_seq: int
    ) -> IncomingMessage | None:
        try:
            data = await self.client.call(
                "get_message",
                {"message_scene": scene, "peer_id": peer_id, "message_seq": message_seq},
            )
        except ProtocolError:
            return None
        msg = (data or {}).get("message") if isinstance(data, dict) else None
        if not isinstance(msg, dict):
            return None
        m = IncomingMessage.from_raw(msg)
        if not m.message_seq:
            m.message_seq = message_seq
        if not m.message_scene or m.message_scene == "friend":
            m.message_scene = scene  # type: ignore[assignment]
        if not m.peer_id:
            m.peer_id = peer_id
        return m

    # --------------------------------------------------------- media/files
    async def get_resource_url(self, resource_id: str) -> str:
        if not self.caps.resource_temp_url and "temp_url degraded" in "".join(self.caps.notes):
            raise NotSupported("get_resource_temp_url previously failed on this protocol side")
        try:
            data = await self.client.call("get_resource_temp_url", {"resource_id": resource_id})
            return str((data or {}).get("url", ""))
        except ProtocolError as e:
            if "not implemented" in str(e) or "404" in str(e):
                self._degrade("temp_url degraded: API missing on protocol side")
            raise

    async def get_private_file_url(self, user_id: int, file_id: str, file_hash: str) -> str:
        data = await self.client.call(
            "get_private_file_download_url",
            {
                "user_id": user_id,
                "file_id": file_id,
                "file_hash": file_hash,
            },
        )
        return str((data or {}).get("download_url", ""))

    async def get_group_file_url(self, group_id: int, file_id: str) -> str:
        data = await self.client.call(
            "get_group_file_download_url", {"group_id": group_id, "file_id": file_id}
        )
        return str((data or {}).get("download_url", ""))

    async def get_forwarded_messages(self, forward_id: str) -> list[ForwardedMessage]:
        if not self.caps.forwarded_messages:
            raise NotSupported("forwarded messages marked unavailable on this protocol side")
        try:
            data = await self.client.call("get_forwarded_messages", {"forward_id": forward_id})
        except ProtocolError as e:
            self.caps.forwarded_messages = False
            self._degrade(f"forwarded degraded: {e}")
            raise NotSupported(str(e)) from e
        out: list[ForwardedMessage] = []
        for m in _first_list(data, "messages"):
            if not isinstance(m, dict):
                continue
            m = dict(m)
            if isinstance(m.get("segments"), list):
                m["segments"] = parse_segments(m["segments"])
            out.append(ForwardedMessage.model_validate(m))
        return out

    async def mark_read(self, scene: str, peer_id: int, message_seq: int) -> None:
        if not self.caps.mark_read:
            raise NotSupported("mark-as-read unavailable on this protocol side")
        try:
            await self.client.call(
                "mark_message_as_read",
                {"message_scene": scene, "peer_id": peer_id, "message_seq": message_seq},
            )
        except ProtocolError as e:
            self.caps.mark_read = False
            self._degrade(f"mark-read degraded: {e}")
            raise
