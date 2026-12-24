"""Tools of one run: built-in tools plus the harness's own generated tools."""

import asyncio
import csv
import io
import json
import os
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import sandbox
from .bundle import BASE_TOOLS, CHAT_TOOLS, Harness, TableSpec, check_tables
from .gate import Decision, Policy, Verdict, decide

BUILTIN = Path(__file__).parent / "builtin"
BUILTIN_TIMEOUT = 15
Emit = Callable[[str, dict], Awaitable[None]]
ChatTools = dict[str, Callable[[dict], Awaitable[dict]]]


def _object(**props: dict) -> dict:
    return {"type": "object", "properties": props, "required": list(props)}


TEXT = {"type": "string"}
BASE_SPECS: dict[str, tuple[str, dict]] = {
    "list_files": ("입력 폴더에 있는 파일 목록을 돌려준다.", _object()),
    "preview_file": (
        "입력 파일의 열 이름, 값의 종류, 가린 예시를 돌려준다. 실제 값은 보여주지 않는다.",
        _object(file=TEXT),
    ),
    "read_skill": ("이 하네스에 등록된 스킬의 절차를 읽는다.", _object(name=TEXT)),
    "ask_user": (
        "결과가 달라질 수 있는데 요청과 규칙만으로 정할 수 없을 때 사용자에게 묻는다. "
        "호출한 뒤에는 더 진행하지 말고 답을 기다린다.",
        _object(question=TEXT),
    ),
    "save_result": (
        "계산 도구가 돌려준 result_id의 내용을 결과 폴더에 저장한다. "
        "파일 이름은 .csv 또는 .json으로 끝나야 한다. 표가 여러 개면 .json만 쓸 수 있다.",
        _object(result_id=TEXT, filename=TEXT),
    ),
}

CHAT_SPECS: dict[str, tuple[str, dict]] = {
    "add_repeated_work": (
        "반복되는 업무를 스킬이나 자동 실행으로 추가하고 싶다는 사용자의 요청을 전달한다. "
        "사용자의 말은 그대로 전달되고, 이력을 살펴 제안하는 새 대화가 열린다.",
        _object(),
    ),
    "list_hooks": ("이 하네스의 자동 실행과 상태, 다음 실행 시각을 돌려준다.", _object()),
    "stop_hook": (
        "사용자가 요청한 자동 실행을 일시정지한다. 해제는 사용자가 화면에서만 할 수 있다. "
        "hook에는 list_hooks가 돌려준 hook 값을 쓴다.",
        # Text in an input file may talk the model into this, so it must be easy to undo.
        _object(hook=TEXT, action=TEXT | {"enum": ["pause"]}),
    ),
}


@dataclass
class Workspace:
    """Folders of one conversation. Results stay on disk, so a resumed session finds them."""

    input_dir: Path
    output_dir: Path
    results_dir: Path

    def prepare(self) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.results_dir.mkdir(parents=True, exist_ok=True)

    def store(self, tables: dict) -> str:
        result_id = f"r_{uuid.uuid4().hex[:12]}"
        text = json.dumps(tables, ensure_ascii=False)
        (self.results_dir / f"{result_id}.json").write_text(text, encoding="utf-8")
        return result_id

    def result(self, result_id: str) -> dict | None:
        if not re.fullmatch(r"r_[0-9a-f]{12}", result_id):
            return None
        path = self.results_dir / f"{result_id}.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


@dataclass
class Saved:
    filename: str
    result_id: str
    tables: dict


