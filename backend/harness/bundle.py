"""Harness format: validation, storage, content hash and immutable versions."""

import ast
import hashlib
import json
import os
import re
import shutil
import sys
import unicodedata
import uuid
from datetime import date
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .schedule import Schedule
from .schema_check import check_schema

BASE_TOOLS = ("list_files", "preview_file", "read_skill", "ask_user", "save_result")
# Only in a conversation with the user, never in tests or in runs that a hook started.
CHAT_TOOLS = ("add_repeated_work", "list_hooks", "stop_hook")
NAME = r"^[a-z][a-z0-9_]{1,40}$"
SLUG = r"^[a-z0-9][a-z0-9-]{1,60}$"


class HarnessError(Exception):
    """A harness that is malformed, changed after approval, or missing."""


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Column(Strict):
    name: str = Field(min_length=1, max_length=80)
    type: Literal["text", "integer", "number"]
    description: str = ""


class TableSpec(Strict):
    """One output table. Tools, tests and the user's confirmed answers all share it."""

    name: str = Field(pattern=NAME)
    description: str = ""
    columns: list[Column] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def unique_columns(self):
        if len({c.name for c in self.columns}) != len(self.columns):
            raise ValueError("column names must be unique")
        return self


class ToolSpec(Strict):
    name: str = Field(pattern=NAME)
    description: str = Field(min_length=1, max_length=2000)
    parameters: dict[str, Any]
    code: str = Field(min_length=1, max_length=60_000)

    @model_validator(mode="after")
    def valid_parameters(self):
        if self.parameters.get("type") != "object":
            raise ValueError("parameters must be an object schema")
        if errors := check_schema(self.parameters):
            raise ValueError("; ".join(errors))
        if self.name in BASE_TOOLS + CHAT_TOOLS:
            raise ValueError(f"'{self.name}' is a reserved tool name")
        return self


class Skill(Strict):
    name: str = Field(pattern=NAME)
    description: str = Field(min_length=1, max_length=400)
    body: str = Field(min_length=1, max_length=20_000)


class Hook(Strict):
    """A request that AgentForge sends by itself. The owner turns it on separately."""

    id: str = Field(pattern=NAME)
    kind: Literal["schedule", "after_run"]
    title: str = Field(min_length=1, max_length=80)
    request: str = Field(min_length=1, max_length=2000)
    schedule: Schedule | None = None

    @model_validator(mode="after")
    def schedule_only_when_scheduled(self):
        if (self.kind == "schedule") != (self.schedule is not None):
            raise ValueError("a schedule hook needs a schedule, and only that kind has one")
        return self

    def when(self) -> str:
        return self.schedule.text() if self.schedule else "업무 결과를 저장하고 끝난 뒤"


class TestFile(Strict):
    __test__ = False

    name: str
    content: str = Field(max_length=200_000)
    encoding: Literal["utf-8", "utf-8-sig", "cp949"] = "utf-8"

    @field_validator("name")
    @classmethod
    def plain_name(cls, value: str) -> str:
        return safe_filename(value)

    @model_validator(mode="after")
    def encodable(self):
        self.data()
        return self

    def data(self) -> bytes:
        try:
            return self.content.encode(self.encoding)
        except UnicodeEncodeError as exc:
            raise ValueError(f"{self.name} cannot be written as {self.encoding}") from exc


class HarnessTest(Strict):
    """`author` is set by AgentForge only. Values submitted by the model are discarded."""

    id: str = Field(pattern=r"^[a-z0-9_-]{1,40}$")
    name: str
    author: Literal["model", "user"]
    request: str = Field(min_length=1)
    files: list[TestFile] = Field(min_length=1, max_length=10)
    expect: Literal["result", "question"] = "result"
    expected: dict[str, list[list[Any]]] = Field(default_factory=dict)
    # True only after the owner wrote or corrected the expected answer.
    confirmed_by_user: bool = False
    # The added part this test is about: "skill:<name>" or "hook:<id>".
    covers: str | None = None
    # The date the agent is told, so that "last week" keeps its meaning when a test runs again.
    today: date | None = None

    @model_validator(mode="after")
    def distinct_files(self):
        # The disk ignores case and normalisation, so one file could silently replace another.
        names = {unicodedata.normalize("NFC", f.name).casefold() for f in self.files}
        if len(names) != len(self.files):
            raise ValueError("file names must be different")
        return self


class Limits(Strict):
    max_turns: int = Field(default=14, ge=1, le=40)
    timeout_seconds: int = Field(default=180, ge=10, le=900)
    tool_timeout_seconds: int = Field(default=20, ge=1, le=120)


