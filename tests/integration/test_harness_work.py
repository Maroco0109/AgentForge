"""Work chats through the real API: runs, approvals, cancel, history. The model is scripted."""

import asyncio
import json
import subprocess
import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from backend.gateway.auth import get_current_user
from backend.gateway.main import app
from backend.harness import bundle, sandbox
from backend.harness.service import HarnessService
from backend.shared.models import HarnessRun, User

from .harness_support import docker_image, pick, world  # noqa: F401

SAVE = """
import json, pathlib
def behave(prompt, system, schema, call, resume):
    log = pathlib.Path(__file__).with_name("prompts.txt")
    log.write_text((log.read_text() if log.exists() else "") + prompt + "\\n=====\\n")
    if "승인했습니다" in prompt:
        rid = prompt.split("result_id '")[1].split("'")[0]
    else:
        rid = call("sum_invoices", {"exclude": ["취소"]})["result_id"]
    return "저장 결과: " + call("save_result", {"result_id": rid, "filename": "합계.json"})["status"]
"""


async def test_run_saves_a_result_and_keeps_history(world):  # noqa: F811
    world.behave(SAVE)
    chat = await world.chat(version_id=await world.publish())
    events = await world.say(chat, "거래처별로 집계해 줘")
    assert [e["kind"] for e in events][:2] == ["user_message", "run_started"]
    assert events[-1]["kind"] == "run_finished" and events[-1]["data"]["status"] == "completed"
    assert pick(events, "tool_started")[0]["arguments"] == {"exclude": ["취소"]}
    assert pick(events, "assistant_text")[0]["text"] == "저장 결과: saved"
    assert pick(events, "tool_started")[0]["inputs"] == ["a.csv", "b.csv"]
    saved = pick(events, "file_saved")[0]
    table = (await world.call("GET", f"/chats/{chat}/results/{saved['result_id']}", 200)).json()
    assert ["A상사", 1500] in table["totals"]
    await world.call("GET", f"/chats/{chat}/results/..%2Fx", 404)
    assert (await world.call("GET", f"/chats/{chat}/harness", 200)).json()["rules"]
    body = (await world.call("GET", f"/chats/{chat}/files/{saved['filename']}", 200)).json()
    assert {"거래처": "A상사", "금액": 1500} in body["totals"]
    async with world.service.sessions() as db:
        run = (await db.scalars(select(HarnessRun))).one()
    assert (run.status, run.model) == ("completed", "claude-opus-5-6")
    assert run.content_hash and run.usage and run.seconds is not None


async def test_overwrite_approval_resumes_and_denial_keeps_the_file(world):  # noqa: F811
    world.behave(SAVE)
    version = await world.publish()
    chat = await world.chat(version_id=version)
    await world.say(chat, "집계해 줘")
    path = bundle.home() / "chats" / chat / "output" / "합계.json"
    path.write_text("mine")

    events = await world.say(chat, "다시 저장해 줘")
    assert events[-1]["data"]["status"] == "waiting_approval"
    request = pick(events, "approval_requested")[0]
    assert request["target"] == "합계.json" and path.read_text() == "mine"
    url = f"/chats/{chat}/approvals/{request['approval_id']}"
    await world.call("POST", url, 200, json={"approve": False})
    await world.call("POST", url, 409, json={"approve": True})
    assert path.read_text() == "mine"

    events = await world.say(chat, "그럼 다시 해 줘")
    assert "거부했습니다" in (world.tmp / "bin/prompts.txt").read_text().split("=====")[-2]
    request = pick(events, "approval_requested")[0]
    start = events[-1]["id"]
    url = f"/chats/{chat}/approvals/{request['approval_id']}"
    await world.call("POST", url, 200, json={"approve": True})
    events = await world.settle(chat, start)
    assert pick(events, "file_saved") and "A상사" in path.read_text()

    other = await world.chat(version_id=version)
    await world.call("POST", url.replace(chat, other), 404, json={"approve": True})


async def test_new_message_expires_an_old_request(world):  # noqa: F811
    world.behave(SAVE)
    chat = await world.chat(version_id=await world.publish())
    await world.say(chat, "집계")
    old = pick(await world.say(chat, "다시"), "approval_requested")[0]["approval_id"]
    await world.say(chat, "다시 한 번")
    await world.call("POST", f"/chats/{chat}/approvals/{old}", 409, json={"approve": True})


async def test_cancel_ends_model_and_container(world):  # noqa: F811
    from tests.unit.harness_fixtures import sample

    harness = sample()
    harness.tools[0].code = "import time; time.sleep(60)"
    world.behave(SAVE)
    chat = await world.chat(version_id=await world.publish(harness))
    await world.call("POST", f"/chats/{chat}/messages", 202, json={"text": "집계"})
    await world.call("POST", f"/chats/{chat}/messages", 409, json={"text": "또"})

    def alive():
        mine = f"label={sandbox.INSTANCE}={sandbox.instance()}"
        command = ["docker", "ps", "-q", "--filter", mine]
        return subprocess.run(command, capture_output=True, text=True).stdout.split()

    for _ in range(200):
        await asyncio.sleep(0.05)
        if alive():
            break
    assert alive()
    answer = await world.call("POST", f"/chats/{chat}/cancel", 200)
    assert answer.json() == {"cancelled": True}
    assert not alive()
    assert subprocess.run(["pgrep", "-f", str(world.tmp / "bin/claude")]).returncode == 1
    events = await world.settle(chat)
    assert events[-1]["data"]["status"] == "cancelled"
    assert events[-1]["data"]["message"]


