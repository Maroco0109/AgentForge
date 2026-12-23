"""Chats, background runs, events and approvals of the harness builder."""

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select, update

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

from . import agent, bundle, claude_client, sandbox
from .builder import Builder, blockers, rollback
from .folders import FolderError, chat_dir, check_input_dir
from .gate import Grant
from .toolbox import Workspace
from .toolserver import ToolServer

log = logging.getLogger(__name__)


class ServiceError(Exception):
    """A request that cannot be done now. `status` is the HTTP status to answer with."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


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

    async def start(self) -> None:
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
            await sandbox.remove_leftovers()

    async def stop(self) -> None:
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.server.stop()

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
        task = asyncio.create_task(self._execute(chat_id, kind, job, content_hash))
        self.tasks[chat_id] = task

        def done(finished: asyncio.Task) -> None:
            self.tasks.pop(chat_id, None)
            if not finished.cancelled() and finished.exception():
                log.error("harness run could not be recorded", exc_info=finished.exception())

        task.add_done_callback(done)

    async def cancel(self, chat_id: uuid.UUID) -> bool:
        task = self.tasks.get(chat_id)
        if task is None:
            return False
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return True

    async def _execute(
        self, chat_id: uuid.UUID, kind: str, job: Job, content_hash: str | None
    ) -> None:
        run_id, started = uuid.uuid4(), time.monotonic()
        result = RunResult("cancelled", "실행을 취소했습니다.")
        try:
            async with self.sessions() as db:
                db.add(HarnessRun(id=run_id, chat_id=chat_id, kind=kind, content_hash=content_hash))
                await db.commit()
            await self.record(chat_id, "run_started", {"kind": kind}, run_id)
            result = await job(RunContext(self, chat_id, run_id))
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
        failed = result.status in ("failed", "cancelled")
        data = {"status": result.status, "seconds": seconds, "message": result.reason}
        await self.record(
            chat_id,
            "run_failed" if failed else "run_finished",
            data | {"model": result.model, "usage": result.usage},
            run_id,
        )

    # --- build -------------------------------------------------------------

    async def _dialogue(self, chat_id: uuid.UUID) -> str:
        async with self.sessions() as db:
            query = select(HarnessEvent).where(
                HarnessEvent.chat_id == chat_id,
                HarnessEvent.kind.in_(("user_message", "build_questions")),
            )
            events = (await db.scalars(query.order_by(HarnessEvent.id))).all()
        return "\n".join(
            f"사용자: {e.data['text']}"
            if e.kind == "user_message"
            else "빌더 질문: " + " / ".join(e.data["questions"])
            for e in events
        )

    def build(self, chat: HarnessChat, work: Callable[[Builder], Awaitable[None]]) -> None:
        """Run one build step in the background and leave a usable phase if it fails."""

        async def job(run: RunContext) -> RunResult:
            async with self._state_lock:
                fresh = await self.chat(chat.id, chat.user_id)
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
                    if state["phase"] != "stopped":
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
        """Publish the tested draft as version 1, if nothing blocks it."""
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
                slug = await self._free_slug(db, harness.name)
                draft = bundle.home() / "drafts" / str(chat.id)
                await asyncio.to_thread(bundle.publish, draft, digest, slug, 1, report)
                row = Harness(user_id=user_id, slug=slug, title=harness.title)
                db.add(row)
                await db.flush()
                version = HarnessVersion(
                    harness_id=row.id, number=1, content_hash=digest, report=report
                )
                db.add(version)
                await db.flush()
                state = {**chat.state, "phase": "approved", "approved_version": str(version.id)}
                await db.execute(
                    update(HarnessChat)
                    .where(HarnessChat.id == chat.id)
                    .values(state=state, title=harness.title)
                )
                await db.commit()
            data = {"title": harness.title, "version": 1, "version_id": str(version.id)}
            await self.record(chat.id, "harness_approved", data)
            return data

    async def _free_slug(self, db, name: str) -> str:
        for number in range(1, 1000):
            slug = name if number == 1 else f"{name}-{number}"
            taken = await db.scalar(select(Harness.id).where(Harness.slug == slug))
            if taken is None and not bundle.version_dir(slug, 1).parent.exists():
                return slug
        raise ServiceError("하네스 이름을 정할 수 없습니다.")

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
                "version_id": v.id,
                "version": v.number,
                "approved_at": v.approved_at,
                "tests": len(v.report.get("tests", [])),
            }
            for h, v in rows
        ]

    # --- work --------------------------------------------------------------

    async def approved(self, chat: HarnessChat) -> tuple[bundle.Harness, Path, str]:
        """Load the chat's harness version, refusing content that was not approved."""
        async with self.sessions() as db:
            version = await db.get(HarnessVersion, chat.version_id)
            harness = version and await db.get(Harness, version.harness_id)
        if not harness:
            raise ServiceError("승인된 하네스를 찾을 수 없습니다. 다시 골라 주세요.", 404)
        root = bundle.version_dir(harness.slug, version.number)
        return bundle.load(root, version.content_hash), root, version.content_hash

    async def send(self, chat: HarnessChat, text: str) -> None:
        """Take a message: build a harness in a build chat, run one in a work chat."""
        self._require_idle(chat.id)
        if chat.mode == "build":
            if chat.state.get("phase") == "approved":
                raise ServiceError("이미 승인한 하네스입니다. 새 빌드 대화에서 만들어 주세요.")
            dialogue = f"{await self._dialogue(chat.id)}\n사용자: {text}".strip()
            self.build(chat, lambda builder: builder.from_message(dialogue))
            await self.record(chat.id, "user_message", {"text": text})
            return
        note = chat.state.get("note")
        self._start_work(chat, f"{note}\n\n{text}" if note else text, None)
        await self.record(chat.id, "user_message", {"text": text})

    def _start_work(self, chat: HarnessChat, prompt: str, grant: Grant | None) -> None:
        if not chat.input_dir:
            raise ServiceError("먼저 입력 폴더를 연결해 주세요.", 422)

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
            self._start_work(chat, prompt, Grant(row.tool, row.target, row.content_hash))
        else:
            note = (
                f"[알림] 사용자가 '{row.target}' 덮어쓰기를 거부했습니다. 기존 파일은 그대로입니다."
            )
            await self.update_chat(chat.id, state={**chat.state, "note": note})
