"""REST endpoints for the personal agent harness builder."""

import base64
import os
import stat
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field, ValidationError, model_validator

from backend.gateway.auth import get_current_user
from backend.harness.builder import MIN_RESULT_TESTS, blockers, enough_tests, has_before
from backend.harness.bundle import (
    PERMISSIONS,
    Harness,
    HarnessError,
    HarnessTest,
    Hook,
    check_tables,
    safe_filename,
)
from backend.harness.errors import ServiceError
from backend.harness.export import Export, check
from backend.harness.folders import chat_dir, check_input_dir, decode_file, read_folder
from backend.harness.service import HarnessService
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


class ImproveRequest(BaseModel):
    text: str = Field(default="", max_length=2000)


class ProposalChoice(BaseModel):
    chosen: list[str] = Field(min_length=1, max_length=10)


class HookActivation(BaseModel):
    version_id: uuid.UUID
    key: str
    folder: str | None = Field(default=None, max_length=1000)


class HookChange(BaseModel):
    action: Literal["pause", "resume", "release"]


class HookRunDecision(BaseModel):
    rerun: bool


class BatchStart(BaseModel):
    kind: Literal["mock", "live", "compare"]
    version_id: uuid.UUID
    other_version_id: uuid.UUID | None = None
    count: int | None = Field(default=None, ge=1, le=200)
    concurrency: int = Field(default=1, ge=1, le=3)

    @model_validator(mode="after")
    def few_model_calls(self):
        if self.kind == "live" and (self.count or 0) > 20:
            raise ValueError("실제 모델은 한 번에 20건까지 실행할 수 있습니다.")
        return self


def show_chat(service: HarnessService, chat: HarnessChat) -> dict:
    return {
        "id": chat.id,
        "mode": chat.mode,
        "title": (chat.state.get("spec") or {}).get("title") or chat.title,
        "version_id": chat.version_id,
        "input_dir": chat.input_dir,
        "running": service.running(chat.id),
        "hook": (chat.state.get("hook") or {}).get("title"),
        "updated_at": chat.updated_at,
    }


@router.get("/status")
async def get_status(request: Request, user: User = Depends(get_current_user)) -> dict:
    """Say whether the builder can run, and if not, what the user has to fix."""
    if getattr(request.app.state, "harness", None) is None:
        return {"enabled": False, "ready": False, "model": None, "problems": []}
    return await get_service(request, user).status()


@router.get("/chats")
async def list_chats(
    service: HarnessService = Depends(get_service), user: User = Depends(get_current_user)
) -> list[dict]:
    chats = await service.chats(user.id)
    owners = await service.chat_harnesses(chats)
    return [show_chat(service, c) | {"harness_id": owners.get(c.id)} for c in chats]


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
        "version": 1,
        "base_version": None,
        "proposals": state.get("proposals", []),
        "added": None,
        "can_restore": state.get("phase") == "proposals" and has_before(chat.id),
        "harness": None,
        "tests": [],
        "blockers": [],
    }
    try:
        base = await service.base(chat)
        if base:
            view |= {"version": await service.draft_number(chat), "base_version": base[1]}
        harness = service.draft(chat)
    except HarnessError as exc:
        return view | {"phase": "broken", "blockers": [str(exc)]}
    if harness is None:
        return view
    results = state["results"]
    known = {t.id for t in base[0].tests} if base else set()
    if base:
        view["added"] = _added(base[0], harness)
    keys = ("status", "reason", "actual", "seconds", "calls")
    return view | {
        "harness": harness.model_dump(exclude={"tests", "assumptions"})
        | {"permissions": PERMISSIONS, "hooks": [_hook(h) for h in harness.hooks]},
        "tests": [
            exact(t.model_dump())
            | {k: exact(results[t.id][k]) for k in keys}
            | {"doubt": state.get("doubts", {}).get(t.id), "from_base": t.id in known}
            for t in harness.tests
        ],
        "blockers": blockers(state, harness),
    }


def _hook(hook: Hook) -> dict:
    return hook.model_dump(include={"id", "kind", "title", "request"}) | {"when": hook.when()}


