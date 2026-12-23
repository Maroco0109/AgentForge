"""REST endpoints for the personal agent harness builder."""

import base64
import os
import stat
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field, ValidationError

from backend.gateway.auth import get_current_user
from backend.harness.builder import blockers
from backend.harness.bundle import (
    PERMISSIONS,
    Harness,
    HarnessError,
    HarnessTest,
    check_tables,
    safe_filename,
)
from backend.harness.folders import chat_dir, check_input_dir, decode_file, read_folder
from backend.harness.service import HarnessService, ServiceError
from backend.harness.toolbox import Workspace
from backend.shared.config import settings
from backend.shared.models import HarnessChat, User

router = APIRouter(prefix="/harness")


def get_service(request: Request, user: User = Depends(get_current_user)) -> HarnessService:
    """Only the owner may use it: every run spends the owner's own Claude subscription."""
    service = getattr(request.app.state, "harness", None)
    if service is None:
        raise HTTPException(404, "하네스 빌더가 꺼져 있습니다.")
    # Accounts are not verified, so a remote visitor must never reach this at all.
    if request.client is None or request.client.host not in ("127.0.0.1", "::1"):
        raise HTTPException(403, "이 Mac에서만 사용할 수 있습니다.")
    if user.email != settings.HARNESS_OWNER_EMAIL:
        raise HTTPException(403, "이 Mac의 소유자만 사용할 수 있습니다.")
    return service


async def get_chat(
    chat_id: uuid.UUID,
    service: HarnessService = Depends(get_service),
    user: User = Depends(get_current_user),
) -> HarnessChat:
    try:
        return await service.chat(chat_id, user.id)
    except ServiceError as exc:
        raise HTTPException(exc.status, str(exc)) from None


class ChatCreate(BaseModel):
    mode: Literal["build", "work"]
    version_id: uuid.UUID | None = None


class FolderLink(BaseModel):
    path: str = Field(min_length=1, max_length=1000)


class MessageSend(BaseModel):
    text: str = Field(min_length=1, max_length=10_000)


class ApprovalDecision(BaseModel):
    approve: bool


class AssumptionCheck(BaseModel):
    text: str
    confirmed: bool


class ExampleFile(BaseModel):
    name: str
    data: str = Field(max_length=400_000, description="base64")


class ExampleCreate(BaseModel):
    request: str = Field(min_length=1, max_length=2000)
    expected: dict[str, list[list[Any]]]
    files: list[ExampleFile] = Field(default_factory=list, max_length=10)


class AnswerCorrection(BaseModel):
    expected: dict[str, list[list[Any]]]


def show_chat(service: HarnessService, chat: HarnessChat) -> dict:
    return {
        "id": chat.id,
        "mode": chat.mode,
        "title": (chat.state.get("spec") or {}).get("title") or chat.title,
        "version_id": chat.version_id,
        "input_dir": chat.input_dir,
        "running": service.running(chat.id),
        "updated_at": chat.updated_at,
    }


@router.get("/status")
async def get_status(request: Request, user: User = Depends(get_current_user)) -> dict:
    """Say whether the builder can run, and if not, what the user has to fix."""
    if getattr(request.app.state, "harness", None) is None:
        return {"enabled": False, "ready": False, "model": settings.HARNESS_MODEL, "problems": []}
    return await get_service(request, user).status()


@router.get("/chats")
async def list_chats(
    service: HarnessService = Depends(get_service), user: User = Depends(get_current_user)
) -> list[dict]:
    return [show_chat(service, chat) for chat in await service.chats(user.id)]


@router.post("/chats", status_code=201)
async def create_chat(
    body: ChatCreate,
    service: HarnessService = Depends(get_service),
    user: User = Depends(get_current_user),
) -> dict:
    try:
        return show_chat(service, await service.create_chat(user.id, body.mode, body.version_id))
    except ServiceError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.get("/chats/{chat_id}")
async def read_chat(
    chat: HarnessChat = Depends(get_chat), service: HarnessService = Depends(get_service)
) -> dict:
    return show_chat(service, chat)


@router.get("/chats/{chat_id}/events")
async def read_events(
    after: int = Query(0, ge=0),
    chat: HarnessChat = Depends(get_chat),
    service: HarnessService = Depends(get_service),
) -> dict:
    """Return events after an id. The client polls this, so a lost connection loses nothing."""
    running = service.running(chat.id)
    events = await service.events(chat.id, after)
    keys = ("id", "run_id", "kind", "data", "created_at")
    return {"running": running, "events": [{k: getattr(e, k) for k in keys} for e in events]}