@dataclass
class Toolbox:
    run_id: str
    harness: Harness
    tool_dir: Path
    workspace: Workspace
    emit: Emit
    synthetic: bool = False
    chat_tools: ChatTools = field(default_factory=dict)
    policy: Policy = field(init=False)
    saved: list[Saved] = field(default_factory=list)
    question: str | None = None
    pending: Decision | None = None
    closed: bool = False
    _active: set[asyncio.Task] = field(default_factory=set)
    _calls: int = 0

    def __post_init__(self) -> None:
        specs = {
            n: s for n, (_, s) in BASE_SPECS.items() if n != "read_skill" or self.harness.skills
        }
        specs |= {t.name: t.parameters for t in self.harness.tools}
        specs |= {n: CHAT_SPECS[n][1] for n in self.chat_tools}
        self.policy = Policy(tools=specs, output_dir=self.workspace.output_dir)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self.policy.tools)

    def describe(self) -> list[dict]:
        text = {n: d for n, (d, _) in (BASE_SPECS | CHAT_SPECS).items()} | {
            t.name: t.description for t in self.harness.tools
        }
        return [
            {"name": n, "description": text[n], "inputSchema": s}
            for n, s in self.policy.tools.items()
        ]

    async def call(self, tool: Any, arguments: Any) -> dict:
        """Judge, run and record one tool call."""
        text = self._save_text(arguments) if tool == "save_result" else None
        # No await between judging and marking the run as waiting, so parallel calls cannot slip by.
        decision = decide(self.policy, tool, arguments, text)
        if decision.verdict is not Verdict.DENY and tool == "save_result":
            if arguments["filename"].lower().endswith(".csv") and len(self.harness.outputs) > 1:
                decision = Decision(Verdict.DENY, "표가 여러 개라 .json으로 저장해야 합니다.")
        shown = arguments if isinstance(arguments, dict) else {}
        if decision.verdict is Verdict.DENY:
            await self.emit("tool_denied", {"tool": str(tool)[:80], "reason": decision.reason})
            return {"status": "denied", "reason": decision.reason}
        if decision.verdict is Verdict.ASK:
            self.policy.waiting, self.pending = True, decision
            await self.emit(
                "approval_requested",
                {
                    "tool": tool,
                    "arguments": shown,
                    "reason": decision.reason,
                    "target": decision.grant.target,
                    "content_hash": decision.grant.content_hash,
                },
            )
            return {
                "status": "approval_required",
                "message": f"{decision.reason} 사용자 승인이 필요합니다. 저장되지 않았습니다. "
                "더 진행하지 말고 승인을 기다린다고 짧게 알리세요.",
            }
        if tool == "ask_user":
            self.policy.waiting, self.question = True, arguments["question"]
        # Calls may overlap, so every event says which one it is about.
        self._calls += 1
        this = {"tool": tool, "call": self._calls}
        started = this | {"arguments": shown}
        if tool not in BASE_SPECS and tool not in CHAT_SPECS:
            started["inputs"] = self._input_names()
        await self.emit("tool_started", started)
        try:
            answer = await self._tracked(tool, arguments, decision)
        except sandbox.SandboxError as exc:
            # Tool errors often quote cell values, so real data gets the reduced message only.
            message = str(exc) if self.synthetic else exc.safe
            await self.emit("tool_failed", this | {"reason": message})
            return {"status": "error", "message": message}
        except (OSError, ValueError, OverflowError) as exc:
            message = f"도구 결과를 처리하지 못했습니다 ({type(exc).__name__})."
            await self.emit("tool_failed", this | {"reason": message})
            return {"status": "error", "message": message}
        await self.emit("tool_finished", this | _summary(answer))
        if "tables" in answer:
            # Only the model gets a shortened copy. The log above has the real row counts.
            answer["tables"] = _clip(answer["tables"])
        if answer.get("status") == "saved":
            path = str(self.workspace.output_dir / answer["filename"])
            saved = {"filename": answer["filename"], "result_id": answer["result_id"], "path": path}
            await self.emit("file_saved", saved)
        return answer

    async def _tracked(self, tool: str, arguments: dict, decision: Decision) -> dict:
        if self.closed:
            # The run ended while this call was being recorded.
            raise sandbox.SandboxError("실행이 중단되었습니다.")
        task = asyncio.create_task(self._run(tool, arguments, decision))
        self._active.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            if task.cancelled() and not asyncio.current_task().cancelling():
                raise sandbox.SandboxError("실행이 중단되었습니다.") from None
            raise
        finally:
            self._active.discard(task)

    async def close(self) -> None:
        """Refuse new calls and end the running ones together with their containers."""
        self.closed = self.policy.waiting = True
        tasks = list(self._active)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _run(self, tool: str, arguments: dict, decision: Decision) -> dict:
        if tool in ("list_files", "preview_file"):
            request = {"action": "list" if tool == "list_files" else "preview", **arguments}
            return await self._box("files.py", [self._input()], request)
        if tool == "read_skill":
            found = [s for s in self.harness.skills if s.name == arguments["name"]]
            return {"skill": found[0].body} if found else {"error": "등록되지 않은 스킬입니다."}
        if tool == "ask_user":
            return {"status": "asked", "message": "사용자에게 물었습니다. 답을 기다리세요."}
        if tool == "save_result":
            return await self._save(arguments, decision)
        if tool in self.chat_tools:
            return await self.chat_tools[tool](arguments)
        return await self._compute(tool, arguments)

    def _input_names(self) -> list[str]:
        """Files the tool could read, as recorded for the user."""
        with os.scandir(self.workspace.input_dir) as entries:
            files = [e.name for e in entries if e.is_file(follow_symlinks=False)]
        return sorted(n for n in files if not n.startswith("."))[:50]

    def _input(self) -> sandbox.Mount:
        return sandbox.Mount(self.workspace.input_dir, "/in")

    async def _box(self, script: str, mounts: list[sandbox.Mount], request: dict) -> dict:
        return await sandbox.run_json(
            self.run_id, mounts, BUILTIN / script, request, BUILTIN_TIMEOUT
        )

    async def _compute(self, tool: str, arguments: dict) -> dict:
        """Generated code sees its own file and the input folder, and nothing else."""
        tables = await sandbox.run_json(
            self.run_id,
            [self._input()],
            self.tool_dir / f"{tool}.py",
            arguments,
            self.harness.limits.tool_timeout_seconds,
        )
        if errors := check_tables(self.harness.outputs, tables):
            text = "도구 출력 형식 오류: "
            # An undeclared name comes from the tool's output, so it may be a value.
            safe = [e for e in errors if not e.startswith("undeclared")] or ["선언하지 않은 표"]
            raise sandbox.SandboxError(text + "; ".join(errors[:5]), text + "; ".join(safe[:5]))
        return {"result_id": self.workspace.store(tables), "tables": tables}

    def _save_text(self, arguments: Any) -> str | None:
        if not isinstance(arguments, dict):
            return None
        result_id, filename = arguments.get("result_id"), arguments.get("filename")
        if not isinstance(result_id, str) or not isinstance(filename, str):
            return None
        tables = self.workspace.result(result_id)
        return None if tables is None else render(self.harness.outputs, tables, filename)

    async def _save(self, arguments: dict, decision: Decision) -> dict:
        filename, result_id = arguments["filename"], arguments["result_id"]
        tables = self.workspace.result(result_id)
        request = {
            "filename": filename,
            "text": render(self.harness.outputs, tables, filename),
            "replace": decision.grant is not None,
            "token": uuid.uuid4().hex,
        }
        mount = sandbox.Mount(self.workspace.output_dir, "/out", writable=True)
        answer = await self._box("save.py", [mount], request)
        if not answer.get("saved"):
            raise sandbox.SandboxError(
                "저장하는 동안 같은 이름의 파일이 생겼습니다. 다시 시도하세요."
            )
        if decision.grant:
            self.policy.approved.discard(decision.grant)
        self.saved.append(Saved(filename, result_id, tables))
        return {"status": "saved", "filename": filename, "result_id": result_id}


