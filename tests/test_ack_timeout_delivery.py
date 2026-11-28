"""Ack-timeout batch (live 2026-11-27/28): LLBot returned
'retcode=500 ... waitForSelfEcho timeout' / 'pmhq ws send: wait result timeout'
even though every chunk landed in the group (self-echoes in the DB). We
classified those as explicit refusals -> chunked re-send of each chunk (2
sends per try) and 5 parked retries x 4 chunks; two strikes also degraded
the merged-forward capability, so later long messages arrived as loose
separate messages instead of one chain. Fix: ack timeouts are delivery-
UNKNOWN everywhere -- no chunk fallback, no forward degradation, parked
item dropped instead of re-sent (宁可少送绝不重发)."""

import asyncio

import pytest

from muze.chatlog import ChatLog
from muze.core.service import ControlService
from muze.provider.base import NotSupported, ProtocolError, is_ack_timeout
from muze.provider.milky.adapter import MilkyAdapter
from muze.provider.milky.models import SendMessageResult
from muze.scheduler import Scheduler
from muze.store.db import open_db
from muze.store.repo import Repository


# ----------------------------------------------------------- classification
def test_ack_timeout_markers():
    assert is_ack_timeout("send_group_message: retcode=500 message=Internal error: "
                          "waitForSelfEcho timeout")
    assert is_ack_timeout("send_group_message: retcode=500 message=Internal error: "
                          "pmhq ws send: wait result timeout")
    assert not is_ack_timeout("send_group_message: retcode=500 message=Permission denied")
    assert not is_ack_timeout(ProtocolError("plain network hiccup", kind="network"))


def test_definitely_rejected_excludes_ack_timeout_even_when_labelled_refused():
    err = ProtocolError(
        "send_group_message: retcode=500 message=waitForSelfEcho timeout",
        kind="refused",  # a future/other backend may still mislabel it
    )
    assert not ControlService._definitely_rejected(err)
    assert ControlService._definitely_rejected(
        ProtocolError("send_group_message: retcode=500 message=no permission", kind="refused")
    )


def test_client_maps_ack_timeout_retcode_to_network():
    from muze.provider.milky.client import MilkyClient

    class _Resp:
        status = 200

        async def json(self, content_type=None):
            return {"status": "failed", "retcode": 500,
                    "message": "Internal error: waitForSelfEcho timeout"}

    class _Ctx:
        async def __aenter__(self):
            return _Resp()

        async def __aexit__(self, *a):
            return False

    class _Sess:
        closed = False

        def post(self, *a, **kw):
            return _Ctx()

    c = MilkyClient("http://localhost")
    c._session = _Sess()
    with pytest.raises(ProtocolError) as ei:
        asyncio.run(c.call("send_group_message", {}))
    assert ei.value.kind == "network"


# --------------------------------------------------------- forward capability
async def test_ack_timeout_never_degrades_forward_chain():
    ad = MilkyAdapter.__new__(MilkyAdapter)
    from muze.provider.base import Caps

    ad.caps = Caps()
    ad.caps.send_forward = True
    ad.self_id = 1

    async def raw(group_id, segments):
        raise ProtocolError(
            "send_group_message: retcode=500 message=waitForSelfEcho timeout",
            kind="network",
        )

    ad._send_group_raw = raw
    with pytest.raises(ProtocolError):
        await ad.send_forward_message(
            "group", 42, [[{"type": "text", "data": {"text": "x"}}]]
        )
    assert ad.caps.send_forward is True  # still merged on the next long send
    assert getattr(ad, "_forward_strikes", 0) == 0


async def test_explicit_refusal_still_degrades_forward_chain():
    ad = MilkyAdapter.__new__(MilkyAdapter)
    from muze.provider.base import Caps

    ad.caps = Caps()
    ad.caps.send_forward = True
    ad.self_id = 1

    async def raw(group_id, segments):
        raise ProtocolError("send_group_message: retcode=500 message=NotSupported",
                            kind="refused")

    ad._send_group_raw = raw
    nodes = [[{"type": "text", "data": {"text": "x"}}]]
    with pytest.raises(NotSupported):
        await ad.send_forward_message("group", 42, nodes)
    assert ad.caps.send_forward is True  # strike 1
    with pytest.raises(NotSupported):
        await ad.send_forward_message("group", 42, nodes)
    assert ad.caps.send_forward is False  # strike 2: genuine refusal degrades


# ------------------------------------------------------- parked retry dropping
class _UncertainSvc:
    _send_uncertain = False

    def __init__(self):
        self.sent = []

        class _R:
            self_id = 7

        self.runtime = _R()

    async def send_text(self, scene, peer, text):
        self.sent.append((scene, peer))
        return False


async def _park(repo, head="做梦完成：补做 1 天"):
    import json

    await repo.set_meta("pending_deliver:1", json.dumps({
        "scene": "group", "peer": 42, "text": head + " 正文……",
        "head": head, "next_at": 0, "tries": 1,
    }, ensure_ascii=False))


async def test_parked_drop_on_uncertain_delivery(tmp_path):
    conn = await open_db(str(tmp_path / "d.db"))
    repo = Repository(conn)
    await _park(repo)
    svc = _UncertainSvc()
    svc._send_uncertain = True  # ack timeout: may already be in the group
    s = Scheduler(repo, svc, ChatLog())
    s._last_delivery_try = 0
    await s._retry_pending_deliveries()
    assert await repo.get_meta("pending_deliver:1") is None
    assert len(svc.sent) == 1  # exactly one attempt, no duplicate backoff storm
    await conn.close()


async def test_parked_still_retries_explicit_failure(tmp_path):
    conn = await open_db(str(tmp_path / "d.db"))
    repo = Repository(conn)
    await _park(repo)
    svc = _UncertainSvc()  # _send_uncertain stays False: provably not delivered
    s = Scheduler(repo, svc, ChatLog())
    s._last_delivery_try = 0
    await s._retry_pending_deliveries()
    assert await repo.get_meta("pending_deliver:1") is not None  # parked, retried later
    assert len(svc.sent) == 1
    await conn.close()
