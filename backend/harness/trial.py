"""Run one stored test of a harness for real and compare what it saved with the answer."""

import shutil
import uuid
from pathlib import Path

from . import agent, bundle, claude_client
from .bundle import Harness, HarnessTest
from .toolbox import Workspace
from .toolserver import ToolServer

PASSED = "passed"
# Going on would only spend more calls that cannot succeed.
STOP = ("login_required", "not_subscription", "usage_limit", "extra_usage")
RETRY = ("timeout", "model_error", "login_slow")


def make_place(parent: Path, test: HarnessTest) -> tuple[Path, Workspace]:
    """A new folder with its own copy of the test's inputs and its own results."""
    place = parent / uuid.uuid4().hex
    inputs = place / "in"
    inputs.mkdir(parents=True)
    for file in test.files:
        (inputs / file.name).write_bytes(file.data())
    return place, Workspace(inputs, place / "output", place / "results")


async def run_trial(
    server: ToolServer, parent: Path, run_id: str, harness: Harness, root: Path, test: HarnessTest
) -> dict:
    """Run one test in its own folders. Nothing here starts a hook."""
    place, workspace = make_place(parent, test)
    calls: list[dict] = []

    async def emit(kind: str, data: dict) -> None:
        if kind in ("tool_started", "tool_denied", "tool_failed"):
            calls.append({"event": kind} | data)
        elif kind == "tool_finished" and "result_id" in data and data["tool"] != "save_result":
            # Which call made which result, so that the calls can be repeated later.
            for call in calls:
                if call["event"] == "tool_started" and call["call"] == data["call"]:
                    call["result_id"] = data["result_id"]

    result = {"status": "error", "reason": "", "actual": None, "seconds": None}
    result |= {"transient": False, "usage": {}}
    try:
        outcome = await agent.run_harness(
            server,
            harness,
            root,
            workspace,
            test.request,
            run_id=run_id,
            cwd=place / "session",
            emit=emit,
            synthetic=test.author == "model",
            today=test.today,
        )
        result |= verdict(harness, test, outcome)
        result |= {"seconds": outcome.seconds, "usage": outcome.usage}
        skill = (test.covers or "").removeprefix("skill:")
        if result["status"] == PASSED and skill != (test.covers or "") and not _read(calls, skill):
            result |= {"status": "failed", "reason": f"스킬을 읽지 않고 처리했습니다: {skill}"}
    except claude_client.ClaudeError as exc:
        if exc.code in STOP:
            raise
        result |= {"reason": str(exc), "transient": exc.code in RETRY}
    finally:
        shutil.rmtree(place, ignore_errors=True)
    return result | {"calls": calls}


def verdict(harness: Harness, test: HarnessTest, outcome: agent.Outcome) -> dict:
    """Judge by what was saved, never by what the reply says."""
    if outcome.pending:
        # In a new folder this means the same file was saved twice. A hook would wait here.
        return {"status": "failed", "reason": "덮어쓰기 승인이 필요해 끝내지 못했습니다."}
    if outcome.saved:
        actual = outcome.saved[-1].tables
        if outcome.question and test.expect == "result":
            return {
                "status": "question",
                "reason": f"저장한 뒤 되물었습니다: {outcome.question}",
                "actual": actual,
            }
        if test.expect == "question":
            return {"status": "failed", "reason": "묻지 않고 저장했습니다.", "actual": actual}
        # Every saved file stays in the user's folder, so a wrong earlier one counts too.
        wrong = [
            s.tables
            for s in outcome.saved
            if not bundle.same_tables(harness.outputs, s.tables, test.expected)
        ]
        same, actual = not wrong, wrong[0] if wrong else actual
        return {
            "status": PASSED if same else "failed",
            "reason": "" if same else "저장된 결과가 정답과 다릅니다.",
            "actual": actual,
        }
    if outcome.question:
        status = PASSED if test.expect == "question" else "question"
        return {"status": status, "reason": f"되물었습니다: {outcome.question}"}
    return {"status": "failed", "reason": f"결과를 저장하지 않았습니다: {outcome.text[:500]}"}


def _read(calls: list[dict], skill: str) -> bool:
    """Whether the run really read this skill, taken from the recorded calls."""
    return any(
        c["event"] == "tool_started"
        and c["tool"] == "read_skill"
        and c["arguments"].get("name") == skill
        for c in calls
    )