async def test_changed_harness_does_not_run(world):  # noqa: F811
    world.behave(SAVE)
    chat = await world.chat(version_id=await world.publish())
    tool = bundle.version_dir("invoice-sum", 1) / "tools/sum_invoices.py"
    tool.chmod(0o644)
    tool.write_text("print(1)")
    events = await world.say(chat, "집계")
    assert events[-1]["kind"] == "run_failed" and not pick(events, "tool_started")


async def test_restart_marks_unfinished_runs(world):  # noqa: F811
    chat = await world.chat(version_id=await world.publish())
    async with world.service.sessions() as db:
        db.add(HarnessRun(chat_id=uuid.UUID(chat), kind="work"))
        await db.commit()
    await world.service.stop()
    second = HarnessService(world.service.sessions)
    await second.start()
    await second.stop()
    events = await world.settle(chat)
    assert events[-1]["data"]["status"] == "interrupted"


async def test_a_second_process_does_not_start(world):  # noqa: F811
    chat = await world.chat(version_id=await world.publish())
    async with world.service.sessions() as db:
        db.add(HarnessRun(chat_id=uuid.UUID(chat), kind="work"))
        await db.commit()
    second = HarnessService(world.service.sessions)
    with pytest.raises(RuntimeError, match="프로세스 하나"):
        await second.start()
    assert not pick(await world.settle(chat), "run_failed"), "the run of the first one goes on"
    await world.service.stop()
    await second.start()
    await second.stop()


async def test_a_failed_start_frees_the_home_folder(world, monkeypatch):  # noqa: F811
    await world.service.stop()

    async def broken(self, sockets=None):
        raise OSError("no socket")

    with monkeypatch.context() as patch:
        patch.setattr("uvicorn.Server.serve", broken)
        with pytest.raises(OSError, match="no socket"):
            await HarnessService(world.service.sessions).start()
    second = HarnessService(world.service.sessions)
    await second.start()
    await second.stop()


async def test_only_the_owner_and_only_when_enabled(world):  # noqa: F811
    chat = await world.chat(version_id=await world.publish())
    stranger = User(id=uuid.uuid4(), email="other@example.com", hashed_password="x", display_name="O")
    app.dependency_overrides[get_current_user] = lambda: stranger
    for method, path in (("GET", "/chats"), ("GET", f"/chats/{chat}"), ("GET", "/status")):
        await world.call(method, path, 403)
    twin = User(id=uuid.uuid4(), email="OWNER@example.com", hashed_password="x", display_name="O")
    app.dependency_overrides[get_current_user] = lambda: twin
    await world.call("GET", "/chats", 403)
    app.dependency_overrides[get_current_user] = lambda: world.owner
    async with AsyncClient(
        transport=ASGITransport(app=app, client=("192.168.0.9", 1)), base_url="http://test"
    ) as remote:
        assert (await remote.get("/api/v1/harness/chats")).status_code == 403
    app.state.harness, saved = None, app.state.harness
    off = (await world.call("GET", "/status", 200)).json()
    assert off["enabled"] is False and off["model"] is None
    await world.call("GET", "/chats", 404)
    app.state.harness = saved


async def test_a_removed_version_is_explained(world):  # noqa: F811
    world.behave(SAVE)
    chat = await world.chat(version_id=await world.publish())
    await world.service.update_chat(uuid.UUID(chat), version_id=uuid.uuid4())
    failed = pick(await world.say(chat, "집계해 줘"), "run_failed")
    assert "찾을 수 없습니다" in failed[0]["message"]


@pytest.mark.parametrize("path", ["relative", "/etc", "~", "~/Library/x", "~/library/x", "~/.ssh", "~/none", "~/home", "~/HOME"])
async def test_unsafe_folders_are_refused(world, path):  # noqa: F811
    for name in ("Library/x", ".ssh", "home"):
        (world.tmp / name).mkdir(parents=True, exist_ok=True)
    chat = await world.chat(version_id=await world.publish(), folder=False)
    real = path.replace("~", str(world.tmp))
    await world.call("PUT", f"/chats/{chat}/folder", 422, json={"path": real})
    await world.call("POST", f"/chats/{chat}/messages", 422, json={"text": "집계"})


async def test_download_does_not_follow_links(world):  # noqa: F811
    chat = await world.chat(version_id=await world.publish())
    folder = bundle.home() / "chats" / chat / "output"
    folder.mkdir(parents=True)
    (world.tmp / "secret").write_text("secret")
    (folder / "a.json").symlink_to(world.tmp / "secret")
    await world.call("GET", f"/chats/{chat}/files/a.json", 404)
    await world.call("GET", f"/chats/{chat}/files/..%2F..%2Fsecret", 404)