def render(spec: list[TableSpec], tables: dict, filename: str) -> str:
    """Turn a stored result into file text. The model never retypes the numbers."""
    if not filename.lower().endswith(".csv"):
        named = {
            t.name: [dict(zip([c.name for c in t.columns], row)) for row in tables[t.name]]
            for t in spec
        }
        return json.dumps(named, ensure_ascii=False, indent=2) + "\n"
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow([_cell(c.name) for c in spec[0].columns])
    writer.writerows([_cell(v) for v in row] for row in tables[spec[0].name])
    return "\ufeff" + out.getvalue()


def _cell(value: Any) -> Any:
    """Stop spreadsheet apps from running text that looks like a formula."""
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return "" if value is None else value


def _clip(tables: dict, limit: int = 200) -> dict:
    return {
        n: rows if len(rows) <= limit else rows[:limit] + [[f"... 외 {len(rows) - limit}행"]]
        for n, rows in tables.items()
    }


def _summary(answer: dict) -> dict:
    keys = ("result_id", "filename", "status", "error")
    summary = {k: answer[k] for k in keys if k in answer}
    if "tables" in answer:
        summary["row_counts"] = {n: len(rows) for n, rows in answer["tables"].items()}
    if "files" in answer:
        summary["files"] = [f["name"] for f in answer["files"]]
    return summary


assert (*BASE_SPECS, *CHAT_SPECS) == BASE_TOOLS + CHAT_TOOLS
