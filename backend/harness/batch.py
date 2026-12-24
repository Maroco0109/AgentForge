"""Load tests, live checks and comparisons of approved versions, run as one batch at a time."""

import asyncio
import json
import logging
import math
import shutil
import statistics
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select, update

from backend.gateway.cost_tracker import PipelineLock, acquire_pipeline_lock
from backend.shared.config import settings
from backend.shared.models import Harness as HarnessRow
from backend.shared.models import HarnessBatch, HarnessChat, HarnessVersion

from . import agent, bundle, claude_client, sandbox
from .bundle import Harness, HarnessTest
from .errors import ServiceError
from .toolbox import BASE_SPECS, Toolbox
from .trial import PASSED, STOP, make_place, run_trial, verdict

log = logging.getLogger(__name__)

STATUSES = (PASSED, "failed", "question", "error")
MOCK_COUNT, MOCK_LEVELS = 100, (1, 5)
LIVE_COUNT = 5
SAVE_SECONDS = 2.0
KEPT = 20


@dataclass
class Target:
    """One approved version as a batch uses it."""

    number: int
    harness: Harness
    root: Path


# Runs one request and reports status, reason, seconds and, for a real model, usage.
Runner = Callable[[Target, HarnessTest], Awaitable[dict]]


@dataclass
class Group:
    """Requests that are measured together."""

    target: Target
    tests: list[HarnessTest]
    concurrency: int
    data: dict = field(init=False)

    def __post_init__(self) -> None:
        self.data = {
            "version": self.target.number,
            "concurrency": self.concurrency,
            "planned": len(self.tests),
            "wall_seconds": 0.0,
            "items": [],
        }


