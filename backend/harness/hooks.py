"""Turn hooks on and off, and run them once per event."""

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from backend.shared.models import (
    Harness,
    HarnessApproval,
    HarnessChat,
    HarnessHook,
    HarnessHookRun,
    HarnessVersion,
)

from . import bundle, claude_client, sandbox
from .errors import ServiceError
from .folders import check_input_dir
from .schedule import DEFAULT_ZONE, local

log = logging.getLogger(__name__)

TICK_SECONDS = 20
GRACE = timedelta(minutes=10)  # later than this counts as missed, for example after sleep
QUEUE_LIMIT = timedelta(hours=1)
WAIT_LIMIT = timedelta(hours=24)
MAX_MISSED = 5
SHOWN_RUNS = 5
READ_RUNS = 30
# The user decides whether these run again.
RERUN = ("missed", "failed", "cancelled", "interrupted", "expired")
OPEN = ("running", "waiting")
# Shown even when newer runs exist, because something still has to happen.
UNSETTLED = ("queued", "missed", *OPEN)


class Hooks:
    """One loop per process. All state is in the database, so a restart loses no event."""

    def __init__(self, service):
        self.service = service
        self.sessions = service.sessions
        self.wake = asyncio.Event()
        self.now = lambda: datetime.now(UTC).replace(tzinfo=None)
        self._loop: asyncio.Task | None = None
        # Starting a run and turning a hook off must not pass each other.
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        async with self.sessions() as db:
            for old, new, reason in (
                ("running", "interrupted", "앱이 다시 시작되어 중단되었습니다."),
                ("queued", "missed", "대기하는 동안 앱이 꺼졌습니다."),
            ):
                await db.execute(
                    update(HarnessHookRun)
                    .where(HarnessHookRun.status == old)
                    .values(status=new, reason=reason, changed_at=self.now())
                )
            await db.commit()
        self._loop = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._loop:
            self._loop.cancel()
            await asyncio.gather(self._loop, return_exceptions=True)

    async def _run(self) -> None:
        while True:
            self.wake.clear()
            try:
                await self.tick()
            except Exception:
                log.exception("hook loop failed")
            try:
                await asyncio.wait_for(self.wake.wait(), TICK_SECONDS)
            except TimeoutError:
                pass

    async def tick(self) -> None:
        await self._collect_due()
        await self._expire()
        await self._start_next()

    # --- events ------------------------------------------------------------

    async def deliver(
        self,
        hook: HarnessHook,
        event_key: str,
        due_at: datetime,
        input_dir: str,
        missed: str | None = None,
    ) -> bool:
        """Record an event once. Returns False when the same event was already recorded."""
        async with self._lock, self.sessions() as db:
            if (await db.get(HarnessHook, hook.id)).status != "active":
                return False
            waiting = await db.scalar(
                select(HarnessHookRun.id).where(
                    HarnessHookRun.hook_id == hook.id, HarnessHookRun.status == "queued"
                )
            )
            status, reason = ("missed", missed) if missed else ("queued", None)
            if waiting and not missed:
                status, reason = "skipped", "이미 대기 중인 실행이 있어 건너뛰었습니다."
            db.add(
                HarnessHookRun(
                    hook_id=hook.id,
                    event_key=event_key,
                    due_at=due_at,
                    status=status,
                    reason=reason,
                    input_dir=input_dir,
                    changed_at=self.now(),
                )
            )
            try:
                await db.commit()
            except IntegrityError:
                return False
        self.wake.set()
        return True

    async def _collect_due(self) -> None:
        now = self.now()
        async with self.sessions() as db:
            query = select(HarnessHook).where(
                HarnessHook.status == "active", HarnessHook.next_run_at <= now
            )
            due = (await db.scalars(query)).all()
        for hook in due:
            try:
                await self._collect(hook, now)
            except Exception:
                log.exception("hook events could not be recorded")  # the others still count

    async def _collect(self, hook: HarnessHook, now: datetime) -> None:
        """Record every time that has come since the last look, and set the next one."""
        try:
            _, definition = await self._definition(hook)
        except (bundle.HarnessError, ServiceError) as exc:
            why = f"승인한 하네스를 읽지 못해 자동 실행을 일시정지했습니다. {exc}"
            at = hook.next_run_at
            await self.deliver(hook, at.isoformat(), at, hook.input_dir, why)
            await self._move_on(hook, status="paused", next_run_at=None)
            log.error("hook paused: %s", exc)
            return
        times, moment = [], hook.next_run_at
        while moment <= now:
            times.append(moment)
            moment = _next(definition, moment)
        for at in times[-MAX_MISSED:]:
            late = "예약 시각에 앱이 꺼져 있었거나 Mac이 잠자고 있었습니다."
            if len(times) > MAX_MISSED and at is times[-1]:
                late += f" 앞선 {len(times) - MAX_MISSED}건은 목록에 남기지 않았습니다."
            missed = late if now - at > GRACE else None
            await self.deliver(hook, at.isoformat(), at, hook.input_dir, missed)
        await self._move_on(hook, next_run_at=moment)

    async def _move_on(self, hook: HarnessHook, **values) -> None:
        """Change a hook only if it is still as it was read. The user may have changed it."""
        async with self.sessions() as db:
            await db.execute(
                update(HarnessHook)
                .where(
                    HarnessHook.id == hook.id,
                    HarnessHook.status == "active",
                    HarnessHook.next_run_at == hook.next_run_at,
                )
                .values(**values)
            )
            await db.commit()

    async def after_run(self, chat: HarnessChat, run_id: uuid.UUID) -> None:
        """Queue the after-run hooks of a finished run. Runs started by a hook never add more."""
        if chat.state.get("hook"):
            return
        async with self.sessions() as db:
            query = select(HarnessHook).where(
                HarnessHook.version_id == chat.version_id,
                HarnessHook.kind == "after_run",
                HarnessHook.status == "active",
            )
            hooks = (await db.scalars(query)).all()
        for hook in hooks:
            await self.deliver(hook, str(run_id), self.now(), chat.input_dir)

    async def resumed(self, chat_id: uuid.UUID) -> bool:
        """Mark an open run of a hook as running, for example after the user answered."""
        async with self.sessions() as db:
            changed = await db.execute(
                update(HarnessHookRun)
                .where(HarnessHookRun.chat_id == chat_id, HarnessHookRun.status.in_(OPEN))
                .values(status="running", changed_at=self.now())
            )
            await db.commit()
            return changed.rowcount > 0

    async def finished(self, chat_id: uuid.UUID, status: str, reason: str | None) -> None:
        """Follow the run of a hook's own chat, also when the user answers a question there."""
        same = ("failed", "cancelled", "interrupted")
        ended = {"completed": "done"} | {name: name for name in same}
        async with self.sessions() as db:
            await db.execute(
                update(HarnessHookRun)
                .where(HarnessHookRun.chat_id == chat_id, HarnessHookRun.status.in_(OPEN))
                .values(status=ended.get(status, "waiting"), reason=reason, changed_at=self.now())
            )
            await db.commit()

    async def _expire(self) -> None:
        async with self.sessions() as db:
            query = select(HarnessHookRun).where(
                HarnessHookRun.status == "waiting",
                HarnessHookRun.changed_at < self.now() - WAIT_LIMIT,
            )
            for row in (await db.scalars(query)).all():
                if self.service.running(row.chat_id):
                    continue
                row.status, row.changed_at = "expired", self.now()
                row.reason = "24시간 동안 답이 없어 끝냈습니다."
                await _expire_approvals(db, [row.chat_id])
                await db.commit()
                await self.service.record(
                    row.chat_id, "run_failed", {"status": "expired", "message": row.reason}
                )

    # --- runs --------------------------------------------------------------

    def paused(self) -> asyncio.Lock:
        """Hold this and no hook starts or changes."""
        return self._lock

    async def _start_next(self) -> None:
        """Start one waiting run when nothing else is running."""
        if self.service.tasks:
            return  # the end of any run wakes the loop
        async with self.sessions() as db:
            query = (
                select(HarnessHookRun)
                .where(HarnessHookRun.status == "queued")
                .order_by(HarnessHookRun.changed_at)
                .limit(1)
            )
            row = await db.scalar(query)
        if row is None:
            return
        if self.now() - row.changed_at > QUEUE_LIMIT:
            await self._end(row.id, "missed", "대기 시간이 1시간을 넘었습니다.")
            self.wake.set()
            return
        login = await claude_client.login_problem()
        if login == "login_slow":
            return  # try again at the next tick
        if problem := (login and claude_client.MESSAGES[login]) or await sandbox.problem():
            await self._end(row.id, "missed", problem)
            self.wake.set()
            return
        async with self._lock:
            try:
                await self._start(row)
            except Exception as exc:
                known = isinstance(exc, (bundle.HarnessError, ServiceError))
                if not known:
                    log.exception("hook run could not start")
                reason = str(exc) if known else "예상하지 못한 오류로 시작하지 못했습니다."
                await self._end(row.id, "failed", reason)
                self.wake.set()

    async def _start(self, row: HarnessHookRun) -> None:
        async with self.sessions() as db:
            row = await db.get(HarnessHookRun, row.id)
            hook = await db.get(HarnessHook, row.hook_id)
            owner = await db.get(Harness, hook.harness_id)
        if row.status != "queued" or self.service.tasks:
            return
        _, definition = await self._definition(hook)
        at = local(row.due_at, _zone(definition))
        async with self.sessions() as db:
            chat = HarnessChat(
                user_id=owner.user_id,
                mode="work",
                title=f"{definition.title} · {at:%m/%d %H:%M}"[:80],
                version_id=hook.version_id,
                input_dir=row.input_dir,
                # Every run gets its own chat, and with it its own result folder.
                state={
                    "hook": {
                        "id": str(hook.id),
                        "title": definition.title,
                        "day": at.date().isoformat(),
                    }
                },
            )
            db.add(chat)
            await db.flush()
            taken = await db.execute(
                update(HarnessHookRun)
                .where(HarnessHookRun.id == row.id, HarnessHookRun.status == "queued")
                .values(status="running", reason=None, chat_id=chat.id, changed_at=self.now())
            )
            if not taken.rowcount:
                return  # no longer waiting, so the new chat is not kept either
            await db.commit()
        data = {"text": definition.request, "hook": definition.title, "when": definition.when()}
        await self.service.record(chat.id, "user_message", data)
        self.service.start_work(chat, definition.request, None)

    async def _end(self, row_id: uuid.UUID, status: str, reason: str | None) -> None:
        async with self.sessions() as db:
            await db.execute(
                update(HarnessHookRun)
                .where(
                    HarnessHookRun.id == row_id, HarnessHookRun.status.in_(("queued", "running"))
                )
                .values(status=status, reason=reason, changed_at=self.now())
            )
            await db.commit()

    # --- what the user controls --------------------------------------------

    async def activate(
        self, user_id: uuid.UUID, version_id: uuid.UUID, key: str, folder: str | None
    ) -> None:
        """Turn a hook on for one version and folder, in place of the same hook elsewhere."""
        async with self.sessions() as db:
            version = await db.get(HarnessVersion, version_id)
            harness = version and await db.get(Harness, version.harness_id)
        if not harness or harness.user_id != user_id:
            raise ServiceError("승인된 하네스를 골라 주세요.", 404)
        content = await self.service.load_version(version_id)
        found = [h for h in content[0].hooks if h.id == key]
        if not found:
            raise ServiceError("이 버전에 없는 자동 실행입니다.", 404)
        scheduled = found[0].kind == "schedule"
        try:
            path = str(check_input_dir(folder or "")) if scheduled else None
        except ValueError as exc:
            raise ServiceError(str(exc), 422) from None
        # A time that has just come still belongs to the old setting.
        await self._collect_due()
        async with self._lock:
            async with self.sessions() as db:
                query = select(HarnessHook).where(
                    HarnessHook.harness_id == harness.id,
                    HarnessHook.key == key,
                    HarnessHook.status != "released",
                )
                for old in (await db.scalars(query)).all():
                    old.status, old.next_run_at = "released", None
                    reason = "설정을 바꾸는 동안 실행하지 않았습니다."
                    await self._drop_queued(db, old.id, reason, "missed")
                db.add(
                    HarnessHook(
                        harness_id=harness.id,
                        version_id=version_id,
                        key=key,
                        kind=found[0].kind,
                        input_dir=path,
                        next_run_at=_next(found[0], self.now()) if scheduled else None,
                    )
                )
                await db.commit()
        self.wake.set()

    async def change(self, user_id: uuid.UUID, hook_id: uuid.UUID, action: str) -> None:
        """Pause, resume or release. Resuming starts from now and never catches up."""
        async with self._lock:
            hook = await self._owned(user_id, hook_id)
            if hook.status == "released":
                raise ServiceError("이미 해제한 자동 실행입니다.", 404)
            status = {"pause": "paused", "resume": "active", "release": "released"}[action]
            next_run = None
            if action == "resume":
                _, definition = await self._definition(hook)
                next_run = _next(definition, self.now()) if definition.schedule else None
            async with self.sessions() as db:
                await db.execute(
                    update(HarnessHook)
                    .where(HarnessHook.id == hook_id)
                    .values(status=status, next_run_at=next_run)
                )
                query = select(HarnessHookRun.chat_id).where(
                    HarnessHookRun.hook_id == hook_id, HarnessHookRun.status.in_(OPEN)
                )
                started = (await db.scalars(query)).all()
                if action == "release":
                    # Taking the permission back also ends what waits for an answer.
                    await db.execute(
                        update(HarnessHookRun)
                        .where(HarnessHookRun.hook_id == hook_id, HarnessHookRun.status.in_(OPEN))
                        .values(
                            status="cancelled",
                            reason="자동 실행을 해제했습니다.",
                            changed_at=self.now(),
                        )
                    )
                    await _expire_approvals(db, started)
                if action != "resume":
                    why = "일시정지" if action == "pause" else "해제"
                    await self._drop_queued(
                        db, hook_id, f"자동 실행을 {why}해 실행하지 않았습니다."
                    )
                await db.commit()
        if action == "release":
            for chat_id in started:
                await self.service.cancel(chat_id)
                data = {"status": "expired", "message": "자동 실행을 해제해 끝냈습니다."}
                await self.service.record(chat_id, "run_failed", data)

    async def _drop_queued(
        self, db, hook_id: uuid.UUID, reason: str, status: str = "skipped"
    ) -> None:
        await db.execute(
            update(HarnessHookRun)
            .where(HarnessHookRun.hook_id == hook_id, HarnessHookRun.status == "queued")
            .values(status=status, reason=reason, changed_at=self.now())
        )

    async def decide(self, user_id: uuid.UUID, run_id: uuid.UUID, rerun: bool) -> None:
        """Run a missed or failed event after all, or put it aside."""
        async with self._lock, self.sessions() as db:
            row = await db.get(HarnessHookRun, run_id)
            if row is None:
                raise ServiceError("실행 기록을 찾을 수 없습니다.", 404)
            hook = await self._owned(user_id, row.hook_id)
            if hook.status == "released":
                # Turned on again or moved to a newer version since: that setting counts now.
                query = select(HarnessHook).where(
                    HarnessHook.harness_id == hook.harness_id,
                    HarnessHook.key == hook.key,
                    HarnessHook.status != "released",
                )
                hook = await db.scalar(query) or hook
            if rerun and hook.status == "released":
                raise ServiceError("해제한 자동 실행은 다시 실행할 수 없습니다.")
            busy = await db.scalar(
                select(HarnessHookRun.id).where(
                    HarnessHookRun.hook_id == hook.id, HarnessHookRun.status == "queued"
                )
            )
            if rerun and busy:
                raise ServiceError("이미 대기 중인 실행이 있습니다.")
            values = {"status": "queued", "reason": None, "chat_id": None, "hook_id": hook.id}
            if hook.input_dir:
                values["input_dir"] = hook.input_dir
            if not rerun:
                values = {"status": "skipped", "reason": "사용자가 실행하지 않기로 했습니다."}
            try:
                changed = await db.execute(
                    update(HarnessHookRun)
                    .where(HarnessHookRun.id == run_id, HarnessHookRun.status.in_(RERUN))
                    .values(changed_at=self.now(), **values)
                )
                await db.commit()
            except IntegrityError:
                raise ServiceError("이미 처리한 실행입니다.") from None
        if changed.rowcount != 1:
            raise ServiceError("이미 처리한 실행입니다.")
        self.wake.set()

    async def show(self, user_id: uuid.UUID, harness_id: uuid.UUID | None = None) -> list[dict]:
        """Hooks of the versions in use, and those still running on another one."""
        async with self.sessions() as db:
            query = (
                select(Harness, HarnessVersion)
                .join(HarnessVersion, HarnessVersion.harness_id == Harness.id)
                .where(Harness.user_id == user_id, HarnessVersion.number == Harness.current_version)
                .order_by(Harness.created_at.desc())
            )
            if harness_id:
                query = query.where(Harness.id == harness_id)
            current = {h.id: (h, v) for h, v in (await db.execute(query)).all()}
            on = (
                await db.scalars(
                    select(HarnessHook)
                    .where(HarnessHook.harness_id.in_(current), HarnessHook.status != "released")
                    .order_by(HarnessHook.created_at)
                )
            ).all()
        shown = []
        for harness, version in current.values():
            offered = {h.id: h for h in (await self._hooks_of(version.id))}
            mine = {h.key: h for h in on if h.harness_id == harness.id}
            for key in [*offered, *(k for k in mine if k not in offered)]:
                row = mine.get(key)
                number, definition, problem = version.number, offered.get(key), None
                if row and (row.version_id != version.id or definition is None):
                    try:
                        number, definition = await self._definition(row)
                    except (bundle.HarnessError, ServiceError) as exc:
                        # Still listed, so that the user can turn it off.
                        problem, definition = str(exc), None
                shown.append(
                    {
                        "harness_id": harness.id,
                        "harness_title": harness.title,
                        "key": key,
                        "kind": row.kind if row else definition.kind,
                        "title": definition.title if definition else key,
                        "request": definition.request if definition else "",
                        "when": definition.when() if definition else "",
                        "timezone": _zone(definition),
                        "problem": problem,
                        "version": number,
                        "current_version": version.number,
                        "version_id": row.version_id if row else version.id,
                        "state": row.status if row else "off",
                        "hook_id": row.id if row else None,
                        "input_dir": row.input_dir if row else None,
                        "next_run_at": _utc(row.next_run_at) if row else None,
                        "move_to": {"version": version.number, "version_id": version.id}
                        if row and row.version_id != version.id and key in offered
                        else None,
                        "runs": await self._runs(harness.id, key, bool(row)),
                    }
                )
        return shown

    async def _runs(self, harness_id: uuid.UUID, key: str, on: bool) -> list[dict]:
        """Runs under every setting this hook ever had."""
        async with self.sessions() as db:
            query = (
                select(HarnessHookRun)
                .join(HarnessHook, HarnessHook.id == HarnessHookRun.hook_id)
                .where(HarnessHook.harness_id == harness_id, HarnessHook.key == key)
                .order_by(HarnessHookRun.due_at.desc())
                .limit(READ_RUNS)
            )
            rows = (await db.scalars(query)).all()
        return [
            {
                "id": r.id,
                "due_at": _utc(r.due_at),
                "status": r.status,
                "reason": r.reason,
                "chat_id": r.chat_id,
                "can_rerun": on and r.status in RERUN,
                "can_skip": r.status in RERUN,
            }
            for n, r in enumerate(rows)
            if n < SHOWN_RUNS or r.status in UNSETTLED
        ]

    # --- small helpers -----------------------------------------------------

    async def _owned(self, user_id: uuid.UUID, hook_id: uuid.UUID) -> HarnessHook:
        async with self.sessions() as db:
            hook = await db.get(HarnessHook, hook_id)
            harness = hook and await db.get(Harness, hook.harness_id)
        if not harness or harness.user_id != user_id:
            raise ServiceError("자동 실행을 찾을 수 없습니다.", 404)
        return hook

    async def _definition(self, hook: HarnessHook) -> tuple[int, bundle.Hook]:
        """Read the hook from its approved version, never from a copy that could differ."""
        harness, _, _, number = await self.service.load_version(hook.version_id)
        found = [h for h in harness.hooks if h.id == hook.key]
        if not found:
            raise ServiceError("승인한 버전에 이 자동 실행이 없습니다.", 404)
        return number, found[0]

    async def _hooks_of(self, version_id: uuid.UUID) -> list[bundle.Hook]:
        try:
            return (await self.service.load_version(version_id))[0].hooks
        except bundle.HarnessError:
            return []


async def _expire_approvals(db, chat_ids: list[uuid.UUID]) -> None:
    await db.execute(
        update(HarnessApproval)
        .where(HarnessApproval.chat_id.in_(chat_ids), HarnessApproval.status == "pending")
        .values(status="expired")
    )


def _zone(definition: bundle.Hook | None) -> str:
    """The zone the times of a hook are written in."""
    return definition.schedule.timezone if definition and definition.schedule else DEFAULT_ZONE


def _next(definition: bundle.Hook, after: datetime) -> datetime:
    """Next run in database time (UTC without a zone)."""
    return definition.schedule.next_after(after.replace(tzinfo=UTC)).replace(tzinfo=None)


def _utc(moment: datetime | None) -> datetime | None:
    return moment and moment.replace(tzinfo=UTC)
