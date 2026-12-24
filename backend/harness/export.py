"""Pack an approved version to take it elsewhere, after checking that nothing private is in it."""

import csv
import hashlib
import io
import json
import os
import re
import stat
import tempfile
import unicodedata
import uuid
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import select

from backend.shared.models import Harness as HarnessRow
from backend.shared.models import (
    HarnessChat,
    HarnessEvent,
    HarnessHook,
    HarnessHookRun,
    HarnessVersion,
)

from . import bundle
from .bundle import Harness
from .errors import ServiceError

MAX_FILES, MAX_BYTES, MAX_VALUES = 30, 2 * 1024 * 1024, 50_000
# A whole cell that is only a date, perhaps with a time. A longer number that starts like a year is
# an account or order number.
DATE = re.compile(
    r"(19|20)\d\d((0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])?"
    r"|\s?[-./년]\s?(0?[1-9]|1[0-2])(\s?[-./월]\s?(0?[1-9]|[12]\d|3[01]))?\s?[.월일]?)"
    r"([T\s]\s?\d{1,2}:\d\d(:\d\d([.,]\d+)?)?)?"
)

# Any of these means a key that works somewhere, so the export stops. Korean text may touch them,
# so they start where no English letter or digit comes before, and not at a word boundary.
SECRETS = {
    "비밀 키": r"-----BEGIN [A-Z ]*PRIVATE KEY",
    "API 키나 토큰": (
        r"(?<![A-Za-z0-9])(sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_\w{30,}"
        r"|AKIA[0-9A-Z]{16}|xox[abprs]-[A-Za-z0-9-]{10,}|AIza[\w-]{35}"
        r"|eyJ[\w-]{10,}\.eyJ[\w-]{10,}\.[\w-]{10,})"
    ),
    "로그인 정보가 든 주소": r"(?<![A-Za-z0-9])[a-z][a-z0-9+.-]{0,20}://[^\s/:@\"']{1,100}:[^\s/@\"']{1,200}@",
}
# These can be harmless, for example an invented phone number in a test, so the owner looks.
PRIVATE = {
    "비밀번호로 보이는 값": (
        r"(?i)(password|passwd|(?<![a-z])pw|비밀번호|패스워드|암호|secret|api[_-]?key|token)"
        r"([은는이가]|\s+is\b)?\\?[\"']?\s{0,3}"
        r"(([:=]\s{0,3}\\?[\"']?|\\?[\"'])[^\"'\s\\()\[\]{}가-힣]{6,}"
        r"|(?=[!-~]{0,60}\d)[^\"'\s\\()\[\]{}가-힣]{6,})"
    ),
    "주민등록번호": r"(?<!\d)\d{6}-[1-8]\d{6}(?!\d)",
    "카드번호": r"(?<!\d)\d{4}[- ]\d{4}[- ]\d{4}[- ]\d{4}(?!\d)",
    "사업자등록번호": r"(?<!\d)\d{3}-\d{2}-\d{5}(?!\d)",
    "전화번호": r"(?<!\d)01[016789][- ]?\d{3,4}[- ]?\d{4}(?!\d)",
    "이메일": r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}\.[A-Za-z0-9.-]{0,100}[A-Za-z]",
    "이 컴퓨터의 경로": r"(/Users/|/home/|[A-Z]:\\\\?Users\\)[^\s\"'/\\]+",
}


@dataclass
class Export:
    name: str
    files: dict[str, str]
    left_out: int = 0
    blocked: list[dict] = field(default_factory=list)
    review: list[dict] = field(default_factory=list)
    # Linked folders, or files in them, that could not be compared, so the owner knows what was
    # not checked.
    unchecked: list[str] = field(default_factory=list)
    # Words of the owner's files that any harness may use: what looks like a column name, and
    # words of two letters. Only the owner can tell a status from a name.
    words: list[str] = field(default_factory=list)

    @property
    def seen(self) -> str:
        """Names exactly what the owner was shown, so that a new finding is not waved through."""
        shown = json.dumps(
            [self.review, self.unchecked, self.words], ensure_ascii=False, sort_keys=True
        )
        return hashlib.sha256(shown.encode()).hexdigest()[:16]

    def view(self) -> dict:
        return {
            "name": self.name,
            "left_out": self.left_out,
            "blocked": self.blocked,
            "review": self.review,  # all of it, because `seen` says that the owner saw all of it
            "unchecked": self.unchecked,
            "words": self.words,
            "seen": self.seen,
        }

    def pack(self) -> bytes:
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
            for path, text in self.files.items():
                archive.writestr(path, text)
        return out.getvalue()