class Batches:
    """Batches of the owner. Requests never go through a chat, so no hook follows them."""

    def __init__(self, service):
        self.service = service
        self._live: dict[uuid.UUID, dict] = {}
        self._asked: set[uuid.UUID] = set()

    async def recover(self) -> None:
        """After a restart, close what was running and remove the copies it left."""
        await asyncio.to_thread(shutil.rmtree, _place(), ignore_errors=True)
        async with self.service.sessions() as db:
            await db.execute(
                update(HarnessBatch)
                .where(HarnessBatch.status == "running")
                .values(status="interrupted", reason="앱이 다시 시작되어 중단되었습니다.")
            )
            await db.commit()

    # --- start and stop ----------------------------------------------------

    async def start(
        self,
        user_id: uuid.UUID,
        kind: str,
        version_id: uuid.UUID,
        other_id: uuid.UUID | None = None,
        count: int | None = None,
        concurrency: int = 1,
    ) -> dict:
        harness_id, target = await self._target(user_id, version_id)
        skipped: list[str] = []
        if kind == "mock":
            calls = await self._recorded(user_id, version_id, target.harness)
            tests = _repeat([t for t in target.harness.tests if t.id in calls], count or MOCK_COUNT)
            skipped = [t.name for t in target.harness.tests if t.id not in calls]
            groups = [Group(target, tests, level) for level in MOCK_LEVELS]
        elif kind == "live":
            # The owner's own examples say most about real work, so they come first.
            tests = sorted(target.harness.tests, key=lambda t: t.author != "user")
            groups = [Group(target, _repeat(tests, count or LIVE_COUNT), concurrency)]
        else:
            other_harness, other = await self._target(user_id, other_id)
            if other_harness != harness_id or other.number == target.number:
                raise ServiceError("같은 하네스의 서로 다른 두 버전을 골라 주세요.", 422)
            pair = sorted((target, other), key=lambda t: t.number)
            tests, skipped = _shared_tests(*pair)
            groups = [Group(t, tests, concurrency) for t in pair]
        if not groups[0].tests:
            raise ServiceError("실행할 테스트가 없습니다.", 422)
        login = await claude_client.login_problem() if kind != "mock" else None
        if problem := (login and claude_client.MESSAGES[login]) or await sandbox.problem():
            raise ServiceError(problem)
        async with self.service.hooks.paused():
            if self.service.tasks:
                raise ServiceError("진행 중인 작업이 끝난 뒤에 시작해 주세요.")
            lock = await acquire_pipeline_lock(str(user_id))
            if lock is None:
                raise ServiceError("이 계정의 다른 실행이 끝난 뒤에 시작해 주세요.")
            result = {"groups": [g.data for g in groups], "skipped_tests": skipped}
            row = HarnessBatch(id=uuid.uuid4(), harness_id=harness_id, kind=kind, result=result)
            self._live[row.id] = result
            try:
                async with self.service.sessions() as db:
                    db.add(row)
                    await db.commit()
            except BaseException:
                self._live.pop(row.id, None)
                await lock.release()
                raise
            base = _place() / str(row.id)
            if kind == "mock":

                async def run(on: Target, test: HarnessTest) -> dict:
                    return await _replay(base, str(row.id), on, test, calls[test.id])
            else:

                async def run(on: Target, test: HarnessTest) -> dict:
                    made = await run_trial(
                        self.service.server, base, str(row.id), on.harness, on.root, test
                    )
                    return {k: made[k] for k in ("status", "reason", "seconds", "usage", "actual")}

            self.service.track(row.id, self._run(row.id, base, groups, run, lock))
        return await self.show(user_id, row.id)

    async def cancel(self, user_id: uuid.UUID, batch_id: uuid.UUID) -> bool:
        await self._owned(user_id, batch_id)
        self._asked.add(batch_id)
        try:
            return await self.service.cancel(batch_id)
        finally:
            self._asked.discard(batch_id)

    # --- run ---------------------------------------------------------------

    async def _run(
        self, batch_id: uuid.UUID, base: Path, groups: list[Group], run: Runner, lock: PipelineLock
    ) -> None:
        status, reason = "interrupted", "앱이 종료되어 중단되었습니다."
        saving = asyncio.create_task(self._keep_saving(batch_id))
        try:
            for group in groups:
                if stopped := await self._run_group(group, run, lock):
                    status, reason = stopped
                    break
            else:
                status, reason = "done", None
        except asyncio.CancelledError:
            if batch_id in self._asked:
                status, reason = "cancelled", "사용자가 중지했습니다."
            raise
        except Exception:
            log.exception("batch crashed")
            status, reason = "failed", "예상하지 못한 오류로 중단되었습니다."
        finally:
            saving.cancel()
            await asyncio.shield(self._finish(batch_id, base, status, reason, lock))

    async def _run_group(
        self, group: Group, run: Runner, lock: PipelineLock
    ) -> tuple[str, str] | None:
        """Run the requests of a group. Returns why no more may start, if that happened."""
        waiting = iter(enumerate(group.tests, 1))
        stopped: list[tuple[str, str]] = []
        started = time.monotonic()

        async def worker() -> None:
            for number, test in waiting:
                if lock.lost and not stopped:
                    stopped.append(("stopped", "실행 잠금을 잃어 새 요청을 시작하지 않았습니다."))
                if stopped:
                    return
                try:
                    made = await run(group.target, test)
                except claude_client.ClaudeError as exc:
                    if exc.code not in STOP:
                        raise
                    # What already runs may end, but nothing new starts.
                    stopped.append(("limited", str(exc)))
                    return
                except sandbox.SandboxError as exc:
                    made = {"status": "error", "reason": str(exc), "seconds": None}
                if asyncio.current_task().cancelling():
                    # Cleaning up a container failed and hid that this was cancelled.
                    raise asyncio.CancelledError
                group.data["items"].append({"n": number, "test": test.id, "name": test.name} | made)
                group.data["wall_seconds"] = round(time.monotonic() - started, 2)

        try:
            async with asyncio.TaskGroup() as tasks:
                for _ in range(group.concurrency):
                    tasks.create_task(worker())
        except BaseExceptionGroup as exc:
            raise exc.exceptions[0] from None
        return stopped[0] if stopped else None

    async def _keep_saving(self, batch_id: uuid.UUID) -> None:
        """Keep what is measured so far, so that a restart does not lose all of it."""
        while True:
            await asyncio.sleep(SAVE_SECONDS)
            try:
                await self._save(batch_id)
            except Exception:
                log.warning("batch progress was not saved", exc_info=True)

    async def _save(self, batch_id: uuid.UUID, **values) -> None:
        # A copy, because the workers keep adding to the original.
        result = json.loads(json.dumps(self._live[batch_id]))
        async with self.service.sessions() as db:
            await db.execute(
                update(HarnessBatch)
                .where(HarnessBatch.id == batch_id)
                .values(result=result, **values)
            )
            await db.commit()

    async def _finish(
        self, batch_id: uuid.UUID, base: Path, status: str, reason: str | None, lock: PipelineLock
    ) -> None:
        try:
            await asyncio.to_thread(shutil.rmtree, base, ignore_errors=True)
            await self._save(batch_id, status=status, reason=reason)
        finally:
            self._live.pop(batch_id, None)
            await lock.release()

    # --- look --------------------------------------------------------------

    async def of_harness(self, user_id: uuid.UUID, harness_id: uuid.UUID) -> list[dict]:
        live = set(self._live)
        async with self.service.sessions() as db:
            query = (
                select(HarnessBatch)
                .join(HarnessRow, HarnessRow.id == HarnessBatch.harness_id)
                .where(HarnessRow.user_id == user_id, HarnessBatch.harness_id == harness_id)
                .order_by(HarnessBatch.created_at.desc())
                .limit(KEPT)
            )
            rows = (await db.scalars(query)).all()
        views = [self._view(row) for row in rows]
        for view in views:
            if view["status"] == "running" and view["id"] not in live | set(self._live):
                view |= {"status": "interrupted", "reason": "마지막 결과를 저장하지 못했습니다."}
        return views

    async def show(self, user_id: uuid.UUID, batch_id: uuid.UUID) -> dict:
        return self._view(await self._owned(user_id, batch_id))

    def _view(self, row: HarnessBatch) -> dict:
        result = self._live.get(row.id) or row.result
        view = {
            "id": row.id,
            "kind": row.kind,
            "status": row.status,
            "reason": row.reason,
            "created_at": row.created_at,
            "groups": [summary(g) for g in result["groups"]],
            "skipped_tests": result["skipped_tests"],
            "differences": [],
        }
        if row.kind == "compare":
            view["differences"] = differences(*result["groups"])
        return view

    async def _owned(self, user_id: uuid.UUID, batch_id: uuid.UUID) -> HarnessBatch:
        async with self.service.sessions() as db:
            row = await db.get(HarnessBatch, batch_id)
            harness = row and await db.get(HarnessRow, row.harness_id)
        if not harness or harness.user_id != user_id:
            raise ServiceError("테스트 기록을 찾을 수 없습니다.", 404)
        return row

    async def _target(
        self, user_id: uuid.UUID, version_id: uuid.UUID | None
    ) -> tuple[uuid.UUID, Target]:
        async with self.service.sessions() as db:
            version = version_id and await db.get(HarnessVersion, version_id)
            harness = version and await db.get(HarnessRow, version.harness_id)
        if not harness or harness.user_id != user_id:
            raise ServiceError("승인된 하네스를 골라 주세요.", 404)
        content, root, _, number = await self.service.load_version(version_id)
        if content.model != settings.HARNESS_MODEL:
            raise ServiceError(f"이 하네스는 {content.model}로 승인되었습니다.")
        return harness.id, Target(number, content, root)

    async def _recorded(
        self, user_id: uuid.UUID, version_id: uuid.UUID, harness: Harness
    ) -> dict[str, list[dict]]:
        """The tool calls that passed each test when this version was built."""
        async with self.service.sessions() as db:
            query = select(HarnessChat).where(
                HarnessChat.user_id == user_id, HarnessChat.mode == "build"
            )
            chats = (await db.scalars(query)).all()
        states = [c.state for c in chats if c.state.get("approved_version") == str(version_id)]
        results = states[0].get("results", {}) if states else {}
        found = {}
        for test in harness.tests:
            seen = results.get(test.id, {})
            calls = _good_calls(seen.get("calls", []))
            if seen.get("status") == PASSED and _replayable(calls):
                found[test.id] = calls
        if not found:
            raise ServiceError("다시 보낼 수 있는 도구 호출 기록이 없어 모의 테스트를 못 합니다.")
        return found