@router.put("/chats/{chat_id}/folder")
async def link_folder(
    body: FolderLink,
    chat: HarnessChat = Depends(get_chat),
    service: HarnessService = Depends(get_service),
) -> dict:
    try:
        return {"input_dir": await service.link_folder(chat, body.path)}
    except ServiceError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.post("/chats/{chat_id}/messages", status_code=202)
async def send_message(
    body: MessageSend,
    chat: HarnessChat = Depends(get_chat),
    service: HarnessService = Depends(get_service),
) -> dict:
    try:
        await service.send(chat, body.text)
    except ServiceError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    return {"accepted": True}


def build_chat(chat: HarnessChat = Depends(get_chat)) -> HarnessChat:
    if chat.mode != "build":
        raise HTTPException(404, "하네스를 만드는 대화가 아닙니다.")
    return chat


@router.get("/chats/{chat_id}/build")
async def read_build(
    chat: HarnessChat = Depends(build_chat), service: HarnessService = Depends(get_service)
) -> dict:
    """Everything the user needs to judge the draft: rules, code, permissions and results."""
    state = chat.state
    view = {
        "phase": state.get("phase", "idle"),
        "assumptions": state.get("assumptions", []),
        "approved_version": state.get("approved_version"),
        "changes": state.get("changes", ""),
        "harness": None,
        "tests": [],
        "blockers": [],
    }
    try:
        harness = service.draft(chat)
    except HarnessError as exc:
        return view | {"phase": "broken", "blockers": [str(exc)]}
    if harness is None:
        return view
    results = state["results"]
    keys = ("status", "reason", "actual", "seconds", "calls")
    return view | {
        "harness": harness.model_dump(exclude={"tests", "assumptions"})
        | {"permissions": PERMISSIONS},
        "tests": [
            exact(t.model_dump())
            | {k: exact(results[t.id][k]) for k in keys}
            | {"doubt": state.get("doubts", {}).get(t.id)}
            for t in harness.tests
        ],
        "blockers": blockers(state, harness),
    }


@router.put("/chats/{chat_id}/build/assumptions")
async def confirm_assumption(
    body: AssumptionCheck,
    chat: HarnessChat = Depends(build_chat),
    service: HarnessService = Depends(get_service),
) -> dict:
    try:
        await service.confirm(chat, body.text, body.confirmed)
    except ServiceError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    return {"confirmed": body.confirmed}


def _draft(service: HarnessService, chat: HarnessChat) -> Harness:
    try:
        harness = service.draft(chat)
    except HarnessError as exc:
        raise HTTPException(409, str(exc)) from None
    if harness is None:
        raise HTTPException(409, "먼저 하네스를 만들고 테스트를 마쳐야 합니다.")
    return harness


def _answer(harness: Harness, expected: dict, may_be_empty: bool = False) -> dict:
    """Check an answer the user typed against the harness's output tables."""
    if missing := [t.name for t in harness.outputs if t.name not in expected]:
        raise HTTPException(422, f"정답에 표가 빠졌습니다: {', '.join(missing)}")
    if errors := check_tables(harness.outputs, expected):
        raise HTTPException(422, "정답 형식이 맞지 않습니다: " + "; ".join(errors[:3]))
    if not may_be_empty and not any(expected.values()):
        raise HTTPException(422, "정답을 한 줄 이상 입력해 주세요.")
    return expected


def _build(service: HarnessService, chat: HarnessChat, work) -> dict:
    try:
        service.build(chat, work)
    except ServiceError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    return {"accepted": True}


@router.post("/chats/{chat_id}/build/examples", status_code=202)
async def add_example(
    body: ExampleCreate,
    chat: HarnessChat = Depends(build_chat),
    service: HarnessService = Depends(get_service),
) -> dict:
    """Test the draft on the user's own files and the answer they already know."""
    expected = _answer(_draft(service, chat), body.expected)
    try:
        if body.files:
            files = [
                decode_file(f.name, base64.b64decode(f.data, validate=True)) for f in body.files
            ]
        elif chat.input_dir:
            files = read_folder(check_input_dir(chat.input_dir))
        else:
            raise ValueError("예시 파일을 고르거나 입력 폴더를 연결해 주세요.")
        example = HarnessTest(
            id=f"u-{uuid.uuid4().hex[:8]}",
            name=f"내 예시: {body.request[:40]}",
            author="user",
            request=body.request,
            files=files,
            expected=expected,
            confirmed_by_user=True,
        )
    except ValidationError:
        raise HTTPException(422, "예시 파일은 1~10개를 서로 다른 이름으로 넣어 주세요.") from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return _build(service, chat, lambda builder: builder.add_example(example))


