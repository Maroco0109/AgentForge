"""New versions: proposals from the history, added skills, tests carried over, approval."""

import base64
import uuid

import pytest

from backend.harness import bundle

from .harness_improve_support import (
    MONDAYS,
    SCHEDULE,
    approve,
    approved_sample,
    build_view,
    choose,
    improve,
    past,
    proposal,
    script,
)
from .harness_support import docker_image, pick, world  # noqa: F401

HISTORY = [(d, "거래처별로 합산해 줘") for d in MONDAYS] + [("2026-12-16", "ONE-TIME 업무")]


async def ready(world, extra="", proposals=None):  # noqa: F811
    world.behave(script(extra, proposals))
    version = await world.publish(approved_sample())
    await past(world, version, HISTORY)
    return version


async def test_repeated_work_becomes_version_two(world):  # noqa: F811
    version = await ready(world)
    chat, events = await improve(world, version)
    assert pick(events, "proposals_ready")[0]["titles"] == ["주간 집계", "월요일 집계"]
    prompt = world.log("proposals")
    assert "2026-12-07 (월) 09:05" in prompt and "ONE-TIME" in prompt
    seen = await build_view(world, chat)
    assert seen["phase"] == "proposals" and seen["harness"] is None
    dates = [e["date"] for e in seen["proposals"][0]["evidence"]]
    assert dates == [f"{d} (월)" for d in MONDAYS]

    built = pick(await choose(world, chat), "build_ready")[0]
    assert (built["passed"], built["total"]) == (7, 7), "4 old tests, 2 for the skill, 1 for the hook"
    seen = await build_view(world, chat)
    assert (seen["base_version"], seen["version"]) == (1, 2)
    assert seen["added"] == {
        "skills": ["weekly_sum"], "tools": [], "hooks": ["monday"], "changed": [], "tests_removed": [], "tests_changed": [],
    }
    assert sum(t["from_base"] for t in seen["tests"]) == 4
    assert "+[스킬 weekly_sum]" in seen["changes"] and "[도구" not in seen["changes"].replace(" [도구", "")
    assert seen["blockers"] == ["확인하지 않은 가정이 1건 있습니다."], "old assumptions stay confirmed"
    assert "SECRET" not in world.log("addition") and "보류도 뺀다" not in world.log("tests")

    old = bundle.version_dir("invoice-sum", 1)
    before = bundle.content_hash(old)
    done = await approve(world, chat)
    assert done["version"] == 2 and bundle.content_hash(old) == before
    new = bundle.load(bundle.version_dir("invoice-sum", 2))
    assert new.tools == approved_sample().tools and new.instructions == approved_sample().instructions
    listed = (await world.call("GET", "/harnesses", 200)).json()
    assert [(h["version"], h["tests"]) for h in listed] == [(2, 7), (1, 0)]

    work = await world.chat(version_id=done["version_id"])
    used = [e["tool"] for e in pick(await world.say(work, "주간 집계 부탁해"), "tool_started")]
    assert used == ["read_skill", "sum_invoices", "save_result"], "the skill works in a new chat"
    hooks = (await world.call("GET", "/hooks", 200)).json()
    assert [(h["key"], h["state"], h["version"]) for h in hooks] == [("monday", "off", 2)]


async def test_the_files_of_the_user_are_no_example_for_new_tests(world):  # noqa: F811
    world.behave(script())
    tests = approved_sample().tests
    version = await world.publish(approved_sample().model_copy(update={"tests": tests[::-1]}))
    await past(world, version, HISTORY)
    chat, _ = await improve(world, version)
    assert pick(await choose(world, chat), "build_ready")
    asked = world.log("tests")
    assert "가나,정상,300" in asked and "가나,정상,440" not in asked


async def test_one_time_work_is_never_proposed(world):  # noqa: F811
    single = proposal(name="once", evidence=[3])
    claims = proposal(name="claimed", evidence=[3], user_words="월말 정산을 스킬로")
    version = await ready(world, proposals=[single, claims])
    chat, events = await improve(world, version)
    found = pick(events, "proposals_ready")[0]
    assert found["titles"] == [] and "찾지 못했습니다" in found["message"]
    await world.call("POST", f"/chats/{chat}/build/proposals", 409, json={"chosen": ["p1"]})
    # The user names the work in the chat, so it no longer needs a history.
    events = await world.say(chat, "월말 정산을 스킬로 추가해 줘")
    assert len(pick(events, "proposals_ready")[0]["titles"]) == 1
    assert (await build_view(world, chat))["proposals"][0]["asked"] == "월말 정산을 스킬로"