class Harness(Strict):
    name: str = Field(pattern=SLUG)
    title: str = Field(min_length=1, max_length=80)
    summary: str = Field(min_length=1, max_length=600)
    model: str
    instructions: str = Field(min_length=1, max_length=30_000)
    rules: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    inputs: str = ""
    outputs: list[TableSpec] = Field(min_length=1, max_length=5)
    tools: list[ToolSpec] = Field(min_length=1, max_length=8)
    skills: list[Skill] = Field(default_factory=list, max_length=20)
    hooks: list[Hook] = Field(default_factory=list, max_length=10)
    tests: list[HarnessTest] = Field(default_factory=list)
    limits: Limits = Field(default_factory=Limits)

    @model_validator(mode="after")
    def unique_names(self):
        for label, names in (
            ("tool", [t.name for t in self.tools]),
            ("table", [t.name for t in self.outputs]),
            ("skill", [s.name for s in self.skills]),
            ("hook", [h.id for h in self.hooks]),
            ("test", [t.id for t in self.tests]),
        ):
            if len(set(names)) != len(names):
                raise ValueError(f"{label} names must be unique")
        return self


def safe_filename(name: str) -> str:
    """Accept a plain visible file name only: no folders, no hidden files, no controls."""
    if (
        not name
        or len(name.encode()) > 200
        or name.startswith(".")
        or name != name.strip()
        or re.search(r"[/\\\x00-\x1f\x7f]", name)
    ):
        raise ValueError(f"invalid file name: {name!r}")
    return name


def check_tool_code(code: str) -> list[str]:
    """Catch mistakes early. Safety comes from the container, not from this check."""
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError) as exc:
        return [f"syntax error: {exc}"]
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            modules.add("." if node.level else (node.module or "").split(".")[0])
    extra = sorted(m for m in modules if m not in sys.stdlib_module_names)
    return (
        [f"only the Python standard library is available, not: {', '.join(extra)}"] if extra else []
    )


def check_tables(spec: list[TableSpec], tables: Any) -> list[str]:
    """Check tool output or expected answers against the declared output tables."""
    if not isinstance(tables, dict):
        return ["output must be a JSON object of tables"]
    names = {t.name for t in spec}
    errors = [f"missing table '{n}'" for n in names - tables.keys()]
    errors += [f"undeclared table '{n}'" for n in tables.keys() - names]
    for table in spec:
        rows = tables.get(table.name, [])
        if not isinstance(rows, list):
            errors.append(f"{table.name}: must be a list of rows")
            continue
        for i, row in enumerate(rows):
            if not isinstance(row, list) or len(row) != len(table.columns):
                errors.append(f"{table.name}[{i}]: must have {len(table.columns)} values")
                break
            bad = [c.name for c, v in zip(table.columns, row) if not _fits(c.type, v)]
            if bad:
                errors.append(f"{table.name}[{i}]: wrong type in {', '.join(bad)}")
                break
    return errors


def _fits(kind: str, value: Any) -> bool:
    if value is None:
        return True
    if kind == "text":
        return isinstance(value, str)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return kind == "number" or float(value).is_integer()


def same_tables(spec: list[TableSpec], left: dict, right: dict) -> bool:
    """Compare tables by value. Row order does not matter; duplicate rows do."""

    def canon(tables: dict) -> dict:
        return {
            t.name: sorted(
                json.dumps([canon_cell(v) for v in row], ensure_ascii=False)
                for row in tables.get(t.name, [])
            )
            for t in spec
        }

    return canon(left) == canon(right)


def canon_cell(value: Any) -> Any:
    if isinstance(value, str):
        return value.strip() or None  # an empty cell; a saved CSV cannot tell the two apart
    if value is None or isinstance(value, int):
        return value  # as a float, large whole numbers would lose digits
    number = round(value, 6)
    return int(number) if number.is_integer() else number


# --- storage -----------------------------------------------------------------


def home() -> Path:
    from backend.shared.config import settings

    return Path(settings.HARNESS_HOME).expanduser().resolve()


def _dump(data: Any) -> str:
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False)


def write_files(root: Path, harness: Harness) -> None:
    data = harness.model_dump(mode="json")
    parts: dict[str, str] = {
        "instructions.md": data.pop("instructions"),
        "hooks.yaml": _dump(data.pop("hooks")),
    }
    tools, skills, tests = data.pop("tools"), data.pop("skills"), data.pop("tests")
    for tool in tools:
        parts[f"tools/{tool['name']}.py"] = tool.pop("code")
        parts[f"tools/{tool['name']}.json"] = json.dumps(tool, ensure_ascii=False, indent=2)
    for skill in skills:
        front = _dump({"name": skill["name"], "description": skill["description"]})
        parts[f"skills/{skill['name']}/SKILL.md"] = f"---\n{front}---\n{skill['body']}"
    for test in tests:
        parts[f"tests/{test['id']}.json"] = json.dumps(test, ensure_ascii=False, indent=2)
    data["tools"] = [t["name"] for t in tools]
    data["skills"] = [s["name"] for s in skills]
    data["tests"] = [t["id"] for t in tests]
    data["permissions"] = PERMISSIONS
    parts["harness.yaml"] = _dump(data)
    for relative, text in parts.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="")