def _place() -> Path:
    return bundle.home() / "batches"


async def _replay(
    base: Path, run_id: str, on: Target, test: HarnessTest, calls: list[dict]
) -> dict:
    """Send fixed tool calls through the same gate and containers, without a model."""
    place, workspace = make_place(base, test)
    workspace.prepare()

    async def emit(kind: str, data: dict) -> None:
        return None

    box = Toolbox(
        run_id, on.harness, on.root / "tools", workspace, emit, synthetic=test.author == "model"
    )
    started, problem = time.monotonic(), None
    latest, made = "", {}  # result ids of the recording and what stands for them now
    try:
        for call in calls:
            arguments = dict(call["arguments"])
            if call["tool"] == "save_result":
                arguments["result_id"] = made.get(arguments["result_id"], latest)
            answer = await box.call(call["tool"], arguments)
            if answer.get("status") in ("denied", "approval_required", "error"):
                kind = "error" if answer["status"] == "error" else "failed"
                problem = {"status": kind, "reason": answer.get("reason") or answer.get("message")}
                break
            if call["tool"] not in BASE_SPECS:
                latest = made[call.get("result_id")] = answer["result_id"]
    finally:
        await box.close()
        shutil.rmtree(place, ignore_errors=True)
    seconds = round(time.monotonic() - started, 3)
    if problem is None:
        done = agent.Outcome("completed", "", "", "", seconds, 0, {}, saved=box.saved)
        problem = {k: verdict(on.harness, test, done)[k] for k in ("status", "reason")}
    return problem | {"seconds": seconds}