def _added(base: Harness, new: Harness) -> dict:
    """What a new version adds, named one by one so that nothing grows unnoticed."""
    skills = {s.name: s for s in base.skills}
    hooks = {h.id: h for h in base.hooks}
    changed = [f"스킬 {s.name}" for s in new.skills if skills.get(s.name, s) != s]
    changed += [f"자동 실행 {h.title}" for h in new.hooks if hooks.get(h.id, h) != h]
    tools = {t.name for t in base.tools}
    answers = {t.id: t.expected for t in base.tests}
    kept = {t.id: t.expected for t in new.tests}
    return {
        "skills": [s.name for s in new.skills if s.name not in skills],
        "tools": [t.name for t in new.tools if t.name not in tools],
        "hooks": [h.id for h in new.hooks if h.id not in hooks],
        "changed": changed,
        "tests_removed": [t.name for t in base.tests if t.id not in kept],
        "tests_changed": [
            t.name for t in base.tests if t.id in kept and kept[t.id] != answers[t.id]
        ],
    }


@router.post("/harnesses/{harness_id}/improve", status_code=201)
async def improve_harness(
    harness_id: uuid.UUID,
    body: ImproveRequest,
    service: HarnessService = Depends(get_service),
    user: User = Depends(get_current_user),
) -> dict:
    """Open a chat that looks for repeated work in the history of this harness."""
    try:
        return show_chat(service, await service.improve(user.id, harness_id, body.text))
    except ServiceError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.post("/chats/{chat_id}/build/proposals", status_code=202)
async def choose_proposals(
    body: ProposalChoice,
    chat: HarnessChat = Depends(build_chat),
    service: HarnessService = Depends(get_service),
) -> dict:
    """Build a new version with only the proposals the user picked."""
    known = {p["id"] for p in chat.state.get("proposals", [])}
    if chat.state.get("phase") != "proposals" or not set(body.chosen) <= known:
        raise HTTPException(409, "고를 수 있는 제안이 없습니다.")
    return _build(service, chat, lambda builder: builder.add(body.chosen))


@router.post("/chats/{chat_id}/build/restore")
async def restore_draft(
    chat: HarnessChat = Depends(build_chat),
    service: HarnessService = Depends(get_service),
) -> dict:
    """Leave the proposals and go back to the draft that was already tested."""
    try:
        await service.restore(chat)
    except ServiceError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    return {"restored": True}


@router.get("/hooks")
async def list_hooks(
    harness_id: uuid.UUID | None = None,
    service: HarnessService = Depends(get_service),
    user: User = Depends(get_current_user),
) -> list[dict]:
    return await service.hooks.show(user.id, harness_id)


@router.post("/hooks", status_code=201)
async def activate_hook(
    body: HookActivation,
    service: HarnessService = Depends(get_service),
    user: User = Depends(get_current_user),
) -> dict:
    """Turn a hook on, separately from approving its version, with the folder it may read."""
    try:
        await service.hooks.activate(user.id, body.version_id, body.key, body.folder)
    except ServiceError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    except HarnessError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"active": True}


@router.put("/hooks/{hook_id}")
async def change_hook(
    hook_id: uuid.UUID,
    body: HookChange,
    service: HarnessService = Depends(get_service),
    user: User = Depends(get_current_user),
) -> dict:
    try:
        await service.hooks.change(user.id, hook_id, body.action)
    except ServiceError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    except HarnessError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"changed": True}


