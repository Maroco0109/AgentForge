"""Review and approval of a draft through the real API with a scripted model."""

import asyncio
import base64
import uuid

import pytest

from backend.harness import bundle

from .harness_support import docker_image, pick, world  # noqa: F401
from .test_harness_build import case, script, state

GOOD_ANSWER = {"totals": [["A상사", 1500], ["B물산", 700]], "missing": [["B물산", "a.csv"]]}


async def built(world, extra=""):  # noqa: F811
    for log in (world.tmp / "bin").glob("*.log"):
        log.unlink()
    world.behave(script(extra))
    chat = await world.chat("build")
    assert pick(await world.say(chat, "집계 에이전트를 만들어 줘"), "build_ready")[0]["ready"]
    return chat


async def view(world, chat):  # noqa: F811
    return (await world.call("GET", f"/chats/{chat}/build", 200)).json()


async def act(world, chat, method, path, body=None):  # noqa: F811
    start = await world.last_id(chat)
    await world.call(method, f"/chats/{chat}/build/{path}", 202, json=body)
    return await world.settle(chat, start)


async def example(world, chat, expected, **extra):  # noqa: F811
    body = {"request": "집계해 줘", "expected": expected} | extra
    return await act(world, chat, "POST", "examples", body)


async def test_approval_needs_assumptions_and_a_user_example(world):  # noqa: F811
    chat = await built(world)
    seen = await view(world, chat)
    assert seen["harness"]["tools"][0]["code"] and seen["harness"]["permissions"]["deny"]
    assert len(seen["blockers"]) == 2
    await world.call("POST", f"/chats/{chat}/build/approve", 409)

    body = {"text": "금액은 원 단위다.", "confirmed": True}
    await world.call("PUT", f"/chats/{chat}/build/assumptions", 200, json=body)
    await world.call("POST", f"/chats/{chat}/build/approve", 409)
    assert not (bundle.home() / "harnesses").exists()

    await example(world, chat, GOOD_ANSWER)
    seen = await view(world, chat)
    mine = [t for t in seen["tests"] if t["author"] == "user"]
    assert mine[0]["status"] == "passed" and mine[0]["files"][1]["encoding"] == "cp949"
    assert seen["blockers"] == []

    approved = (await world.call("POST", f"/chats/{chat}/build/approve", 200)).json()
    root = bundle.version_dir("invoice-sum", 1)
    assert bundle.content_hash(root) == (await state(world, chat))["tested_hash"]
    assert (root.parent / "v1.report.json").is_file()
    await world.call("POST", f"/chats/{chat}/build/approve", 409)
    await world.call("POST", f"/chats/{chat}/messages", 409, json={"text": "바꿔 줘"})

    listed = (await world.call("GET", "/harnesses", 200)).json()
    assert listed[0]["version_id"] == approved["version_id"] and listed[0]["tests"] == 4
    work = await world.chat(version_id=approved["version_id"])
    events = await world.say(work, "집계해 줘")
    assert pick(events, "file_saved")


async def test_wrong_example_blocks_until_the_user_acts(world):  # noqa: F811
    chat = await built(
        world,
        'HOOKS["repair"] = lambda n, p: {"current_result_is_right": True, "reason": "규칙대로"}\n',
    )
    wrong = GOOD_ANSWER | {"totals": [["A상사", 1700], ["B물산", 700]]}
    ready = pick(await example(world, chat, wrong), "build_ready")[0]
    assert not ready["ready"]
    assert any("통과하지 못한" in b for b in (await view(world, chat))["blockers"])
    await act(world, chat, "POST", "fix")
    assert "1700" not in (world.tmp / "bin/repair.log").read_text(), "the answer stays hidden"
    mine = [t for t in (await view(world, chat))["tests"] if t["author"] == "user"][0]
    assert mine["status"] == "failed" and mine["actual"]["totals"]
    await act(world, chat, "PUT", f"tests/{mine['id']}/answer", {"expected": GOOD_ANSWER})
    assert len((await view(world, chat))["blockers"]) == 1
    await act(world, chat, "DELETE", f"examples/{mine['id']}")
    assert len((await view(world, chat))["blockers"]) == 2
    model_test = (await view(world, chat))["tests"][0]["id"]
    await world.call("DELETE", f"/chats/{chat}/build/examples/{model_test}", 404)