def prepare(harness: Harness, slug: str, number: int, report: dict, folders: list[str]) -> Export:
    """Build the folder again without the owner's own examples, then search all of it."""
    own = [t for t in harness.tests if t.author == "user"]
    kept = harness.model_copy(update={"tests": [t for t in harness.tests if t.author != "user"]})
    ids = {t.id for t in kept.tests}
    report = report | {
        "tests": [t for t in report.get("tests", []) if t.get("id") in ids],
        "examples_left_out": len(own),
    }
    made = Export(f"{slug}-v{number}", {}, len(own))
    with tempfile.TemporaryDirectory() as place:
        root = Path(place)
        bundle.write_files(root, kept)
        bundle.load(root)  # what leaves must still be a harness that can be read
        for path in sorted(p for p in root.rglob("*") if p.is_file()):
            name = f"{slug}/v{number}/{path.relative_to(root).as_posix()}"
            made.files[name] = path.read_text(encoding="utf-8")
    text = json.dumps(report, ensure_ascii=False, indent=2)
    made.files[f"{slug}/v{number}.report.json"] = text

    values, words = _values([file.content for test in own for file in test.files])
    for folder in folders:
        try:
            texts, unread = _read_texts(Path(folder))
            found, first = _values(texts)
            if len(found | values) > MAX_VALUES:
                raise ValueError("too many values to compare")
        except (OSError, ValueError):
            made.unchecked.append(folder)
            continue
        made.unchecked += unread
        values |= found
        words |= first
    names = {c.name for t in harness.outputs for c in t.columns} | {t.name for t in harness.outputs}
    searched = {path: _searchable(path, content) for path, content in made.files.items()}
    whole = "\n".join(searched.values())
    parts = {whole[i : i + 3] for i in range(len(whole))}
    values = sorted(v for v in values - names if _possible(v, parts) and _appears(v, whole))
    made.words = sorted(v for v in words - names - set(values) if _appears(v, whole))
    for path, content in searched.items():
        made.blocked += _found(SECRETS, path, content, show=False)
        made.review += _found(PRIVATE, path, content, show=True)
        made.review += [
            {"file": path, "kind": "실제 파일에 있는 값", "text": v}
            for v in values
            if _appears(v, content)
        ]
    return made


def _searchable(path: str, content: str) -> str:
    """The text as written, then every value as it reads.

    YAML breaks long lines and doubles quotes, and JSON escapes, so a name in the file need not
    stand there letter by letter.
    """
    parsed: Any = None
    if path.endswith(".json"):
        parsed = json.loads(content)
    elif path.endswith(".yaml"):
        parsed = yaml.safe_load(content)
    elif path.endswith("SKILL.md"):
        parsed = yaml.safe_load(content.removeprefix("---\n").split("\n---\n")[0])
    return unicodedata.normalize("NFC", "\n".join([content, *_leaves(parsed)]))


