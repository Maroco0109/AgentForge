"""The single place that decides whether a tool call may run."""

import errno
import hashlib
import os
import stat
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from .bundle import safe_filename
from .schema_check import check_value

SAVE_TYPES = (".csv", ".json")


class Verdict(str, Enum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


@dataclass(frozen=True)
class Grant:
    """One approval: this tool, this file, this exact content."""

    tool: str
    target: str
    content_hash: str


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    reason: str = ""
    grant: Grant | None = None


@dataclass
class Policy:
    """What one run may do. Built by AgentForge from the harness, never by the model."""

    tools: dict[str, dict]
    output_dir: Path
    approved: set[Grant] = field(default_factory=set)
    waiting: bool = False


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def decide(policy: Policy, tool: Any, arguments: Any, save_text: str | None = None) -> Decision:
    """Judge a call. Anything that cannot be judged is denied."""
    try:
        return _decide(policy, tool, arguments, save_text)
    except Exception as exc:  # noqa: BLE001 - an unexpected case must never allow a call
        return Decision(Verdict.DENY, f"판정할 수 없어 차단했습니다: {type(exc).__name__}")


def _decide(policy: Policy, tool: Any, arguments: Any, save_text: str | None) -> Decision:
    if policy.waiting:
        return Decision(Verdict.DENY, "사용자 응답을 기다리는 중입니다. 도구를 더 호출하지 마세요.")
    if not isinstance(tool, str) or tool not in policy.tools:
        return Decision(Verdict.DENY, "이 하네스에 없는 도구입니다.")
    if errors := check_value(policy.tools[tool], arguments):
        return Decision(Verdict.DENY, "; ".join(errors[:5]))
    if tool != "save_result":
        return Decision(Verdict.ALLOW)
    return _decide_save(policy, arguments["filename"], save_text)


def _decide_save(policy: Policy, filename: str, text: str | None) -> Decision:
    try:
        safe_filename(filename)
    except ValueError:
        return Decision(Verdict.DENY, "결과 폴더 안의 파일 이름만 쓸 수 있습니다.")
    if not filename.lower().endswith(SAVE_TYPES):
        return Decision(Verdict.DENY, f"저장 형식은 {', '.join(SAVE_TYPES)}만 지원합니다.")
    if text is None:
        return Decision(Verdict.DENY, "없는 result_id입니다. 도구가 돌려준 값을 쓰세요.")
    try:
        mode = os.lstat(policy.output_dir / filename).st_mode
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return Decision(Verdict.ALLOW)
        raise
    if not stat.S_ISREG(mode):
        return Decision(Verdict.DENY, "일반 파일이 아닌 대상에는 저장할 수 없습니다.")
    grant = Grant("save_result", filename, text_hash(text))
    if grant in policy.approved:
        return Decision(Verdict.ALLOW, "승인됨", grant)
    return Decision(Verdict.ASK, f"이미 있는 파일 '{filename}'을 덮어씁니다.", grant)