async def test_only_the_chosen_part_is_added(world):  # noqa: F811
    version = await ready(world)
    chat, _ = await improve(world, version)
    await choose(world, chat, "schedule")
    seen = await build_view(world, chat)
    assert seen["added"]["skills"] == [] and seen["added"]["hooks"] == ["monday"]
    assert world.log("addition") == "", "a schedule alone needs no generated content"
    mine = [t for t in seen["tests"] if not t["from_base"]]
    assert [t["request"] for t in mine] == [SCHEDULE["request"]], "tested with the exact request"


async def test_a_skill_that_is_not_read_fails_and_is_repaired_without_answers(world):  # noqa: F811
    version = await ready(
        world,
        'HOOKS["addition"] = lambda n, p, s: {"skills": [SKILL], "tools": [], "assumptions": []}\n'
        "real = work\n"
        "def work(prompt, system, call):\n"
        '    return real(prompt, system if "고친 스킬" in system else "", call)\n'
        'HOOKS["repair"] = lambda n, p, s: {"current_result_is_right": False, "reason": "",\n'
        '    "skills": [SKILL | {"description": "고친 스킬"}], "tools": []}\n',
        proposals=[proposal()],
    )
    chat, _ = await improve(world, version)
    events = await choose(world, chat)
    first = [t for t in pick(events, "build_test") if "스킬" in t["reason"]]
    assert first and "읽지 않고" in first[0]["reason"]
    prompt = world.log("repair")
    assert "읽지 않고" in prompt and "SECRET" not in prompt and '"expected"' not in prompt
    done = pick(events, "build_ready")[0]
    assert done["ready"] and done["repairs"] == 1 and done["total"] == 8, "2 fresh tests after the repair"


async def test_existing_tools_cannot_be_rewritten_but_new_ones_are_named(world):  # noqa: F811
    version = await ready(
        world,
        'NEW = {"name": "sum_invoices", "description": "d", "code": CODE, "parameters": {"type": "object"}}\n'
        'HOOKS["addition"] = lambda n, p, s: {"skills": [SKILL], "assumptions": [],\n'
        '    "tools": [NEW if n == 0 else NEW | {"name": "sum_weekly"}]}\n',
        proposals=[proposal()],
    )
    chat, _ = await improve(world, version)
    await choose(world, chat)
    assert "기존 도구는 바꿀 수 없다" in world.log("addition")
    seen = await build_view(world, chat)
    assert seen["added"]["tools"] == ["sum_weekly"]
    assert [t["name"] for t in seen["harness"]["tools"]] == ["sum_invoices", "sum_weekly"]


async def test_a_broken_old_test_blocks_until_the_user_decides(world):  # noqa: F811
    version = await ready(
        world,
        "real = work\n"
        "def work(prompt, system, call):\n"
        '    return "안 함" if "weekly_sum:" in system and "모두" in prompt else real(prompt, system, call)\n'
        'HOOKS["repair"] = lambda n, p, s: {"current_result_is_right": True, "reason": "맞음"}\n',
        proposals=[proposal()],
    )
    chat, _ = await improve(world, version)
    assert not pick(await choose(world, chat), "build_ready")[0]["ready"]
    seen = await build_view(world, chat)
    assert "통과하지 못한 테스트가 4건 있습니다." in seen["blockers"]
    await world.call("POST", f"/chats/{chat}/build/approve", 409)
    new = next(t for t in seen["tests"] if not t["from_base"])
    await world.call("DELETE", f"/chats/{chat}/build/examples/{new['id']}", 404)
    start = await world.last_id(chat)
    await world.call("DELETE", f"/chats/{chat}/build/examples/m-1", 202)
    await world.settle(chat, start)
    assert (await build_view(world, chat))["added"]["tests_removed"] == ["기존 1"]


async def test_a_draft_on_an_outdated_version_is_not_approved(world):  # noqa: F811
    version = await ready(world, proposals=[proposal()])
    first, _ = await improve(world, version)
    second, _ = await improve(world, version)
    await choose(world, first)
    await choose(world, second)
    await approve(world, first)
    answer = await world.call("POST", f"/chats/{second}/build/approve", 409)
    assert "가정" in answer.json()["detail"] or "버전 2" in answer.json()["detail"]
    body = {"text": "보류도 뺀다.", "confirmed": True}
    await world.call("PUT", f"/chats/{second}/build/assumptions", 200, json=body)
    answer = await world.call("POST", f"/chats/{second}/build/approve", 409)
    assert "지금 쓰는 버전은 2입니다" in answer.json()["detail"]
    third, _ = await improve(world, version)
    assert (await build_view(world, third))["base_version"] == 2, "a new chat starts from the newest"


