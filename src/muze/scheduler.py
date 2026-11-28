"""Scheduled tasks: fire prompts at the agent and deliver results to the
controller's control conversation.

Examples (natural language, the agent converts these via the schedule_task
tool): "两小时后给我发未读摘要" / "每 2 小时总结一次群 123" / "明早 9 点提醒我 X".

Persistence & process decoupling: task lifetime lives in the scheduled_tasks
table behind a claim/lease protocol, NOT in serve-process memory:
- firing = atomic DB claim (status 'running' + lease_until), so a second
  live scheduler sharing the DB cannot double-fire a task;
- a restart/shutdown cancels in-flight runs and RESETS their rows to
  due-now — the successor process re-runs them from scratch;
- a hard death (power loss, kill) leaves the row 'running'; the next
  process recovers expired leases at startup (or the tick claims them
  once they expire), again re-running from scratch;
- runs execute concurrently (the dawn briefing no longer queues behind a
  multi-minute nightly digest).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Awaitable, Callable

from muze.chatlog import ChatLog, epoch_iso
from muze.core.service import ControlContext, ControlService, is_llm_invocation
from muze.store.repo import Repository

log = logging.getLogger("muze.scheduler")

TICK_SECONDS = 20
LEASE_SECONDS = 15 * 60     # claim lifetime; > longest expected task run
RETRY_SECONDS = 5 * 60      # interval task transient failure -> retry delay


class Scheduler:
    def __init__(
        self,
        repo: Repository,
        service: ControlService,
        chatlog: ChatLog,
        *,
        ready: asyncio.Event | None = None,
        gate: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        self.repo = repo
        self.service = service
        self.chatlog = chatlog
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._inflight: dict[int, asyncio.Task] = {}
        # boot gate: hold the first tick until the roaming pull that recovers
        # messages missed while the process was down has finished, otherwise
        # a due digest reads a DB that still lacks them (see App._release_sched_gate)
        self._ready = ready
        # recurring gate: "may due tasks run NOW?" -- False while a roaming
        # pull is in flight (the 00:05 daily full sweep above all): the
        # nightly dream must not read a half-pulled day, it defers until the
        # pull lands (user direction 2026-11-03: 每天消息零点五分没拉完的
        # 时候做梦延期). A broken probe never stalls the schedule.
        self._gate = gate
        self._gate_stalls = 0
        # dream in-flight bookkeeping: /restart defers behind it (user
        # direction 2026-11-03: 发版要等客户端做完梦)
        self._digest_runners: dict[int, tuple[asyncio.Task, float]] = {}
        self._inflight_rows: dict[int, dict] = {}  # task_id -> claimed row

    # ------------------------------------------------------------- control
    async def start(self) -> None:
        # adopt tasks orphaned by a previous process (power loss / hard
        # kill / pre-watchdog zombie): re-run them from scratch
        recovered = await self.repo.recover_stale_running()
        for row in recovered:
            log.warning(
                "task #%s was mid-run when its process died (lease expired); re-firing from scratch",
                row["id"],
            )
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stop.set()
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        # cancel in-flight runs and hand their rows back to the pool as
        # due-NOW: the successor process (daemon relaunch after /restart,
        # or the user's start.ps1) picks them up and re-runs them from the
        # beginning — restart must not lose a task.
        #
        # Reset CAP (live 2026-11-04 06:00-07:40): a crash-looping serve
        # re-fired the interrupted morning digest on EVERY boot and the
        # 5-minute autostart watch kept resurrecting it — the user got a
        # fresh 📰 copy per cycle. An interval task may re-fire due-now at
        # most MAX_DUE_NOW_RESETS times per DAY; after that it re-anchors
        # to its natural next slot (wall-clock re-anchor for the digest/
        # morning notes, +interval otherwise).
        import time

        from muze.digest import local_date

        day = local_date()
        for task_id, runner in list(self._inflight.items()):
            if runner.done():
                continue  # finished cleanly; execute() already rescheduled it
            row = self._inflight_rows.get(task_id) or {}
            runner.cancel()
            try:
                await runner
            except (asyncio.CancelledError, Exception):
                pass
            if not runner.cancelled():
                # completed in the cancellation window: its own finish path
                # has run — resetting would duplicate the task
                continue
            resets = await self._bump_reset_count(task_id, day)
            if resets > self.MAX_DUE_NOW_RESETS and row.get("kind") == "interval":
                await self._reanchor_interrupted(task_id, row)
            else:
                await self.repo.reset_task(task_id, int(time.time()))
                log.info(
                    "task #%s interrupted by shutdown; reset to due-now (will re-run from scratch, reset %s/%s today)",
                    task_id, resets, self.MAX_DUE_NOW_RESETS,
                )
        self._inflight.clear()

    async def drain(self) -> None:
        """Wait for all in-flight runs to finish (tests / graceful paths)."""
        runners = list(self._inflight.values())
        for r in runners:
            try:
                await r
            except (asyncio.CancelledError, Exception):
                pass

    async def _loop(self) -> None:
        if self._ready is not None:
            await self._ready.wait()  # boot ordering: backfill before due tasks
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception:
                log.exception("scheduler tick failed")
            try:
                await asyncio.sleep(TICK_SECONDS)
            except asyncio.CancelledError:
                return

    async def tick(self) -> int:
        await self._retry_pending_deliveries()
        if not await self._gate_ok():
            self._gate_stalls += 1
            # first miss + every ~5min: visible in the log, not every 20s
            if self._gate_stalls == 1 or self._gate_stalls % 15 == 0:
                log.info(
                    "scheduler tick deferred (%s): protocol side down or message pull still running",
                    self._gate_stalls,
                )
            return 0
        self._gate_stalls = 0
        rows = await self.repo.claim_due_tasks(LEASE_SECONDS)
        for row in rows:
            if row["id"] in self._inflight:
                continue
            runner = asyncio.create_task(self._run(row))
            self._inflight[row["id"]] = runner
            self._inflight_rows[row["id"]] = row
            if row.get("note") == self.DIGEST_NOTE:
                self._digest_runners[row["id"]] = (runner, time.time())

            def _done(_t, _id=row["id"]):
                self._inflight.pop(_id, None)
                self._digest_runners.pop(_id, None)
                self._inflight_rows.pop(_id, None)

            runner.add_done_callback(_done)
        return len(rows)

    async def _gate_ok(self) -> bool:
        if self._gate is None:
            return True
        try:
            return bool(await self._gate())
        except Exception:
            log.exception("scheduler gate probe failed; allowing the tick")
            return True

    # ------------------------------------------------------ dream in flight
    MAX_DUE_NOW_RESETS = 2  # per task per day; then re-anchor (anti spam)

    async def _bump_reset_count(self, task_id: int, day: str) -> int:
        """How many times this task was reset to due-now today (after this bump)."""
        key = f"task_resets:{task_id}:{day}"
        try:
            n = int((await self.repo.get_meta(key) or "0")) + 1
            await self.repo.set_meta(key, str(n))
        except Exception:
            return 1
        return n

    async def _reanchor_interrupted(self, task_id: int, row: dict) -> None:
        """Cap reached: park the task at its natural next slot instead of
        due-now. A crash-loop must not re-deliver the morning digest on
        every boot (live 2026-11-04: ~19 📰 copies)."""
        import time

        try:
            if row.get("note") in (self.DIGEST_NOTE, self.MORNING_NOTE):
                from muze.digest import next_run_for_hhmm

                hhmm = (
                    self.service.cfg.digest.morning_at
                    if row.get("note") == self.MORNING_NOTE
                    else self.service.cfg.digest.at
                )
                nxt = next_run_for_hhmm(hhmm)
            else:
                nxt = int(time.time() + int(row.get("interval_sec") or 3600))
            await self.repo.finish_task(
                task_id, "active",
                f"interrupted {self.MAX_DUE_NOW_RESETS}+x today; re-anchored to the next slot "
                "to stop the crash-loop re-delivery",
                next_run_at=nxt,
            )
            log.warning(
                "task #%s interrupted again (cap reached); re-anchored to %s — no more due-now re-fires today",
                task_id, nxt,
            )
        except Exception:
            log.exception("re-anchor of task #%s failed; falling back to due-now", task_id)
            await self.repo.reset_task(task_id, int(time.time()))

    def digest_runner(self) -> asyncio.Task | None:
        """The in-flight nightly-dream task, if one is running right now."""
        for runner, _t0 in self._digest_runners.values():
            return runner
        return None

    def digest_running_sec(self) -> float:
        """How long the current dream has been running; 0 = not running."""
        now = time.time()
        return max((now - t0) for _r, t0 in self._digest_runners.values()) if self._digest_runners else 0.0

    async def _run(self, row: dict) -> None:
        try:
            await self.execute(row)
        except asyncio.CancelledError:
            raise  # stop() resets the row after awaiting us
        except Exception:
            log.exception("task #%s runner crashed; retrying from scratch", row["id"])
            import time

            await self.repo.reset_task(row["id"], int(time.time() + RETRY_SECONDS))

    # ------------------------------------------------------------- create
    def resolve_delivery(self, ctx: ControlContext) -> tuple[str, int]:
        """Pick the control conversation a task's result should go to."""
        if ctx.qq_reachable:
            return ctx.scene, ctx.peer_id
        cfg = self.service.cfg
        if cfg.control.control_group:
            return "group", cfg.control.control_group
        if cfg.control.controller:
            return "friend", cfg.control.controller[0]
        return "", 0

    async def create(
        self,
        *,
        prompt: str,
        at_ts: int | None = None,
        delay_sec: int | None = None,
        interval_sec: int | None = None,
        ctx: ControlContext | None = None,
        created_by: str = "agent",
        note: str = "",
    ) -> dict:
        import time

        if interval_sec:
            kind, next_at = "interval", int(time.time() + interval_sec)
        elif at_ts is not None:
            kind, next_at = "once", int(at_ts)
        elif delay_sec is not None:
            kind, next_at = "once", int(time.time() + delay_sec)
        else:
            raise ValueError("need one of at_ts / delay_sec / interval_sec")
        if next_at < time.time() - 5:
            raise ValueError("scheduled time is in the past")

        ctx = ctx or ControlContext(source="system", chat_key="system", scene="", peer_id=0)
        scene, peer = self.resolve_delivery(ctx)
        if not scene:
            raise ValueError("无可用的控制会话（请配置 control.controller 或 control.control_group）")

        task_id = await self.repo.create_task(
            kind, prompt, scene, peer, next_at, interval_sec, created_by, note
        )
        self.chatlog.log.info(
            "TASK create| #%s %s next=%s -> %s/%s | %s",
            task_id, kind, epoch_iso(next_at), scene, peer, prompt[:120],
        )
        return await self.repo.get_task(task_id)

    # ------------------------------------------------------------- builtin
    DIGEST_NOTE = "builtin:daily-digest"
    MORNING_NOTE = "builtin:morning-digest"

    async def ensure_daily_digest(self) -> int | None:
        """Idempotently create the nightly digest ("dream") task."""
        if not self.service.cfg.digest.enabled:
            return None
        rows = await self.repo.list_tasks()
        if any(r.get("note") == self.DIGEST_NOTE and r["status"] == "active" for r in rows):
            return None
        from muze.digest import next_run_for_hhmm

        cfg = self.service.cfg
        next_at = next_run_for_hhmm(cfg.digest.at)
        ctx = ControlContext(source="system", chat_key="system", scene="", peer_id=0)
        scene, peer = self.resolve_delivery(ctx)
        if not scene:
            log.warning("digest task not created: no control conversation configured")
            return None
        task_id = await self.repo.create_task(
            "interval",
            "/dream night",
            scene,
            peer,
            next_at,
            86400,
            "builtin",
            self.DIGEST_NOTE,
        )
        log.info("daily digest task #%s created, next run per cfg.digest.at", task_id)
        return task_id

    async def ensure_morning_digest(self) -> int | None:
        """Idempotently create the dawn briefing task. Delivery fans out to
        the morning audience (digest.morning_targets, or all controllers +
        the control group) instead of the task's single control row."""
        cfg = self.service.cfg
        if not (cfg.digest.enabled and cfg.digest.morning_enabled):
            return None
        rows = await self.repo.list_tasks()
        if any(r.get("note") == self.MORNING_NOTE and r["status"] == "active" for r in rows):
            return None
        from muze.digest import next_run_for_hhmm, resolve_morning_targets

        if not resolve_morning_targets(cfg):
            log.warning("morning briefing task not created: no delivery target")
            return None
        next_at = next_run_for_hhmm(cfg.digest.morning_at)
        ctx = ControlContext(source="system", chat_key="system", scene="", peer_id=0)
        scene, peer = self.resolve_delivery(ctx)
        task_id = await self.repo.create_task(
            "interval",
            "/dream morning",
            scene or "friend",
            peer,
            next_at,
            86400,
            "builtin",
            self.MORNING_NOTE,
        )
        log.info(
            "morning briefing task #%s created (at %s, fan-out delivery)",
            task_id, cfg.digest.morning_at,
        )
        return task_id

    # ------------------------------------------------------------- execute
    async def execute(self, row: dict) -> None:
        task_id = row["id"]
        prompt = row["prompt"]
        # Natural-language tasks (the documented norm for agent-made tasks)
        # must reach the AGENT, not the command parser: without this a
        # prompt like "重试语音转写：用 transcribe_voice ..." fell through
        # execute() as "neither command nor ::" and the help text got
        # delivered verbatim into the control chat.
        pfx = getattr(self.service.cfg.llm, "prefix", "::")
        is_cmd = prompt.startswith("/") or (prompt.startswith(".") and len(prompt) > 1)
        if not is_cmd and not is_llm_invocation(prompt, pfx):
            prompt = f"{pfx} {prompt}"
        log.info("task #%s firing: %s", task_id, prompt[:120])
        ctx = ControlContext(
            source="system",
            chat_key=f"task:{task_id}",
            scene=row["control_scene"],
            peer_id=row["control_peer_id"],
            user_label=f"scheduler#{task_id}",
            auto_confirm=False,
        )
        try:
            outcome = await self.service.execute(prompt, ctx)
            result_text = outcome.text or "(无输出)"
            if row.get("note") == self.MORNING_NOTE:
                # dawn briefing: fan out to the whole morning audience
                # (admins + admin groups) instead of the single control row
                sent, failed = await self.service.morning_broadcast(result_text)
                log.info(
                    "task #%s morning briefing delivered: %s ok, %s failed",
                    task_id, sent, failed,
                )
                result_text = f"晨报已推送 {sent} 个目标" + (f"（{failed} 个失败）" if failed else "")
            else:
                skip_deliver = (
                    row.get("note") == self.DIGEST_NOTE
                    and not self.service.cfg.digest.deliver
                )
                if not skip_deliver:
                    delivered = await self.service.deliver(ctx, outcome)
                    if not delivered:
                        await self._queue_delivery_retry(task_id, ctx.scene, ctx.peer_id, result_text)
                        result_text += "\n（投递失败，已排队重试）"
        except Exception as e:
            log.exception("task #%s execution failed", task_id)
            if row["kind"] == "interval":
                # transient failure (LLM hiccup, milky drop): an interval
                # task must NOT die — a single error used to flip the
                # nightly digest to status='error' forever. Retry soon.
                import time

                retry_at = int(time.time() + RETRY_SECONDS)
                await self.repo.finish_task(
                    task_id, "active", f"执行失败将重试: {e}", next_run_at=retry_at
                )
                log.info("task #%s interval failed; retry at %s", task_id, epoch_iso(retry_at))
            else:
                await self.repo.finish_task(task_id, "error", f"执行失败: {e}")
            return

        if row["kind"] == "interval":
            import time

            note = row.get("note") or ""
            if note in (self.DIGEST_NOTE, self.MORNING_NOTE):
                # re-anchor to the configured wall-clock slot instead of
                # fire_time + 24h: a missed slot (box powered off overnight,
                # live incident 2026-10-17/18) fires as a catch-up on boot
                # and would otherwise DRIFT to "boot time + 24h" forever;
                # long digest runtimes also no longer slide the slot
                from muze.digest import next_run_for_hhmm

                hhmm = (
                    self.service.cfg.digest.morning_at
                    if note == self.MORNING_NOTE
                    else self.service.cfg.digest.at
                )
                nxt = next_run_for_hhmm(hhmm)
            else:
                nxt = int(time.time() + int(row["interval_sec"] or 0))
            await self.repo.finish_task(task_id, "active", result_text, next_run_at=nxt)
            log.info("task #%s rescheduled to %s", task_id, epoch_iso(nxt))
        else:
            await self.repo.finish_task(task_id, "done", result_text)

    # ------------------------------------------------- delivery retry
    DELIVERY_RETRY_SEC = 60.0
    DELIVERY_KEY = "pending_deliver:"
    DELIVERY_MAX_TRIES = 12  # ~1h-capped backoff: a day of parking is enough

    @staticmethod
    def _delivery_head(text: str) -> str:
        """Content fingerprint for the delivery-evidence probe: the first
        non-empty line's first 16 chars (the chain title is the first 24, so
        a chain echo's raw payload also contains this)."""
        for ln in (text or "").splitlines():
            if ln.strip():
                return ln.strip()[:16]
        return ""

    async def _queue_delivery_retry(
        self, task_id: int, scene: str, peer_id: int, text: str
    ) -> None:
        """A failed delivery must not be forgotten: park the text and let the
        tick loop re-send it. Live incident 2026-10-24: the nightly digest hit
        'retcode=500 PMHQ send failed', the warning was swallowed and the task
        rescheduled to the next day as if it had been delivered."""
        if not scene or not peer_id or not text:
            return
        payload = {
            "scene": scene,
            "peer": int(peer_id),
            "text": text,
            "head": self._delivery_head(text),
            "next_at": int(time.time() + self.DELIVERY_RETRY_SEC),
            "tries": 0,
        }
        await self.repo.set_meta(
            f"{self.DELIVERY_KEY}{task_id}", json.dumps(payload, ensure_ascii=False)
        )
        log.warning("task #%s delivery failed; parked for retry", task_id)

    async def _retry_pending_deliveries(self) -> None:
        now = time.time()
        if now - getattr(self, "_last_delivery_try", 0.0) < self.DELIVERY_RETRY_SEC:
            return
        self._last_delivery_try = now
        sender = getattr(self.service, "send_text", None)
        if sender is None:
            return
        try:
            rows = await self.repo.list_meta_prefix(self.DELIVERY_KEY)
        except Exception:
            log.exception("pending delivery scan failed")
            return
        self_id = int(getattr(getattr(self.service, "runtime", None), "self_id", 0) or 0)
        for key, raw in rows:
            try:
                payload = json.loads(raw)
            except Exception:
                await self.repo.del_meta(key)
                continue
            if int(payload.get("next_at") or 0) > now:
                continue
            # never-double guard (live 2026-11-07: every parked retry of the
            # dream digest re-delivered it -- each "failed" send had actually
            # landed with only the response lost). The protocol side echoes
            # the bot's own sends back into the store; matching evidence means
            # delivered, drop instead of re-send.
            head = str(payload.get("head") or "") or self._delivery_head(
                payload.get("text") or ""
            )
            if head and self_id:
                try:
                    seen = await self.repo.delivery_evidence_seen(
                        payload["scene"], int(payload["peer"]), self_id, head,
                        int(now - 24 * 3600),
                    )
                except Exception:
                    log.debug("delivery evidence probe failed", exc_info=True)
                    seen = False
                if seen:
                    await self.repo.del_meta(key)
                    log.warning(
                        "parked delivery %s: delivery evidence in store; dropping", key
                    )
                    continue
            if int(payload.get("tries") or 0) >= self.DELIVERY_MAX_TRIES:
                await self.repo.del_meta(key)
                log.warning(
                    "parked delivery %s: gave up after %s tries (content stays in the dream archive)",
                    key, payload["tries"],
                )
                continue
            try:
                ok = await sender(payload["scene"], int(payload["peer"]), payload["text"])
            except Exception as e:
                log.warning("parked delivery %s send raised: %s", key, e)
                ok = False
            if not ok and getattr(
                getattr(sender, "__self__", None), "_send_uncertain", False
            ):
                # ack/echo timeout: the text may ALREADY be in the group
                # (live 2026-11-27/28: 5 parked retries x 4 chunks each).
                # Retrying past the 10-min fingerprint window is exactly
                # what the never-double rule forbids: assume delivered.
                await self.repo.del_meta(key)
                log.warning(
                    "parked delivery %s: delivery uncertain (ack timeout); "
                    "assuming landed, dropping -- never re-send", key
                )
                continue
            if ok:
                await self.repo.del_meta(key)
                log.info("parked delivery %s re-sent", key)
            else:
                payload["tries"] = int(payload.get("tries") or 0) + 1
                payload["next_at"] = int(
                    now + min(3600.0, self.DELIVERY_RETRY_SEC * (2 ** payload["tries"]))
                )
                await self.repo.set_meta(key, json.dumps(payload, ensure_ascii=False))
                log.warning(
                    "parked delivery %s still failing (try %s)", key, payload["tries"]
                )

    # -------------------------------------------------------------- status
    def status(self) -> dict:
        return {
            "running": bool(self._task and not self._task.done()),
            "inflight": sorted(self._inflight),
        }
