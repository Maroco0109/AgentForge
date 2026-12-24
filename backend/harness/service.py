"""Chats, background runs, events and approvals of the harness builder."""

import asyncio
import logging
import os
import time
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from sqlalchemy import func, select, update

from backend.shared.config import settings
from backend.shared.database import AsyncSessionLocal
from backend.shared.models import (
    Harness,
    HarnessApproval,
    HarnessChat,
    HarnessEvent,
    HarnessRun,
    HarnessVersion,
)

from . import agent, bundle, claude_client, export, history, sandbox
from .batch import Batches
from .builder import Builder, blockers, has_before, rollback
from .errors import ServiceError
from .folders import FolderError, chat_dir, check_input_dir
from .gate import Grant
from .hooks import Hooks
from .improver import Improver
from .schedule import local, today
from .toolbox import ChatTools, Workspace
from .toolserver import ToolServer

log = logging.getLogger(__name__)


@dataclass
class RunResult:
    status: str = "completed"
    reason: str | None = None
    model: str | None = None
    usage: dict = field(default_factory=dict)


@dataclass
class RunContext:
    """What a background run needs to record its progress."""

    service: "HarnessService"
    chat_id: uuid.UUID
    run_id: uuid.UUID

    async def emit(self, kind: str, data: dict) -> None:
        if kind == "approval_requested":
            data = await self.service.add_approval(self.chat_id, self.run_id, data)
        await self.service.record(self.chat_id, kind, data, self.run_id)


Job = Callable[[RunContext], Awaitable[RunResult]]