async def test_a_failed_build_keeps_the_proposals_and_a_failed_change_keeps_the_draft(world):  # noqa: F811
    version = await ready(
        world,
        'HOOKS["addition"] = lambda n, p, s: 1 / 0 if n in (0, 1) else addition(n, p, s)\n',
        proposals=[proposal()],
    )
    chat, _ = await improve(world, version)
    assert pick(await choose(world, chat), "run_failed")
    assert (await build_view(world, chat))["phase"] == "proposals"
    assert pick(await choose(world, chat), "build_ready")[0]["ready"]
    good = (await world.service.chat(uuid.UUID(chat), world.owner.id)).state["tested_hash"]

    world.behave(script(proposals=[proposal(title="바꾼 집계", user_words="집계를 조금 바꿔 줘")]))
    await world.say(chat, "집계를 조금 바꿔 줘")
    assert (await build_view(world, chat))["phase"] == "proposals"
    world.behave(script('HOOKS["addition"] = lambda n, p, s: 1 / 0\n', [proposal()]))
    assert pick(await choose(world, chat), "run_failed")
    seen = await build_view(world, chat)
    assert seen["phase"] == "review" and seen["harness"]["skills"][0]["name"] == "weekly_sum"
    assert (await world.service.chat(uuid.UUID(chat), world.owner.id)).state["tested_hash"] == good


async def reviewed(world, proposals=None):  # noqa: F811
    """A tested version two, ready to approve apart from its new assumption."""
    version = await ready(world, proposals=proposals)
    chat, _ = await improve(world, version)
    await choose(world, chat)
    return version, chat


async def test_a_message_without_a_change_keeps_the_draft(world):  # noqa: F811
    _, chat = await reviewed(world)
    before = (await world.service.chat(uuid.UUID(chat), world.owner.id)).state
    world.behave(script(proposals=[]))
    events = await world.say(chat, "고마워. 이대로 좋아")
    assert "그대로 두었습니다" in pick(events, "proposals_ready")[0]["message"]
    assert "주간 집계" in world.log("proposals"), "the model sees what the draft already adds"
    after = (await world.service.chat(uuid.UUID(chat), world.owner.id)).state
    assert after == before
    assert (await approve(world, chat))["version"] == 2


async def test_a_change_keeps_the_rest_of_the_draft(world):  # noqa: F811
    _, chat = await reviewed(world)
    table = {"totals": [["마바", 70]], "missing": []}
    text = base64.b64encode("거래처,상태,금액\n마바,정상,70\n".encode()).decode()
    example = {"request": "모두 집계", "expected": table, "files": [{"name": "a.csv", "data": text}]}
    for method, path, body in (
        ("POST", "examples", {"json": example}),
        ("DELETE", "examples/m-1", {}),
    ):
        start = await world.last_id(chat)
        await world.call(method, f"/chats/{chat}/build/{path}", 202, **body)
        await world.settle(chat, start)
    changed = proposal(title="반품도 제외", user_words="반품도 빼 줘", evidence=[])
    world.behave(script(proposals=[changed]))
    await world.say(chat, "주간 집계에서 반품도 빼 줘")
    seen = await build_view(world, chat)
    assert [(p["title"], p["in_draft"]) for p in seen["proposals"]] == [
        ("월요일 집계", True),
        ("반품도 제외", True),
    ]
    assert seen["can_restore"]
    stale = await world.call(
        "POST", f"/chats/{chat}/build/proposals", 409, json={"chosen": ["p1"]}
    )
    assert "제안" in stale.json()["detail"]
    await choose(world, chat)
    seen = await build_view(world, chat)
    state = (await world.service.chat(uuid.UUID(chat), world.owner.id)).state
    assert not any("changed" in i for i in state["chosen"]), "it is part of the draft now"
    assert seen["added"]["hooks"] == ["monday"] and seen["added"]["skills"] == ["weekly_sum"]
    assert seen["added"]["tests_removed"] == ["기존 1"], "a removal by the user is not undone"
    assert [t["expected"] for t in seen["tests"] if t["author"] == "user"][1:] == [table]


async def test_the_user_can_go_back_to_the_tested_draft(world):  # noqa: F811
    _, chat = await reviewed(world)
    before = (await world.service.chat(uuid.UUID(chat), world.owner.id)).state
    await world.call("POST", f"/chats/{chat}/build/restore", 409)
    world.behave(script(proposals=[proposal(title="다른 집계", user_words="집계를 다르게 해 볼까")]))
    await world.say(chat, "집계를 다르게 해 볼까")
    assert (await build_view(world, chat))["phase"] == "proposals"
    await world.call("POST", f"/chats/{chat}/build/restore", 200)
    assert (await world.service.chat(uuid.UUID(chat), world.owner.id)).state == before
    assert (await approve(world, chat))["version"] == 2