def _leaves(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for key, inner in value.items():
            yield str(key)
            yield from _leaves(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _leaves(inner)
    elif value is not None:
        yield str(value)


def _found(patterns: dict[str, str], path: str, content: str, show: bool) -> list[dict]:
    found = []
    for kind, pattern in patterns.items():
        for text in dict.fromkeys(m.group(0) for m in re.finditer(pattern, content)):
            found.append({"file": path, "kind": kind, "text": text if show else ""})
    return found


def _values(texts: list[str]) -> tuple[set[str], set[str]]:
    """Cells that could name someone or something, and words too common to say so."""
    values: set[str] = set()
    words: set[str] = set()

    def add(cell: str) -> None:
        cell = cell.strip(" \t\"'[]{}")
        if re.fullmatch(r"[가-힣]{2}", cell):
            words.add(cell)
        elif _telling(cell):
            values.add(cell)
            if re.fullmatch(r"-?[\d,.]+", cell):
                values.add(cell.replace(",", ""))

    for text in texts:
        lines = unicodedata.normalize("NFC", text).lstrip("\ufeff").splitlines()
        if not lines:
            continue
        for leaf in _json_leaves(text, lines):
            add(leaf)
        # Split plainly first. A broken quote or a huge cell stops the csv reader, not this.
        rows = [re.split(r"[,\t;|]", line) for line in lines]
        mark = max(",\t;|", key=lambda m: sum(line.count(m) for line in lines))
        try:
            quoted = list(csv.reader(lines, delimiter=mark))
        except csv.Error:
            quoted = []
        first = [c.strip(" \t\"'") for c in rows[0]]
        # Numbers in the first row, or nothing below it, mean that it is data.
        if len(rows) > 1 and not any(re.search(r"\d{3}|[:{\[]", c) for c in first):
            words |= {c for c in first if len(c) == 2 or _telling(c)}
            rows, quoted = rows[1:], quoted[1:]
        for cell in (c for row in quoted for c in row):
            add(cell)
        for row in rows:
            for cell in row:
                add(cell)
                label, colon, rest = cell.partition(":")
                if colon and re.search(r"[^\W\d]", label):  # "name: value", but not a time
                    label = label.strip(" \t\"'[]{}")
                    words |= {label} if len(label) == 2 or _telling(label) else set()
                    add(rest)
            if len(row) == 1:
                for word in row[0].split():
                    add(word)
    return values, words - {""}


def _json_leaves(text: str, lines: list[str]) -> Iterator[str]:
    """What JSON says, in one piece or line by line. It may escape every Korean letter."""
    for part in [text.lstrip("\ufeff"), *lines]:
        if part.lstrip()[:1] not in ("{", "["):
            continue
        try:
            yield from _leaves(json.loads(part))
        except (ValueError, RecursionError):
            continue


def _telling(cell: str) -> bool:
    if re.fullmatch(r"[\d\s.,:/년월일T-]*", cell):
        digits = re.sub(r"\D", "", cell)
        return len(digits) >= 6 and not DATE.fullmatch(cell)
    return 3 <= len(cell) <= 200


def _possible(value: str, parts: set[str]) -> bool:
    """Rule out most values quickly: every three letters in a row must be somewhere in the text."""
    return all(value[i : i + 3] in parts for i in range(len(value) - 2))


def _appears(value: str, content: str) -> bool:
    if value not in content:
        return False
    # A short number or English word also turns up inside others.
    if value.isascii():
        return re.search(rf"(?<![A-Za-z0-9]){re.escape(value)}(?![A-Za-z0-9])", content) is not None
    return True


def _read_texts(folder: Path) -> tuple[list[str], list[str]]:
    """Text of the visible regular files in a linked folder, and the paths that have none to read.

    Links are not followed.
    """
    if folder.resolve(strict=True) != folder:
        raise ValueError("the folder moved")
    texts, unread, left = [], [], MAX_BYTES * 5
    names = [n for n in sorted(os.listdir(folder)) if not n.startswith(".")]
    names = [n for n in names if stat.S_ISREG(os.lstat(folder / n).st_mode)]
    if len(names) > MAX_FILES:
        raise ValueError("too many files to compare")
    for name in names:
        try:
            handle = os.open(folder / name, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(handle, "rb") as file:
                data = file.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ValueError("too large to compare")
            texts.append(_decode(data))
        except (OSError, ValueError):
            unread.append(str(folder / name))
            continue
        left -= len(data)
        if left < 0:
            raise ValueError("too much to compare")
    return texts, unread


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp949"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError("not a text file")


async def linked_folders(sessions, harness_id: uuid.UUID) -> list[str]:
    """Every folder that was ever the input of this harness, also ones unlinked since."""
    async with sessions() as db:
        query = select(HarnessVersion.id).where(HarnessVersion.harness_id == harness_id)
        known = {str(v) for v in (await db.scalars(query)).all()}
        harness = await db.get(HarnessRow, harness_id)
        query = select(HarnessChat).where(HarnessChat.user_id == harness.user_id)
        chats = [
            c
            for c in (await db.scalars(query)).all()
            if str(c.version_id) in known or c.state.get("approved_version") in known
        ]
        linked = await db.scalars(
            select(HarnessEvent.data).where(
                HarnessEvent.kind == "folder_linked", HarnessEvent.chat_id.in_(c.id for c in chats)
            )
        )
        hooks = await db.scalars(
            select(HarnessHook.input_dir).where(HarnessHook.harness_id == harness_id)
        )
        runs = await db.scalars(
            select(HarnessHookRun.input_dir)
            .join(HarnessHook, HarnessHook.id == HarnessHookRun.hook_id)
            .where(HarnessHook.harness_id == harness_id)
        )
        folders = {c.input_dir for c in chats} | {data["path"] for data in linked}
        return sorted((folders | set(hooks) | set(runs)) - {None})


def check(made: Export, seen: str | None) -> bytes:
    """Give the file only when nothing blocks it and the owner saw everything else."""
    if made.blocked:
        raise ServiceError("인증 정보로 보이는 값이 있어 내보낼 수 없습니다.")
    if (made.review or made.unchecked or made.words) and seen != made.seen:
        raise ServiceError("확인할 내용이 있습니다. 검사 결과를 먼저 확인해 주세요.")
    return made.pack()