# Fixed in the first version. A harness cannot widen its own permissions.
PERMISSIONS = {
    "allow": ["read linked input folder", "create new file in conversation output folder"],
    "ask": ["overwrite file in conversation output folder"],
    "deny": ["delete", "paths outside linked folders", "tools not in this harness", "network"],
}


def content_hash(root: Path) -> str:
    """Hash every path and byte. Links and special files are refused, not followed."""
    if root.is_symlink() or not root.is_dir():
        raise HarnessError(f"harness folder is missing: {root.name}")
    try:
        return _digest(root)
    except OSError as exc:
        raise HarnessError(f"harness folder cannot be read: {root.name}") from exc


def _digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise HarnessError(f"unexpected entry in harness: {path.relative_to(root)}")
        if path.is_file():
            name = path.relative_to(root).as_posix().encode()
            body = path.read_bytes()
            digest.update(len(name).to_bytes(8, "big") + name + len(body).to_bytes(8, "big") + body)
    return digest.hexdigest()


def write_draft(harness: Harness, draft_id: str) -> tuple[Path, str]:
    """Write a draft folder from scratch and return it with its hash."""
    root = home() / "drafts" / str(uuid.UUID(draft_id))
    staging = root.with_name(f".{root.name}.{uuid.uuid4().hex}")
    staging.mkdir(parents=True)
    write_files(staging, harness)
    shutil.rmtree(root, ignore_errors=True)
    os.replace(staging, root)
    return root, content_hash(root)


def load(root: Path, expected_hash: str | None = None) -> Harness:
    """Load a harness. With an expected hash, refuse content that differs from it."""
    if expected_hash is not None and content_hash(root) != expected_hash:
        raise HarnessError("harness content changed after it was approved")
    try:
        data = yaml.safe_load((root / "harness.yaml").read_text(encoding="utf-8"))
        data.pop("permissions", None)
        data["instructions"] = _read(root / "instructions.md")
        data["hooks"] = yaml.safe_load(_read(root / "hooks.yaml")) or []
        data["tools"] = [
            json.loads(_read(root / f"tools/{n}.json")) | {"code": _read(root / f"tools/{n}.py")}
            for n in data["tools"]
        ]
        data["skills"] = [_read_skill(root / f"skills/{n}/SKILL.md") for n in data["skills"]]
        data["tests"] = [json.loads(_read(root / f"tests/{n}.json")) for n in data["tests"]]
        return Harness.model_validate(data)
    except (OSError, KeyError, TypeError, ValueError, AttributeError, yaml.YAMLError) as exc:
        raise HarnessError(f"harness folder is not valid: {exc}") from exc


def _read(path: Path) -> str:
    with path.open(encoding="utf-8", newline="") as handle:
        return handle.read()


def _read_skill(path: Path) -> dict:
    front, body = _read(path).removeprefix("---\n").split("\n---\n", 1)
    return yaml.safe_load(front) | {"body": body}


def version_dir(slug: str, version: int) -> Path:
    if not re.match(SLUG, slug) or version < 1:
        raise HarnessError("invalid harness name or version")
    return home() / "harnesses" / slug / f"v{version}"


def discard_unrecorded(slug: str, version: int) -> None:
    """Remove a version folder that an interrupted approval left behind.

    Only for a number that the database does not know. A recorded version is never removed.
    """
    shutil.rmtree(version_dir(slug, version), ignore_errors=True)


def publish(draft: Path, tested_hash: str, slug: str, version: int, report: dict) -> Path:
    """Copy a tested draft to an immutable version folder. Never overwrites a version."""
    target = version_dir(slug, version)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise HarnessError(f"{slug} v{version} already exists")
    staging = target.with_name(f".{target.name}.{uuid.uuid4().hex}")
    try:
        shutil.copytree(draft, staging, symlinks=True)
        # Hash the copy, so a change between testing and approval cannot slip in.
        if content_hash(staging) != tested_hash:
            raise HarnessError("draft changed after it was tested")
        for path in staging.rglob("*"):
            if path.is_file():
                path.chmod(0o444)
        os.replace(staging, target)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    report_path = target.with_name(f"v{version}.report.json")
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return target