def _good_calls(events: list[dict]) -> list[dict]:
    """The calls that ran, without the ones that failed and were repeated."""
    calls: list[dict] = []
    for event in events:
        if event["event"] == "tool_started":
            kept = ("tool", "arguments", "call", "result_id")
            calls.append({k: event[k] for k in kept if k in event})
        elif event["event"] == "tool_failed":
            for index in reversed(range(len(calls))):
                same = calls[index]["tool"] == event["tool"]
                if same and calls[index].get("call") == event.get("call"):
                    del calls[index]
                    break
    return calls


def _replayable(calls: list[dict]) -> bool:
    """Whether the recording says what was saved. Older ones do not name the result of a call."""
    saved = [c["arguments"].get("result_id") for c in calls if c["tool"] == "save_result"]
    results = [c.get("result_id") for c in calls if c["tool"] not in BASE_SPECS]
    return bool(saved) and (len(results) == 1 or set(saved) <= set(results) - {None})


def _repeat(tests: list[HarnessTest], count: int) -> list[HarnessTest]:
    return [tests[i % len(tests)] for i in range(count)] if tests else []


def _parts(harness: Harness) -> set[str]:
    return {f"skill:{s.name}" for s in harness.skills} | {f"hook:{h.id}" for h in harness.hooks}


def _shared_tests(old: Target, new: Target) -> tuple[list[HarnessTest], list[str]]:
    """Tests both versions can be judged by. A part only one of them has proves nothing."""
    both = _parts(old.harness) & _parts(new.harness)
    fair = [t for t in new.harness.tests if t.covers is None or t.covers in both]
    kept = {t.id for t in new.harness.tests}
    left = [t for t in new.harness.tests if t not in fair]
    left += [t for t in old.harness.tests if t.id not in kept]
    return fair, [t.name for t in left]


def summary(group: dict) -> dict:
    """Counts, speed and tokens of a group. The counts always add up to what was planned."""
    items = group["items"]
    counts = {s: sum(i["status"] == s for i in items) for s in STATUSES}
    times = sorted(i["seconds"] for i in items if i["seconds"] is not None)
    judged = counts[PASSED] + counts["failed"]
    tokens: dict[str, int] = {}
    for item in items:
        for key, value in item.get("usage", {}).items():
            tokens[key] = tokens.get(key, 0) + value
    wall = group["wall_seconds"]
    return {k: group[k] for k in ("version", "concurrency", "planned", "wall_seconds")} | {
        "counts": counts | {"not_run": group["planned"] - len(items)},
        "per_minute": round(len(items) * 60 / wall, 1) if wall else None,
        "mean_seconds": round(statistics.fmean(times), 2) if times else None,
        "p95_seconds": round(times[math.ceil(len(times) * 0.95) - 1], 2) if times else None,
        "match_rate": round(counts[PASSED] / judged, 4) if judged else None,
        "tokens": tokens,
        "problems": [
            {k: i[k] for k in ("n", "name", "status", "reason")}
            for i in sorted(items, key=lambda i: i["n"])
            if i["status"] != PASSED
        ][:KEPT],
    }


def differences(old: dict, new: dict) -> list[dict]:
    """Tests that both versions ran and that ended or came out differently."""
    before = {i["n"]: i for i in old["items"]}
    found = []
    for item in sorted(new["items"], key=lambda i: i["n"]):
        earlier = before.get(item["n"])
        if earlier is None:
            continue
        same = _canon(earlier.get("actual")) == _canon(item.get("actual"))
        if earlier["status"] != item["status"] or not same:
            keys = ("status", "reason", "actual")
            sides = [{k: side.get(k) for k in keys} for side in (earlier, item)]
            found.append({"name": item["name"], "old": sides[0], "new": sides[1]})
    return found


def _canon(tables: dict | None) -> dict | None:
    """Rows without their order, which no test looks at."""
    if tables is None:
        return None
    return {
        name: sorted(json.dumps([bundle.canon_cell(v) for v in row]) for row in rows)
        for name, rows in tables.items()
    }