async def test_example_files_can_be_uploaded(world):  # noqa: F811
    chat = await built(world)
    data = base64.b64encode("거래처,상태,금액\n가나,정상,5\n".encode("cp949")).decode()
    files = [{"name": "내 파일.csv", "data": data}]
    answer = {"totals": [["가나", 5]], "missing": []}
    assert pick(await example(world, chat, answer, files=files), "build_ready")[0]["ready"]
    for bad in (
        {"files": [{"name": "../x.csv", "data": data}]},
        {"files": [{"name": "x.csv", "data": "%%"}]},
        {"files": [*files, {"name": "내 파일.CSV", "data": data}]},
        {"expected": {"totals": [["가나"]], "missing": []}},
        {"expected": {"totals": [["가나", 5]]}},
        {"expected": {"totals": [], "missing": []}},
        {"expected": {}},
        {"expected": {"other": [[1]]}},
    ):
        body = {"request": "집계", "expected": answer, "files": files} | bad
        await world.call("POST", f"/chats/{chat}/build/examples", 422, json=body)


async def test_change_request_rebuilds_and_keeps_confirmed_examples(world):  # noqa: F811
    chat = await built(world)
    await example(world, chat, GOOD_ANSWER)
    body = {"text": "금액은 원 단위다.", "confirmed": True}
    await world.call("PUT", f"/chats/{chat}/build/assumptions", 200, json=body)
    # A reworded description keeps the example. The engineer must not learn its answer.
    world.behave(
        script('SPEC["outputs"][0]["description"] = "다르게 적은 설명"\n'
               'HOOKS["tests"] = lambda n, p: {"tests": CASES}\n', cases=[case(f"n{i}", i) for i in (4, 5, 6)])
    )
    await world.say(chat, "이름을 바꿔 줘")
    seen = await view(world, chat)
    assert sum(t["author"] == "user" for t in seen["tests"]) == 1 and len(seen["tests"]) == 4
    assert seen["blockers"] == []
    asked = world.log("draft") + world.log("analysis")
    assert "현재 하네스" in asked and "1500" not in asked and "B물산" not in asked


async def test_examples_go_when_the_result_tables_change(world):  # noqa: F811
    chat = await built(world)
    await example(world, chat, GOOD_ANSWER)
    body = {"text": "금액은 원 단위다.", "confirmed": True}
    await world.call("PUT", f"/chats/{chat}/build/assumptions", 200, json=body)
    world.behave(script('SPEC["outputs"][0]["columns"][1]["name"] = "합계_원"\nSPEC["assumptions"] = ["새 가정"]\n'
               'HOOKS["tests"] = lambda n, p: {"tests": CASES}\n'))
    events = await world.say(chat, "열 이름을 바꿔 줘")
    assert any("예시를 다시 넣어" in e["text"] for e in pick(events, "build_step"))
    seen = await view(world, chat)
    assert {t["author"] for t in seen["tests"]} == {"model"}
    assert seen["assumptions"] == [{"text": "새 가정", "confirmed": False}]
    assert "합계_원" in seen["changes"]


async def test_failed_change_keeps_the_tested_draft(world):  # noqa: F811
    chat = await built(world)
    before = await state(world, chat)
    world.behave(script('HOOKS["draft"] = lambda n, p: {"instructions": "x", "tools": [TOOL | {"code": "import pandas"}]}\n'))
    events = await world.say(chat, "바꿔 줘")
    assert pick(events, "run_failed")
    assert await state(world, chat) == before and len((await view(world, chat))["blockers"]) == 2
    await example(world, chat, GOOD_ANSWER)