@router.delete("/chats/{chat_id}/build/examples/{test_id}", status_code=202)
async def remove_example(
    test_id: str,
    chat: HarnessChat = Depends(build_chat),
    service: HarnessService = Depends(get_service),
) -> dict:
    if not any(t.id == test_id and t.author == "user" for t in _draft(service, chat).tests):
        raise HTTPException(404, "직접 넣은 예시만 지울 수 있습니다.")
    return _build(service, chat, lambda builder: builder.remove_example(test_id))


@router.put("/chats/{chat_id}/build/tests/{test_id}/answer", status_code=202)
async def correct_answer(
    test_id: str,
    body: AnswerCorrection,
    chat: HarnessChat = Depends(build_chat),
    service: HarnessService = Depends(get_service),
) -> dict:
    harness = _draft(service, chat)
    found = [t for t in harness.tests if t.id == test_id]
    if not found:
        raise HTTPException(404, "테스트를 찾을 수 없습니다.")
    expected = _answer(harness, body.expected, may_be_empty=found[0].author == "model")
    return _build(service, chat, lambda builder: builder.correct_answer(test_id, expected))


@router.post("/chats/{chat_id}/build/fix", status_code=202)
async def fix_failures(
    chat: HarnessChat = Depends(build_chat), service: HarnessService = Depends(get_service)
) -> dict:
    _draft(service, chat)
    return _build(service, chat, lambda builder: builder.fix_failures())


@router.post("/chats/{chat_id}/build/approve")
async def approve_harness(
    chat: HarnessChat = Depends(build_chat), service: HarnessService = Depends(get_service)
) -> dict:
    try:
        return await service.approve(chat.id, chat.user_id)
    except ServiceError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    except HarnessError as exc:
        raise HTTPException(409, str(exc)) from None


@router.get("/harnesses")
async def list_harnesses(
    service: HarnessService = Depends(get_service), user: User = Depends(get_current_user)
) -> list[dict]:
    return await service.harnesses(user.id)


@router.post("/chats/{chat_id}/cancel")
async def cancel_run(
    chat: HarnessChat = Depends(get_chat), service: HarnessService = Depends(get_service)
) -> dict:
    return {"cancelled": await service.cancel(chat.id)}


@router.post("/chats/{chat_id}/approvals/{approval_id}")
async def decide_approval(
    approval_id: uuid.UUID,
    body: ApprovalDecision,
    chat: HarnessChat = Depends(get_chat),
    service: HarnessService = Depends(get_service),
) -> dict:
    try:
        await service.decide(chat, approval_id, body.approve)
    except ServiceError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    return {"approved": body.approve}


@router.get("/chats/{chat_id}/harness")
async def read_harness(
    chat: HarnessChat = Depends(get_chat), service: HarnessService = Depends(get_service)
) -> dict:
    """What the approved harness of a work chat does."""
    if chat.mode != "work":
        raise HTTPException(404, "업무 대화가 아닙니다.")
    try:
        harness, _, _ = await service.approved(chat)
    except HarnessError as exc:
        raise HTTPException(409, str(exc)) from None
    return harness.model_dump(
        include={"title", "summary", "inputs", "rules", "assumptions", "outputs", "model"}
    )


def exact(value: Any) -> Any:
    """Send integers that JavaScript would round as text, so the user sees what is saved."""
    if isinstance(value, dict):
        return {k: exact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [exact(v) for v in value]
    return str(value) if type(value) is int and abs(value) > 2**53 - 1 else value


@router.get("/chats/{chat_id}/results/{result_id}")
async def read_result(result_id: str, chat: HarnessChat = Depends(get_chat)) -> dict:
    """Return the tables a tool computed, exactly as they were saved."""
    base = chat_dir(chat.id)
    tables = Workspace(base, base / "output", base / "results").result(result_id)
    if tables is None:
        raise HTTPException(404, "결과를 찾을 수 없습니다.")
    return exact(tables)


@router.get("/chats/{chat_id}/files/{filename}")
async def download_file(filename: str, chat: HarnessChat = Depends(get_chat)) -> Response:
    """Download a saved result. Links are not followed."""
    try:
        path = chat_dir(chat.id) / "output" / safe_filename(filename)
        handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (ValueError, OSError):
        raise HTTPException(404, "파일을 찾을 수 없습니다.") from None
    with os.fdopen(handle, "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise HTTPException(404, "파일을 찾을 수 없습니다.")
        return Response(
            file.read(),
            media_type="application/octet-stream",
            headers={"X-Content-Type-Options": "nosniff"},
        )