async def test_an_interrupted_approval_can_be_repeated(world, monkeypatch):  # noqa: F811
    _, chat = await reviewed(world)
    real = bundle.publish

    def cut(*args):
        real(*args)
        raise OSError("disk")

    monkeypatch.setattr(bundle, "publish", cut)
    with pytest.raises(OSError):
        await approve(world, chat)
    assert bundle.version_dir("invoice-sum", 2).exists()
    monkeypatch.setattr(bundle, "publish", real)
    assert (await approve(world, chat))["version"] == 2


async def test_an_existing_skill_changes_only_on_request(world):  # noqa: F811
    version, chat = await reviewed(world, [proposal()])
    await approve(world, chat)
    world.behave(script(proposals=[proposal(), SCHEDULE]))
    again, events = await improve(world, version)
    assert pick(events, "proposals_ready")[0]["titles"] == ["월요일 집계"], "the rest still counts"
    assert "이미 있는 이름" in world.log("proposals")
    world.behave(script(proposals=[proposal(user_words="반품도 빼 줘")]))
    await world.say(again, "주간 집계에서 반품도 빼 줘")
    kept, item = (await build_view(world, again))["proposals"]
    assert kept["name"] == "monday" and "replaces" not in kept
    assert item["replaces"] == ["skill:weekly_sum0", "skill:weekly_sum1"]
    added = (await named(world, again, "weekly_sum"))["added"]
    assert added["skills"] == [] and added["tests_removed"] == item["replaces"]


async def test_the_only_test_of_a_part_cannot_be_removed(world):  # noqa: F811
    version, chat = await reviewed(world, [SCHEDULE])
    await approve(world, chat)
    world.behave(script(proposals=[proposal()]))
    again, _ = await improve(world, version)
    await choose(world, again)
    seen = await build_view(world, again)
    hook = next(t for t in seen["tests"] if t["name"].startswith("hook:"))
    answer = await world.call("DELETE", f"/chats/{again}/build/examples/{hook['id']}", 409)
    assert "유일한" in answer.json()["detail"]


async def test_saving_twice_fails_the_test_because_a_hook_would_wait(world):  # noqa: F811
    version = await ready(
        world,
        "real = work\n"
        "def work(prompt, system, call):\n"
        '    real(prompt, system, call)\n'
        '    rid = call("sum_invoices", {"exclude": ["취소"]})\n'
        '    call("save_result", {"result_id": rid["result_id"], "filename": "r.json"})\n'
        '    return ""\n',
        proposals=[SCHEDULE],
    )
    chat, _ = await improve(world, version)
    results = pick(await choose(world, chat), "build_test")
    assert {r["status"] for r in results} == {"failed"}
    assert "덮어쓰기 승인" in results[0]["reason"]


async def named(world, chat, *names):  # noqa: F811
    """Pick proposals by name and return the tested draft."""
    listed = (await build_view(world, chat))["proposals"]
    chosen = [p["id"] for p in listed if p["name"] in names]
    start = await world.last_id(chat)
    await world.call("POST", f"/chats/{chat}/build/proposals", 202, json={"chosen": chosen})
    await world.settle(chat, start)
    return await build_view(world, chat)


EXTRA = proposal(kind="after_run", name="again", title="이어서 집계", rules=[], user_words="이어서 집계도")


async def test_giving_up_a_change_brings_back_the_old_tests(world):  # noqa: F811
    version, chat = await reviewed(world, [proposal()])
    await approve(world, chat)
    changed = proposal(title="반품 제외", user_words="반품도 빼 줘")
    world.behave(script(proposals=[changed]))
    again, _ = await improve(world, version, "주간 집계에서 반품도 빼 줘")
    await choose(world, again)
    assert len((await build_view(world, again))["added"]["tests_removed"]) == 2
    world.behave(script(proposals=[EXTRA]))
    await world.say(again, "그건 됐고 이어서 집계도 해 줘")
    seen = await named(world, again, "again")
    assert seen["added"]["tests_removed"] == [] and seen["added"]["hooks"] == ["again"]
    assert not [b for b in seen["blockers"] if "테스트" in b], seen["blockers"]


