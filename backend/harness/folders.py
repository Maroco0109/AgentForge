"""Which folders on this machine a chat may use."""

import os
import stat
from pathlib import Path

from .bundle import TestFile, home

MAX_EXAMPLE_BYTES = 200_000


class FolderError(ValueError):
    """The linked folder cannot be used, for a reason the user can act on."""


def check_input_dir(raw: str) -> Path:
    """Resolve a folder the user wants to link, or say why it cannot be linked."""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise FolderError("전체 경로를 입력해 주세요.")
    try:
        real = path.resolve(strict=True)
    except (OSError, RuntimeError):
        raise FolderError("폴더를 찾을 수 없습니다.") from None
    if not real.is_dir():
        raise FolderError("폴더가 아닙니다.")
    user_home = Path.home().resolve()
    if user_home not in real.parents:
        raise FolderError("홈 폴더 안에 있는 하위 폴더만 연결할 수 있습니다.")
    parts = real.relative_to(user_home).parts
    if parts[0].casefold() == "library" or any(part.startswith(".") for part in parts):
        raise FolderError("숨김 폴더와 Library 폴더는 연결할 수 없습니다.")
    store = home()
    # The disk ignores case, so compare the folders themselves and not their names.
    same = [f for f in (store, *store.parents) if f.exists() and f.samefile(real)]
    inside = store.exists() and any(p.samefile(store) for p in real.parents)
    if same or inside:
        raise FolderError("AgentForge 저장 폴더는 연결할 수 없습니다.")
    return real


def chat_dir(chat_id) -> Path:
    return home() / "chats" / str(chat_id)


def decode_file(name: str, data: bytes) -> TestFile:
    """Keep an example file exactly as it is, together with its encoding."""
    if len(data) > MAX_EXAMPLE_BYTES:
        raise ValueError(f"{name}: 예시 파일은 200KB까지 넣을 수 있습니다.")
    bom = data.startswith(b"\xef\xbb\xbf")
    for encoding in ("utf-8-sig",) if bom else ("utf-8", "cp949"):
        try:
            file = TestFile.model_construct(
                name=name, content=data.decode(encoding), encoding=encoding
            )
            return TestFile.model_validate(file.model_dump())
        except UnicodeDecodeError:
            continue
        except ValueError:
            raise ValueError(f"{name}: 파일 이름을 쓸 수 없습니다.") from None
    raise ValueError(f"{name}: UTF-8 또는 CP949 텍스트 파일이 아닙니다.")


def read_folder(folder: Path) -> list[TestFile]:
    """Read the visible regular files of a linked folder. Links are not followed."""
    try:
        return _read_files(folder)
    except OSError as exc:
        name = Path(exc.filename).name if exc.filename else folder.name
        raise FolderError(f"{name}: 읽을 수 없습니다. 접근 권한을 확인해 주세요.") from None


def _read_files(folder: Path) -> list[TestFile]:
    files = []
    for name in sorted(os.listdir(folder)):
        if name.startswith(".") or not stat.S_ISREG(os.lstat(folder / name).st_mode):
            continue
        if len(files) == 10:
            raise ValueError("예시 폴더에는 파일을 10개까지 둘 수 있습니다.")
        handle = os.open(folder / name, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(handle, "rb") as file:
            files.append(decode_file(name, file.read(MAX_EXAMPLE_BYTES + 1)))
    if not files:
        raise ValueError("입력 폴더에 파일이 없습니다.")
    return files