class HarnessService:
    """One instance per process. Runs live here, not in the request that started them."""

    def __init__(self, sessions=AsyncSessionLocal):
        self.sessions = sessions
        self.server = ToolServer()
        self.tasks: dict[uuid.UUID, asyncio.Task] = {}
        self._record_lock = asyncio.Lock()
        # Requests load a chat before they change it, so changes to its state take turns.
        self._state_lock = asyncio.Lock()
        self.hooks = Hooks(self)
        self.batches = Batches(self)
        # Chats whose run the user is ending. Any other cancel means the app is closing.
        self._asked: set[uuid.UUID] = set()
        self._home_lock: int | None = None

    def _claim_home(self) -> None:
        """A second process would end the runs of the first one as leftovers of a crash."""
        import fcntl  # Unix only. The rest of the backend must still load on Windows.

        home = bundle.home()
        home.mkdir(parents=True, exist_ok=True)
        lock = os.open(home / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(lock)
            raise RuntimeError(
                f"다른 AgentForge가 {home}을 쓰고 있습니다. 하네스 빌더는 프로세스 하나로만 "
                "실행합니다. 먼저 켠 앱을 끄거나 --workers 옵션을 빼 주세요."
            ) from None
        self._home_lock = lock

    def _release_home(self) -> None:
        if self._home_lock is not None:
            os.close(self._home_lock)
            self._home_lock = None

    async def start(self) -> None:
        self._claim_home()
        try:
            await self._start()
        except BaseException:
            try:
                await self.server.stop()
            finally:
                self._release_home()
            raise

    async def _start(self) -> None:
        await self.server.start()
        async with self.sessions() as db:
            running = (
                await db.scalars(select(HarnessRun).where(HarnessRun.status == "running"))
            ).all()
            for run in running:
                run.status, run.reason = "interrupted", "앱이 다시 시작되어 중단되었습니다."
                data = {"status": run.status, "message": run.reason}
                db.add(
                    HarnessEvent(chat_id=run.chat_id, run_id=run.id, kind="run_failed", data=data)
                )
            chats = await db.scalars(select(HarnessChat).where(HarnessChat.mode == "build"))
            for chat in chats:
                if chat.state.get("phase") == "building":
                    chat.state = rollback(chat.id, chat.state)
            await db.commit()
        if await sandbox.problem() is None:
            try:
                await sandbox.remove_leftovers()
            except sandbox.SandboxError as exc:
                log.warning("containers of an earlier run may be left: %s", exc)
        await self.batches.recover()
        await self.hooks.start()

    async def stop(self) -> None:
        await self.hooks.stop()
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.server.stop()
        self._release_home()

    async def status(self) -> dict:
        login, docker = await asyncio.gather(claude_client.login_problem(), sandbox.problem())
        problems = [claude_client.MESSAGES[login]] if login else []
        return {
            "enabled": True,
            "ready": not (login or docker),
            "model": settings.HARNESS_MODEL,
            "problems": problems + ([docker] if docker else []),
        }

    # --- log ---------------------------------------------------------------

    async def record(
        self, chat_id: uuid.UUID, kind: str, data: dict, run_id: uuid.UUID | None = None
    ) -> int:
        # One writer at a time: ids then become visible in order and polling misses nothing.
        async with self._record_lock, self.sessions() as db:
            event = HarnessEvent(chat_id=chat_id, run_id=run_id, kind=kind, data=data)
            db.add(event)
            await db.commit()
            return event.id

    async def events(self, chat_id: uuid.UUID, after: int) -> list[HarnessEvent]:
        async with self.sessions() as db:
            query = select(HarnessEvent).where(
                HarnessEvent.chat_id == chat_id, HarnessEvent.id > after
            )
            return list((await db.scalars(query.order_by(HarnessEvent.id).limit(500))).all())

    # --- chats -------------------------------------------------------------

    async def chat(self, chat_id: uuid.UUID, user_id: uuid.UUID) -> HarnessChat:
        async with self.sessions() as db:
            chat = await db.get(HarnessChat, chat_id)
        if chat is None or chat.user_id != user_id:
            raise ServiceError("대화를 찾을 수 없습니다.", 404)
        return chat

    async def chats(self, user_id: uuid.UUID) -> list[HarnessChat]:
        async with self.sessions() as db:
            query = select(HarnessChat).where(HarnessChat.user_id == user_id)
            return list((await db.scalars(query.order_by(HarnessChat.updated_at.desc()))).all())

    async def create_chat(
        self, user_id: uuid.UUID, mode: str, version_id: uuid.UUID | None = None
    ) -> HarnessChat:
        title = "새 하네스 만들기"
        if mode == "build" and version_id:
            # A new version starts from improve(), which picks the base itself.
            raise ServiceError("새 버전은 승인한 하네스의 개선 대화에서 만들어 주세요.", 422)
        async with self.sessions() as db:
            if mode == "work":
                row = version_id and await db.get(HarnessVersion, version_id)
                owner = row and await db.get(Harness, row.harness_id)
                if not owner or owner.user_id != user_id:
                    raise ServiceError("승인된 하네스를 골라 주세요.", 404)
                title = f"{owner.title} v{row.number}"[:80]
            chat = HarnessChat(
                user_id=user_id, mode=mode, title=title, version_id=version_id, state={}
            )
            db.add(chat)
            await db.commit()
            return chat

    async def link_folder(self, chat: HarnessChat, raw: str) -> str:
        self._require_idle(chat.id)
        try:
            path = str(check_input_dir(raw))
        except ValueError as exc:
            raise ServiceError(str(exc), 422) from None
        await self.update_chat(chat.id, input_dir=path)
        await self.record(chat.id, "folder_linked", {"path": path})
        return path

    async def update_chat(self, chat_id: uuid.UUID, **values) -> None:
        async with self.sessions() as db:
            await db.execute(update(HarnessChat).where(HarnessChat.id == chat_id).values(**values))
            await db.commit()

    # --- runs --------------------------------------------------------------

    def running(self, chat_id: uuid.UUID) -> bool:
        return chat_id in self.tasks

    def _require_idle(self, chat_id: uuid.UUID) -> None:
        if self.running(chat_id):
            raise ServiceError("이 대화에서 작업이 진행 중입니다.")

    def spawn(
        self, chat_id: uuid.UUID, kind: str, job: Job, content_hash: str | None = None
    ) -> None:
        """Start a run in the background. Only one run per chat at a time."""
        self._require_idle(chat_id)
        self.track(chat_id, self._execute(chat_id, kind, job, content_hash))

    def track(self, key: uuid.UUID, work: Coroutine) -> None:
        """Keep a background task until it ends. Hooks wait while there is any."""
        task = asyncio.create_task(work)
        self.tasks[key] = task

        def done(finished: asyncio.Task) -> None:
            self.tasks.pop(key, None)
            self.hooks.wake.set()
            if not finished.cancelled() and finished.exception():
                log.error("harness run could not be recorded", exc_info=finished.exception())

        task.add_done_callback(done)

    async def cancel(self, chat_id: uuid.UUID) -> bool:
        task = self.tasks.get(chat_id)
        if task is None:
            return False
        self._asked.add(chat_id)
        try:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        finally:
            self._asked.discard(chat_id)
        return True

    async def _execute(
        self, chat_id: uuid.UUID, kind: str, job: Job, content_hash: str | None
    ) -> None:
        run_id, started = uuid.uuid4(), time.monotonic()
        result = RunResult("interrupted", "앱이 종료되어 중단되었습니다.")
        try:
            async with self.sessions() as db:
                db.add(HarnessRun(id=run_id, chat_id=chat_id, kind=kind, content_hash=content_hash))
                await db.commit()
            await self.record(chat_id, "run_started", {"kind": kind}, run_id)
            result = await job(RunContext(self, chat_id, run_id))
        except asyncio.CancelledError:
            if chat_id in self._asked:
                result = RunResult("cancelled", "실행을 취소했습니다.")
            raise
        except claude_client.ClaudeError as exc:
            reply = exc.reply or claude_client.Reply()
            result = RunResult("failed", str(exc), reply.model or None, reply.usage)
            log.warning("harness run failed: %s", exc.code)
        except (bundle.HarnessError, sandbox.SandboxError, ServiceError) as exc:
            result = RunResult("failed", str(exc))
        except FolderError as exc:
            result = RunResult("failed", f"{exc} 입력 폴더를 다시 연결해 주세요.")
        except Exception:
            log.exception("harness run crashed")
            result = RunResult("failed", "예상하지 못한 오류로 중단되었습니다.")
        finally:
            # The outcome is recorded even while the task is being cancelled.
            seconds = round(time.monotonic() - started, 1)
            await asyncio.shield(self._finish(chat_id, run_id, result, seconds))

    async def _finish(
        self, chat_id: uuid.UUID, run_id: uuid.UUID, result: RunResult, seconds: float
    ) -> None:
        async with self.sessions() as db:
            values = {
                "status": result.status,
                "reason": result.reason,
                "model": result.model,
                "usage": result.usage,
                "seconds": seconds,
            }
            await db.execute(update(HarnessRun).where(HarnessRun.id == run_id).values(**values))
            await db.commit()
        failed = result.status in ("failed", "cancelled", "interrupted")
        data = {"status": result.status, "seconds": seconds, "message": result.reason}
        await self.record(
            chat_id,
            "run_failed" if failed else "run_finished",
            data | {"model": result.model, "usage": result.usage},
            run_id,
        )
        await self.hooks.finished(chat_id, result.status, result.reason)

    # --- build -------------------------------------------------------------

    async def _dialogue(self, chat_id: uuid.UUID) -> str:
        async with self.sessions() as db:
            query = select(HarnessEvent).where(
                HarnessEvent.chat_id == chat_id,
                HarnessEvent.kind.in_(("user_message", "build_questions", "proposals_ready")),
            )
            events = (await db.scalars(query.order_by(HarnessEvent.id))).all()
        show = {
            "user_message": lambda data: f"사용자: {data['text']}",
            "build_questions": lambda data: "빌더 질문: " + " / ".join(data["questions"]),
            "proposals_ready": lambda data: "빌더 제안: " + " / ".join(data["titles"] or ["없음"]),
        }
        return "\n".join(show[e.kind](e.data) for e in events)

    def build(self, chat: HarnessChat, work: Callable[[Builder], Awaitable[None]]) -> None:
        """Run one build step in the background and leave a usable phase if it fails."""

        async def job(run: RunContext) -> RunResult:
            async with self._state_lock:
                fresh = await self.chat(chat.id, chat.user_id)
            if fresh.version_id:
                base = (await self.load_version(fresh.version_id))[0]
                builder = Improver(self, fresh, run, base)
            else:
                builder = Builder(self, fresh, run)
            before = fresh.state.get("phase", "idle")
            if before == "approved":
                raise bundle.HarnessError("이미 승인한 하네스입니다.")
            builder.begin()
            try:
                await work(builder)
            except BaseException as exc:
                phase = builder.state.get("phase")
                # A question about a change is part of the change, so its answer rolls back too.
                if phase == "building" or (phase == before == "questions" and builder.before):
                    state = rollback(chat.id, builder.state)
                    await asyncio.shield(self.update_chat(chat.id, state=state))
                    if state["phase"] in ("review", "attention"):
                        text = "끝내지 못해 이전에 테스트한 하네스로 되돌렸습니다."
                        await asyncio.shield(run.emit("build_step", {"text": text}))
                elif phase != before:
                    await asyncio.shield(builder.save(phase=before))
                if isinstance(exc, BaseExceptionGroup):
                    raise exc.exceptions[0] from None
                raise
            return RunResult(model=settings.HARNESS_MODEL)

        self.spawn(chat.id, "build", job)

    def draft(self, chat: HarnessChat) -> bundle.Harness | None:
        """The tested draft of a build chat, or None while there is nothing to review."""
        digest = chat.state.get("tested_hash")
        if chat.state.get("phase") not in ("review", "attention") or not digest:
            return None
        return bundle.load(bundle.home() / "drafts" / str(chat.id), digest)

    async def confirm(self, chat: HarnessChat, text: str, confirmed: bool) -> None:
        async with self._state_lock:
            self._require_idle(chat.id)
            chat = await self.chat(chat.id, chat.user_id)
            items = [dict(a) for a in chat.state.get("assumptions", [])]
            found = [a for a in items if a["text"] == text]
            if not found or chat.state.get("phase") == "approved":
                raise ServiceError("확인할 가정을 찾을 수 없습니다.", 404)
            found[0]["confirmed"] = confirmed
            await self.update_chat(chat.id, state={**chat.state, "assumptions": items})

    async def approve(self, chat_id: uuid.UUID, user_id: uuid.UUID) -> dict:
        """Publish the tested draft as a new version, if nothing blocks it."""
        async with self._state_lock:
            self._require_idle(chat_id)
            chat = await self.chat(chat_id, user_id)
            harness = self.draft(chat)
            if left := blockers(chat.state, harness):
                raise ServiceError(" ".join(left))
            digest, results = chat.state["tested_hash"], chat.state["results"]
            report = {
                "tested_hash": digest,
                "model": harness.model,
                "repairs": chat.state.get("repairs", 0),
                "confirmed_assumptions": harness.assumptions,
                "tests": [
                    {
                        "id": t.id,
                        "name": t.name,
                        "author": t.author,
                        "confirmed_by_user": t.confirmed_by_user,
                        "status": results[t.id]["status"],
                    }
                    for t in harness.tests
                ],
            }
            async with self.sessions() as db:
                if chat.version_id:
                    base = await db.get(HarnessVersion, chat.version_id)
                    row = await db.get(Harness, base.harness_id)
                    if row.current_version != base.number:
                        raise ServiceError(
                            f"이 초안은 버전 {base.number}에서 시작했는데 "
                            f"지금 쓰는 버전은 {row.current_version}입니다. "
                            "쓰는 버전에서 다시 추가해 주세요."
                        )
                    number, slug = await self._newest(db, row.id) + 1, row.slug
                    report["base_version"] = base.number
                else:
                    number, slug = 1, await self._free_slug(db, harness.name)
                    row = Harness(user_id=user_id, slug=slug, title=harness.title)
                    db.add(row)
                    await db.flush()
                draft = bundle.home() / "drafts" / str(chat.id)
                if chat.version_id:
                    bundle.discard_unrecorded(slug, number)
                await asyncio.to_thread(bundle.publish, draft, digest, slug, number, report)
                version = HarnessVersion(
                    harness_id=row.id, number=number, content_hash=digest, report=report
                )
                db.add(version)
                row.current_version = number
                await db.flush()
                state = {**chat.state, "phase": "approved", "approved_version": str(version.id)}
                await db.execute(
                    update(HarnessChat)
                    .where(HarnessChat.id == chat.id)
                    .values(state=state, title=chat.title if chat.version_id else harness.title)
                )
                await db.commit()
            data = {"title": harness.title, "version": number, "version_id": str(version.id)}
            await self.record(chat.id, "harness_approved", data)
            return data

    async def _newest(self, db, harness_id: uuid.UUID) -> int:
        query = select(func.max(HarnessVersion.number))
        return await db.scalar(query.where(HarnessVersion.harness_id == harness_id))

    async def draft_number(self, chat: HarnessChat) -> int:
        """The version number this build chat makes, or made."""
        async with self.sessions() as db:
            if made := chat.state.get("approved_version"):
                return (await db.get(HarnessVersion, uuid.UUID(made))).number
            if not chat.version_id:
                return 1
            base = await db.get(HarnessVersion, chat.version_id)
            return await self._newest(db, base.harness_id) + 1

    async def use_version(self, user_id: uuid.UUID, version_id: uuid.UUID) -> dict:
        """Make a version the one in use, for example to go back. No version changes by this.

        Hooks stay with the version they were turned on for until the user moves them.
        """
        async with self.sessions() as db:
            version = await db.get(HarnessVersion, version_id)
            harness = version and await db.get(Harness, version.harness_id)
        if not harness or harness.user_id != user_id:
            raise ServiceError("승인된 하네스를 골라 주세요.", 404)
        await self.load_version(version_id)  # refuses a version whose content changed
        async with self._state_lock, self.sessions() as db:
            await db.execute(
                update(Harness)
                .where(Harness.id == harness.id)
                .values(current_version=version.number)
            )
            await db.commit()
        self.hooks.wake.set()
        return {"harness_id": harness.id, "version": version.number}

    async def _free_slug(self, db, name: str) -> str:
        for number in range(1, 1000):
            slug = name if number == 1 else f"{name}-{number}"
            taken = await db.scalar(select(Harness.id).where(Harness.slug == slug))
            if taken is None and not bundle.version_dir(slug, 1).parent.exists():
                return slug
        raise ServiceError("하네스 이름을 정할 수 없습니다.")

    async def export_version(self, user_id: uuid.UUID, version_id: uuid.UUID) -> export.Export:
        """An approved version as it would leave this Mac, with what was found in it."""
        async with self.sessions() as db:
            version = await db.get(HarnessVersion, version_id)
            row = version and await db.get(Harness, version.harness_id)
        if not row or row.user_id != user_id:
            raise ServiceError("승인된 하네스를 골라 주세요.", 404)
        harness, _, _, number = await self.load_version(version_id)
        folders = await export.linked_folders(self.sessions, row.id)
        return await asyncio.to_thread(
            export.prepare, harness, row.slug, number, version.report, folders
        )

    async def skills(self, items: list[dict]) -> dict[uuid.UUID, list[dict]]:
        """Skills of the versions in use, by harness. A version that cannot be read has none."""
        found = {}
        for item in items:
            if not item["current"]:
                continue
            try:
                skills = (await self.load_version(item["version_id"]))[0].skills
            except (bundle.HarnessError, ServiceError):
                skills = []
            found[item["id"]] = [s.model_dump(include={"name", "description"}) for s in skills]
        return found

    async def chat_harnesses(self, chats: list[HarnessChat]) -> dict[uuid.UUID, uuid.UUID]:
        """Which harness each chat belongs to. A build chat has none until it is approved."""
        used = {c.id: c.version_id or c.state.get("approved_version") for c in chats}
        used = {c: uuid.UUID(str(v)) for c, v in used.items() if v}
        async with self.sessions() as db:
            query = select(HarnessVersion.id, HarnessVersion.harness_id)
            rows = await db.execute(query.where(HarnessVersion.id.in_(set(used.values()))))
            owners = dict(rows.tuples().all())
        return {c: owners[v] for c, v in used.items() if v in owners}

    async def harnesses(self, user_id: uuid.UUID) -> list[dict]:
        async with self.sessions() as db:
            query = (
                select(Harness, HarnessVersion)
                .join(HarnessVersion, HarnessVersion.harness_id == Harness.id)
                .where(Harness.user_id == user_id)
                .order_by(Harness.created_at.desc(), HarnessVersion.number.desc())
            )
            rows = (await db.execute(query)).all()
        return [
            {
                "id": h.id,
                "title": h.title,
                "current": v.number == h.current_version,
                "base_version": v.report.get("base_version"),
                "version_id": v.id,
                "version": v.number,
                "approved_at": v.approved_at,
                "tests": len(v.report.get("tests", [])),
            }
            for h, v in rows
        ]

    async def load_version(self, version_id: uuid.UUID) -> tuple[bundle.Harness, Path, str, int]:
        """Load an approved version, refusing content that changed since."""
        async with self.sessions() as db:
            version = await db.get(HarnessVersion, version_id)
            harness = version and await db.get(Harness, version.harness_id)
        if not harness:
            raise ServiceError("승인된 하네스를 찾을 수 없습니다. 다시 골라 주세요.", 404)
        root = bundle.version_dir(harness.slug, version.number)
        content = await asyncio.to_thread(bundle.load, root, version.content_hash)
        return content, root, version.content_hash, version.number

    # --- a new version -----------------------------------------------------

    async def base(self, chat: HarnessChat) -> tuple[bundle.Harness, int] | None:
        """The approved version that a build chat adds to, or None for a new harness."""
        if chat.mode != "build" or not chat.version_id:
            return None
        harness, _, _, number = await self.load_version(chat.version_id)
        return harness, number

    async def improve(
        self, user_id: uuid.UUID, harness_id: uuid.UUID, text: str, earlier: str = ""
    ) -> HarnessChat:
        """Open a build chat on the version in use and look for repeated work in its history.

        `earlier` is the work chat it was asked in. It explains the request but asks for nothing.
        """
        async with self.sessions() as db:
            harness = await db.get(Harness, harness_id)
            if harness is None or harness.user_id != user_id:
                raise ServiceError("하네스를 찾을 수 없습니다.", 404)
            base = await db.scalar(
                select(HarnessVersion).where(
                    HarnessVersion.harness_id == harness_id,
                    HarnessVersion.number == harness.current_version,
                )
            )
            chat = HarnessChat(
                user_id=user_id,
                mode="build",
                title=f"{harness.title} v{base.number}에 추가"[:80],
                version_id=base.id,
                state={"earlier": earlier} if earlier else {},
            )
            db.add(chat)
            await db.commit()
        await self._propose(chat, text.strip())
        return chat

    async def harness_id(self, chat: HarnessChat) -> uuid.UUID:
        async with self.sessions() as db:
            return (await db.get(HarnessVersion, chat.version_id)).harness_id

    async def _propose(self, chat: HarnessChat, text: str) -> None:
        dialogue = await self._dialogue(chat.id)
        async with self.sessions() as db:
            query = select(HarnessEvent).where(
                HarnessEvent.chat_id == chat.id, HarnessEvent.kind == "user_message"
            )
            said = [e.data["text"] for e in await db.scalars(query)]
        if text:
            dialogue = f"{dialogue}\n사용자: {text}".strip()
            said.append(text)
        if earlier := chat.state.get("earlier"):
            dialogue = f"{dialogue}\n\n# 앞선 업무 대화 (참고)\n{earlier}"

        async def work(builder: Builder) -> None:
            async with self.sessions() as db:
                found = await history.requests(db, await self.harness_id(chat))
            await builder.propose(dialogue, said, found)

        self.build(chat, work)
        if text:
            await self.record(chat.id, "user_message", {"text": text})

    async def _earlier(self, chat_id: uuid.UUID, said: str) -> str:
        """The last turns before this message, for a request that only makes sense with them."""
        async with self.sessions() as db:
            query = select(HarnessEvent).where(
                HarnessEvent.chat_id == chat_id,
                HarnessEvent.kind.in_(("user_message", "question")),
            )
            events = (await db.scalars(query.order_by(HarnessEvent.id.desc()).limit(7))).all()
        if events and events[0].kind == "user_message" and events[0].data["text"] == said:
            events = events[1:]
        who = {"user_message": "사용자", "question": "에이전트"}
        return "\n".join(f"{who[e.kind]}: {e.data['text'][:500]}" for e in reversed(events))

    async def restore(self, chat: HarnessChat) -> None:
        """Leave the list of proposals and go back to the draft that was tested before."""
        async with self._state_lock:
            self._require_idle(chat.id)
            chat = await self.chat(chat.id, chat.user_id)
            if chat.state.get("phase") != "proposals" or not has_before(chat.id):
                raise ServiceError("돌아갈 초안이 없습니다.")
            await self.update_chat(chat.id, state=rollback(chat.id, chat.state))

    def _chat_tools(self, chat: HarnessChat, run: RunContext, said: str) -> ChatTools:
        """What the agent may do about hooks when the user asks: look, propose and stop.

        Turning a hook on or resuming it is not here, because only the user may do that.
        """

        async def listed() -> list[dict]:
            return await self.hooks.show(chat.user_id, await self.harness_id(chat))

        asked = False

        async def add(arguments: dict) -> dict:
            nonlocal asked
            if asked:
                return {"status": "error", "message": "한 요청에서 한 번만 부를 수 있다."}
            # Set before anything is awaited, so that parallel calls cannot slip by.
            asked = True
            # The user's own message goes along, not the agent's version of it.
            earlier = await self._earlier(chat.id, said)
            harness = await self.harness_id(chat)
            made = await self.improve(chat.user_id, harness, said[:2000], earlier)
            await run.emit("improve_opened", {"chat_id": str(made.id), "title": made.title})
            return {
                "status": "opened",
                "message": "이력을 살펴 제안하는 대화를 열었다. 화면의 링크에서 고르라고 알린다.",
            }

        async def show(arguments: dict) -> dict:
            states = {"off": "꺼짐", "active": "켜짐", "paused": "일시정지"}
            return {
                "hooks": [
                    {
                        "hook": h["key"],
                        "title": h["title"],
                        "when": h["when"],
                        "state": states[h["state"]],
                        "next_run": h["next_run_at"]
                        and f"{local(h['next_run_at']):%Y-%m-%d %H:%M} (Asia/Seoul)",
                    }
                    for h in await listed()
                ]
            }

        async def stop(arguments: dict) -> dict:
            found = [h for h in await listed() if h["key"] == arguments["hook"] and h["hook_id"]]
            if not found:
                return {"status": "error", "message": "켜져 있는 자동 실행 중에 없습니다."}
            try:
                await self.hooks.change(chat.user_id, found[0]["hook_id"], arguments["action"])
            except ServiceError as exc:
                return {"status": "error", "message": str(exc)}
            data = {"title": found[0]["title"], "action": arguments["action"]}
            await run.emit("hook_changed", data)
            return {"status": "done"} | data

        return {"add_repeated_work": add, "list_hooks": show, "stop_hook": stop}

    # --- work --------------------------------------------------------------

    async def approved(self, chat: HarnessChat) -> tuple[bundle.Harness, Path, str]:
        """Load the harness version that a work chat uses."""
        return (await self.load_version(chat.version_id))[:3]

    async def send(self, chat: HarnessChat, text: str) -> None:
        """Take a message: build a harness in a build chat, run one in a work chat."""
        self._require_idle(chat.id)
        if chat.mode == "build":
            if chat.state.get("phase") == "approved":
                raise ServiceError("이미 승인한 하네스입니다. 새 빌드 대화에서 만들어 주세요.")
            if chat.version_id:
                await self._propose(chat, text)
                return
            dialogue = f"{await self._dialogue(chat.id)}\n사용자: {text}".strip()
            self.build(chat, lambda builder: builder.from_message(dialogue))
            await self.record(chat.id, "user_message", {"text": text})
            return
        note = chat.state.get("note")
        self.start_work(chat, f"{note}\n\n{text}" if note else text, None, text)
        await self.record(chat.id, "user_message", {"text": text})

    def start_work(
        self, chat: HarnessChat, prompt: str, grant: Grant | None, said: str = ""
    ) -> None:
        if not chat.input_dir:
            raise ServiceError("먼저 입력 폴더를 연결해 주세요.", 422)

        hook = chat.state.get("hook")

        async def job(run: RunContext) -> RunResult:
            harness, root, digest = await self.approved(chat)
            async with self.sessions() as db:
                # A new message makes older approval requests meaningless.
                await db.execute(
                    update(HarnessApproval)
                    .where(HarnessApproval.chat_id == chat.id, HarnessApproval.status == "pending")
                    .values(status="expired")
                )
                await db.execute(
                    update(HarnessRun)
                    .where(HarnessRun.id == run.run_id)
                    .values(content_hash=digest)
                )
                await db.commit()
            # True until the run that the hook started has ended, also after an answer.
            planned = bool(hook) and await self.hooks.resumed(chat.id)
            base = chat_dir(chat.id)
            input_dir = check_input_dir(chat.input_dir)
            if str(input_dir) != chat.input_dir:
                raise ServiceError("연결한 폴더의 위치가 바뀌었습니다. 다시 연결해 주세요.")
            try:
                outcome = await agent.run_harness(
                    self.server,
                    harness,
                    root,
                    Workspace(input_dir, base / "output", base / "results"),
                    prompt,
                    run_id=str(run.run_id),
                    cwd=base / "session",
                    emit=run.emit,
                    approved={grant} if grant else None,
                    resume=chat.session_id,
                    keep_session=True,
                    # A run that starts late still means the day it was planned for.
                    today=date.fromisoformat(hook["day"]) if planned else today(),
                    # Nobody is there to ask for this in a run that a hook started.
                    chat_tools=None if planned else self._chat_tools(chat, run, said),
                )
            except claude_client.ClaudeError as exc:
                if exc.code == "session_gone":
                    await self.update_chat(chat.id, session_id=None)
                raise
            await self.update_chat(
                chat.id, session_id=outcome.session_id, state={**chat.state, "note": None}
            )
            if outcome.question:
                await run.emit("question", {"text": outcome.question})
            if outcome.status == "completed" and outcome.saved:
                await self.hooks.after_run(chat, run.run_id)
            if planned and outcome.status == "completed":
                # Also holds what was saved before a question. Hidden files are leftovers.
                files = (base / "output").iterdir()
                if all(f.name.startswith(".") for f in files):
                    reason = (
                        "저장한 결과 없이 끝났습니다. 대화에서 이유를 확인하고, "
                        "필요하면 자동 실행 목록에서 다시 실행해 주세요."
                    )
                    return RunResult("failed", reason, outcome.model, outcome.usage)
            return RunResult(outcome.status, None, outcome.model, outcome.usage)

        self.spawn(chat.id, "work", job)

    # --- approvals ---------------------------------------------------------

    async def add_approval(self, chat_id: uuid.UUID, run_id: uuid.UUID, data: dict) -> dict:
        async with self.sessions() as db:
            row = HarnessApproval(
                chat_id=chat_id,
                run_id=run_id,
                tool=data["tool"],
                target=data["target"],
                content_hash=data["content_hash"],
                arguments=data["arguments"],
            )
            db.add(row)
            await db.commit()
            return data | {"approval_id": str(row.id)}

    async def decide(self, chat: HarnessChat, approval_id: uuid.UUID, approve: bool) -> None:
        """Apply the user's decision once. Approving resumes the same session."""
        self._require_idle(chat.id)
        status = "approved" if approve else "denied"
        async with self.sessions() as db:
            row = await db.get(HarnessApproval, approval_id)
            if row is None or row.chat_id != chat.id:
                raise ServiceError("승인 요청을 찾을 수 없습니다.", 404)
            changed = await db.execute(
                update(HarnessApproval)
                .where(HarnessApproval.id == approval_id, HarnessApproval.status == "pending")
                .values(status=status)
            )
            await db.commit()
        if changed.rowcount != 1:
            raise ServiceError("이미 처리되었거나 만료된 요청입니다.")
        await self.record(
            chat.id, "approval_decided", {"approval_id": str(approval_id), "status": status}
        )
        if approve:
            prompt = (
                f"사용자가 '{row.target}' 덮어쓰기를 승인했습니다. "
                f"result_id '{row.arguments['result_id']}'로 같은 파일 이름에 다시 저장하세요."
            )
            self.start_work(chat, prompt, Grant(row.tool, row.target, row.content_hash))
        else:
            note = (
                f"[알림] 사용자가 '{row.target}' 덮어쓰기를 거부했습니다. 기존 파일은 그대로입니다."
            )
            await self.update_chat(chat.id, state={**chat.state, "note": note})
            await self.hooks.finished(chat.id, "cancelled", "덮어쓰기를 거부했습니다.")