@router.post("/hook-runs/{run_id}", status_code=202)
async def decide_hook_run(
    run_id: uuid.UUID,
    body: HookRunDecision,
    service: HarnessService = Depends(get_service),
    user: User = Depends(get_current_user),
) -> dict:
    """The user decides whether a missed or failed run happens after all."""
    try:
        await service.hooks.decide(user.id, run_id, body.rerun)
    except ServiceError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    return {"accepted": True}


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
    tests = _draft(service, chat).tests
    found = [t for t in tests if t.id == test_id]
    try:
        base = await service.base(chat)
    except HarnessError as exc:
        raise HTTPException(409, str(exc)) from None
    from_base = base is not None and test_id in {t.id for t in base[0].tests}
    if not found or not (found[0].author == "user" or from_base):
        raise HTTPException(404, "직접 넣은 예시와 이전 버전의 테스트만 지울 수 있습니다.")
    covers = found[0].covers
    if covers and sum(t.covers == covers for t in tests) == 1:
        raise HTTPException(409, "이 업무를 확인하는 유일한 테스트라 뺄 수 없습니다.")
    if found[0].author == "model" and not enough_tests([t for t in tests if t.id != test_id]):
        raise HTTPException(
            409, f"결과를 확인하는 테스트는 {MIN_RESULT_TESTS}건 이상 있어야 해서 뺄 수 없습니다."
        )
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
    items = await service.harnesses(user.id)
    skills = await service.skills(items)
    return [
        item | {"skills": skills.get(item["id"], []) if item["current"] else []} for item in items
    ]


@router.post("/versions/{version_id}/use")
async def use_version(
    version_id: uuid.UUID,
    service: HarnessService = Depends(get_service),
    user: User = Depends(get_current_user),
) -> dict:
    """Choose the version for new work, for example to go back to an earlier one."""
    try:
        return await service.use_version(user.id, version_id)
    except HarnessError as exc:
        raise HTTPException(409, str(exc)) from None
    except ServiceError as exc:
        raise HTTPException(exc.status, str(exc)) from None


async def _export(version_id: uuid.UUID, service: HarnessService, user: User) -> Export:
    try:
        return await service.export_version(user.id, version_id)
    except HarnessError as exc:
        raise HTTPException(409, str(exc)) from None
    except ServiceError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.get("/versions/{version_id}/export/check")
async def check_export(
    version_id: uuid.UUID,
    service: HarnessService = Depends(get_service),
    user: User = Depends(get_current_user),
) -> dict:
    """What would leave this Mac, and what looks private in it."""
    return (await _export(version_id, service, user)).view()


@router.get("/versions/{version_id}/export")
async def export_version(
    version_id: uuid.UUID,
    seen: str | None = None,
    service: HarnessService = Depends(get_service),
    user: User = Depends(get_current_user),
) -> Response:
    made = await _export(version_id, service, user)
    try:
        data = check(made, seen)
    except ServiceError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    head = {"Content-Disposition": f'attachment; filename="{made.name}.zip"'}
    return Response(data, media_type="application/zip", headers=head)


@router.get("/harnesses/{harness_id}/batches")
async def list_batches(
    harness_id: uuid.UUID,
    service: HarnessService = Depends(get_service),
    user: User = Depends(get_current_user),
) -> list[dict]:
    return exact(await service.batches.of_harness(user.id, harness_id))


@router.post("/batches", status_code=202)
async def start_batch(
    body: BatchStart,
    service: HarnessService = Depends(get_service),
    user: User = Depends(get_current_user),
) -> dict:
    """Start a load test, a live check or a comparison. Only one runs at a time."""
    try:
        made = await service.batches.start(
            user.id,
            body.kind,
            body.version_id,
            body.other_version_id,
            body.count,
            body.concurrency,
        )
    except HarnessError as exc:
        raise HTTPException(409, str(exc)) from None
    except ServiceError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    return exact(made)


@router.post("/batches/{batch_id}/cancel")
async def cancel_batch(
    batch_id: uuid.UUID,
    service: HarnessService = Depends(get_service),
    user: User = Depends(get_current_user),
) -> dict:
    try:
        return {"cancelled": await service.batches.cancel(user.id, batch_id)}
    except ServiceError as exc:
        raise HTTPException(exc.status, str(exc)) from None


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
        harness_id = await service.harness_id(chat)
    except HarnessError as exc:
        raise HTTPException(409, str(exc)) from None
    except ServiceError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    keys = {"title", "summary", "inputs", "rules", "assumptions", "outputs", "model"}
    skills = [s.model_dump(include={"name", "description"}) for s in harness.skills]
    return harness.model_dump(include=keys) | {"skills": skills, "harness_id": harness_id}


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