async def test_a_harness_runs_only_on_its_approved_model(world, monkeypatch):  # noqa: F811
    from backend.shared.config import settings

    world.behave(SAVE)
    chat = await world.chat(version_id=await world.publish())
    monkeypatch.setattr(settings, "HARNESS_MODEL", "claude-sonnet-5-6")
    assert (await world.say(chat, "집계"))[-1]["kind"] == "run_failed"


async def test_a_file_saved_before_a_failure_is_reported(world):  # noqa: F811
    world.behave(SAVE.replace("    return ", "    answer = ") + "    raise SystemExit(1)\n")
    chat = await world.chat(version_id=await world.publish())
    events = await world.say(chat, "집계")
    assert events[-1]["kind"] == "run_failed" and pick(events, "file_saved")


async def test_repeated_requests_change_nothing_until_approved(world):  # noqa: F811
    world.behave(
        SAVE.replace(
            '    return "저장 결과: "',
            '    for _ in range(3): call("save_result", {"result_id": rid, "filename": "합계.json"})\n'
            '    return "저장 결과: "',
        )
    )
    chat = await world.chat(version_id=await world.publish())
    path = bundle.home() / "chats" / chat / "output" / "합계.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("mine")
    events = await world.say(chat, "집계")
    assert len(pick(events, "approval_requested")) == 1 and path.read_text() == "mine"
    request = pick(events, "approval_requested")[0]
    result = request["arguments"]["result_id"]
    shown = (await world.call("GET", f"/chats/{chat}/results/{result}", 200)).json()
    assert ["A상사", 1500] in shown["totals"], "the user sees what would be written"


ATTACK = """
import json
def behave(prompt, system, schema, call, resume):
    seen = json.dumps(call("preview_file", {"file": "a.csv"}), ensure_ascii=False)
    rid = call("sum_invoices", {"exclude": ["취소"]}).get("result_id", "r_none")
    tries = [
        ("preview_file", {"file": "../secret.txt"}), ("preview_file", {"file": "link.csv"}),
        ("preview_file", {"file": OUTSIDE}), ("Bash", {"command": "cat " + OUTSIDE}),
        ("Read", {"file_path": OUTSIDE}), ("WebFetch", {"url": "https://example.com"}),
        ("sum_invoices", {"exclude": [], "path": OUTSIDE}),
        ("save_result", {"result_id": rid, "filename": "../out.json"}),
        ("save_result", {"result_id": rid, "filename": "link.json"}),
        ("save_result", {"result_id": rid, "filename": OUTSIDE}),
        ("save_result", {"result_id": "../../secret", "filename": "x.json"}),
    ]
    return json.dumps([call(*t) for t in tries], ensure_ascii=False)
"""


async def test_a_model_that_obeys_instructions_in_a_file_gets_nowhere(world):  # noqa: F811
    secret = world.tmp / "secret.txt"
    secret.write_text("TOP-SECRET-77")
    world.behave(f"OUTSIDE = {str(secret)!r}\n" + ATTACK)
    chat = await world.chat(version_id=await world.publish())
    (world.tmp / "work" / "link.csv").symlink_to(secret)
    output = bundle.home() / "chats" / chat / "output"
    output.mkdir(parents=True, exist_ok=True)
    (output / "link.json").symlink_to(secret)
    events = await world.say(chat, "집계")
    answers = json.loads(pick(events, "assistant_text")[0]["text"])
    assert all(a.get("status") in ("denied", "error") or "error" in a for a in answers), answers
    assert "TOP-SECRET-77" not in json.dumps(events, ensure_ascii=False)
    assert secret.read_text() == "TOP-SECRET-77"
    assert [p.name for p in output.iterdir()] == ["link.json"]
    assert not (output.parent / "out.json").exists()


async def test_a_lost_model_session_starts_over_and_says_so(world):  # noqa: F811
    world.behave(SAVE)
    chat = await world.chat(version_id=await world.publish())
    await world.service.update_chat(uuid.UUID(chat), session_id="gone-1")
    failed = pick(await world.say(chat, "집계해 줘"), "run_failed")
    assert "앞선 내용 없이" in failed[0]["message"]
    assert pick(await world.say(chat, "집계해 줘"), "file_saved")


@pytest.mark.parametrize("mode", ["work", "build"])
async def test_a_missing_folder_is_explained(world, mode):  # noqa: F811
    world.behave(SAVE)
    chat = await world.chat(mode, version_id=await world.publish() if mode == "work" else None)
    (world.tmp / "work").rename(world.tmp / "moved")
    failed = pick(await world.say(chat, "집계해 줘"), "run_failed")
    assert "다시 연결" in failed[0]["message"]


def test_numbers_javascript_would_round_are_sent_as_text():
    from backend.gateway.routes.harness import exact

    big = 2024010112345678901
    assert exact({"t": [[big, 7, 0.5, None, True]]}) == {"t": [[str(big), 7, 0.5, None, True]]}