async def test_a_draft_item_never_changes_unasked(world):  # noqa: F811
    _, chat = await reviewed(world)
    invented = proposal(title="지어낸 집계", rules=["반품은 두 배로 센다"])
    world.behave(script(proposals=[invented, EXTRA]))
    await world.say(chat, "이어서 집계도 해 줘")
    seen = (await build_view(world, chat))["proposals"]
    assert [(p["title"], p["in_draft"]) for p in seen] == [
        ("주간 집계", True), ("월요일 집계", True), ("이어서 집계", False),
    ]
    assert "마지막 메시지에서" in world.log("proposals"), "the model gets a chance to explain"
    # Words of an earlier message do not count as a request to change it now.
    world.behave(script(proposals=[invented | {"user_words": "이어서 집계도"}]))
    await world.say(chat, "고마워")
    assert (await build_view(world, chat))["proposals"] == seen


async def test_changing_one_proposal_keeps_the_others(world):  # noqa: F811
    version = await ready(world)
    chat, _ = await improve(world, version)
    later = SCHEDULE | {"schedule": SCHEDULE["schedule"] | {"time": "10:00"}, "user_words": "10시로 바꿔 줘"}
    world.behave(script(proposals=[later]))
    await world.say(chat, "월요일 집계는 10시로 바꿔 줘")
    seen = (await build_view(world, chat))["proposals"]
    assert [(p["name"], p["in_draft"], p.get("changed", False)) for p in seen] == [
        ("weekly_sum", False, False), ("monday", False, False),
    ]
    assert "10:00" in seen[1]["when"]


async def test_tests_of_unchanged_items_stay_with_their_answers(world):  # noqa: F811
    _, chat = await reviewed(world)
    before = [t for t in (await build_view(world, chat))["tests"] if not t["from_base"]]
    start = await world.last_id(chat)
    path = f"/chats/{chat}/build/tests/{before[0]['id']}/answer"
    await world.call("PUT", path, 202, json={"expected": before[0]["expected"]})
    await world.settle(chat, start)
    world.behave(script(proposals=[EXTRA]))
    await world.say(chat, "이어서 집계도 해 줘")
    seen = await named(world, chat, "weekly_sum", "monday", "again")
    after = {t["id"]: t for t in seen["tests"] if not t["from_base"]}
    assert {t["id"] for t in before} <= set(after) and len(after) == len(before) + 1
    assert after[before[0]["id"]]["confirmed_by_user"]


async def test_a_failed_test_stays_when_something_else_is_added(world):  # noqa: F811
    wrong = (
        "right = tests\n"
        "def wrong(n, prompt, schema):\n"
        "    made = right(n, prompt, schema)\n"
        "    for t in made['tests']:\n"
        "        if t['name'] == 'skill:weekly_sum0': t['expected'][0]['rows'] = [['가나', 999]]\n"
        "    made['tests'] += [case('skill:weekly_sum', 5)] if 'skill:weekly_sum' in prompt else []\n"
        "    return made\n"
        "HOOKS['tests'] = wrong\n"
        "HOOKS['repair'] = lambda n, p, s: {'current_result_is_right': True, 'reason': '맞음'}\n"
    )
    version = await ready(world, wrong, [proposal()])
    chat, _ = await improve(world, version)
    assert not pick(await choose(world, chat), "build_ready")[0]["ready"]
    world.behave(script(wrong, [EXTRA]))
    await world.say(chat, "이어서 집계도 해 줘")
    seen = await named(world, chat, "weekly_sum", "again")
    assert [t["name"] for t in seen["tests"] if t["status"] != "passed"] == ["skill:weekly_sum0"]
    assert "통과하지 못한 테스트가 1건 있습니다." in seen["blockers"]
    await world.call("POST", f"/chats/{chat}/build/approve", 409)


async def test_removed_tests_return_when_too_few_are_left(world):  # noqa: F811
    _, chat = await reviewed(world)
    for name in ("m-1", "m-2"):
        start = await world.last_id(chat)
        await world.call("DELETE", f"/chats/{chat}/build/examples/{name}", 202)
        await world.settle(chat, start)
    world.behave(script(proposals=[EXTRA]))
    await world.say(chat, "이어서 집계도 해 줘")
    seen = await named(world, chat, "again")
    assert seen["added"]["tests_removed"] == []
    assert not [b for b in seen["blockers"] if "테스트" in b], seen["blockers"]


async def test_too_few_tests_cannot_be_left(world):  # noqa: F811
    _, chat = await reviewed(world, [SCHEDULE])
    start = await world.last_id(chat)
    await world.call("DELETE", f"/chats/{chat}/build/examples/m-1", 202)
    await world.settle(chat, start)
    answer = await world.call("DELETE", f"/chats/{chat}/build/examples/m-2", 409)
    assert "3건 이상" in answer.json()["detail"]