async def test_restart_in_the_middle_of_a_change_goes_back(world):  # noqa: F811
    chat = await built(world)
    before = await state(world, chat)
    world.behave(script('import time\nHOOKS["draft"] = lambda n, p: time.sleep(60)\n'))
    await world.call("POST", f"/chats/{chat}/messages", 202, json={"text": "바꿔 줘"})
    while (await state(world, chat))["phase"] != "building":
        await asyncio.sleep(0.05)
    crashed, backup = await state(world, chat), bundle.home() / "chats" / chat / "before.json"
    kept = backup.read_text()
    await world.call("POST", f"/chats/{chat}/cancel", 200)
    # What a crash leaves behind: the phase, and the draft saved before the change.
    await world.service.update_chat(uuid.UUID(chat), state=crashed)
    backup.write_text(kept)
    await world.service.stop()
    await world.service.start()
    assert await state(world, chat) == before


async def test_approving_and_changing_at_the_same_time(world):  # noqa: F811
    chat = await built(world)
    await example(world, chat, GOOD_ANSWER)
    body = {"text": "금액은 원 단위다.", "confirmed": True}
    await world.call("PUT", f"/chats/{chat}/build/assumptions", 200, json=body)
    row = await world.service.chat(uuid.UUID(chat), world.owner.id)
    approving = asyncio.create_task(world.service.approve(row.id, world.owner.id))
    await asyncio.sleep(0)
    await world.service.send(row, "바꿔 줘")
    done = (await asyncio.gather(approving, return_exceptions=True))[0]
    await world.settle(chat)
    approved = (await state(world, chat))["phase"] == "approved"
    assert approved == isinstance(done, dict)
    assert len((await world.call("GET", "/harnesses", 200)).json()) == int(approved)


async def test_draft_changed_on_disk_cannot_be_approved(world):  # noqa: F811
    chat = await built(world)
    (bundle.home() / "drafts" / chat / "tools/sum_invoices.py").write_text("print(1)")
    assert (await view(world, chat))["phase"] == "broken"
    await world.call("POST", f"/chats/{chat}/build/approve", 409)


async def test_same_name_gets_its_own_folder(world):  # noqa: F811
    for _ in range(2):
        chat = await built(world)
        await example(world, chat, GOOD_ANSWER)
        body = {"text": "금액은 원 단위다.", "confirmed": True}
        await world.call("PUT", f"/chats/{chat}/build/assumptions", 200, json=body)
        await world.call("POST", f"/chats/{chat}/build/approve", 200)
    assert bundle.version_dir("invoice-sum-2", 1).is_dir()


async def test_assumptions_confirmed_at_the_same_time_are_all_kept(world):  # noqa: F811
    chat = await built(world)
    row = await world.service.chat(uuid.UUID(chat), world.owner.id)
    items = [{"text": f"가정 {i}", "confirmed": False} for i in range(6)]
    await world.service.update_chat(row.id, state={**row.state, "assumptions": items})
    # Every request loaded the chat before any of them wrote it.
    row = await world.service.chat(row.id, world.owner.id)
    await asyncio.gather(*(world.service.confirm(row, a["text"], True) for a in items))
    assert all(a["confirmed"] for a in (await view(world, chat))["assumptions"])


ASKS = '''
HOOKS["analysis"] = lambda n, p: (
    {"decision": "ask", "questions": ["단위는?"], "spec": None} if n == 0 else
    {"decision": "build", "questions": [], "spec": SPEC | {"rules": ["취소 건은 뺀다.", "새 규칙"]}})
'''


@pytest.mark.parametrize("fails", ["answer", "build", ""])
async def test_a_question_does_not_lose_the_draft_before_the_change(world, fails):  # noqa: F811
    chat = await built(world)
    before = await state(world, chat)
    for log in (world.tmp / "bin").glob("*.log"):
        log.unlink()
    world.behave(script(ASKS + ('HOOKS["draft"] = lambda n, p: 1 / 0\n' if fails else "")))
    assert pick(await world.say(chat, "규칙을 하나 더해 줘"), "build_questions")
    if fails == "answer":
        world.behave(script('HOOKS["analysis"] = lambda n, p: 1 / 0\n'))
    await world.say(chat, "원입니다")
    after = await state(world, chat)
    if fails:
        assert after == before
    else:
        assert after["phase"] == "review" and "새 규칙" in after["changes"]
