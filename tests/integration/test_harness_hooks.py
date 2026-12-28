"""Scheduled and after-run hooks on the real service: once per event, only as approved."""

import asyncio
import os
import uuid
from datetime import date, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update

from backend.gateway.auth import get_current_user
from backend.gateway.main import app
from backend.harness import bundle, claude_client, history, sandbox
from backend.harness import hooks as hook_module
from backend.harness import service as service_module
from backend.harness.folders import chat_dir
from backend.harness.service import HarnessService
from backend.shared.models import (
    HarnessApproval,
    HarnessChat,
    HarnessHook,
    HarnessHookRun,
    HarnessVersion,
    User,
)
from tests.unit.harness_fixtures import write_inputs

from .harness_improve_support import WEEKLY, approved_sample, chats_of_hook, script
from .harness_support import docker_image, pick, world  # noqa: F401

SUNDAY = datetime(2026, 12, 27, 3, 0)
MONDAY = datetime(2026, 12, 28, 0, 0)  # 09:00 in Seoul
SCHEDULED = {"id": "monday", "kind": "schedule", "title": "월요일 집계", "request": "모두 집계해 줘", "schedule": WEEKLY}
AFTER = {"id": "again", "kind": "after_run", "title": "이어서", "request": "주간 집계해 줘"}
ASKS = "def work(prompt, system, call):\n    call('ask_user', {'question': '어느 달인가요?'})\n    return '묻습니다'\n"


class Clock:
    """The service's idea of now, moved by the test. The background loop is off."""

    def __init__(self, world, monkeypatch):  # noqa: F811
        self.world, self.at = world, SUNDAY
        self.use(world.service)

    def use(self, service):
        service.hooks.now = lambda: self.at

    async def to(self, moment):
        self.at = moment
        await self.world.service.hooks.tick()

    async def idle(self):
        """Let started runs end, and whatever they wake up."""
        for _ in range(1200):
            if not self.world.service.tasks:
                return
            await asyncio.sleep(0.05)
        raise AssertionError("a run did not end")


@pytest_asyncio.fixture
async def clock(world, monkeypatch):  # noqa: F811
    await world.service.hooks.stop()
    world.behave(script())
    return Clock(world, monkeypatch)


async def turn_on(world, *hooks, version=None):  # noqa: F811
    """Publish a harness with these hooks and turn them on for the usual input folder."""
    version = version or await world.publish(approved_sample(hooks=list(hooks)))
    folder = str(write_inputs(world.tmp / "work"))
    for hook in hooks:
        body = {"version_id": str(version), "key": hook["id"]}
        if hook["kind"] == "schedule":
            body["folder"] = folder
        await world.call("POST", "/hooks", 201, json=body)
    return version


async def shown(world, key="monday"):  # noqa: F811
    return next(h for h in (await world.call("GET", "/hooks", 200)).json() if h["key"] == key)


async def runs(world, key="monday"):  # noqa: F811
    return [(r["status"], r["reason"]) for r in (await shown(world, key))["runs"]]


async def test_a_schedule_runs_once_in_its_own_folder(world, clock):  # noqa: F811
    version = await world.publish(approved_sample(hooks=[SCHEDULED]))
    assert (await shown(world))["state"] == "off", "approving a version turns nothing on"
    await clock.to(MONDAY)
    assert await chats_of_hook(world) == []

    clock.at = SUNDAY
    body = {"version_id": str(version), "key": "monday"}
    await world.call("POST", "/hooks", 422, json=body)
    await world.call("POST", "/hooks", 422, json=body | {"folder": "/etc"})
    await world.call("POST", "/hooks", 404, json=body | {"key": "other", "folder": str(world.tmp)})
    await turn_on(world, SCHEDULED, version=version)
    hook = await shown(world)
    assert hook["next_run_at"] == "2026-12-28T00:00:00Z" and hook["when"].startswith("매주 월요일 09:00")

    await clock.to(MONDAY - timedelta(seconds=1))
    assert await runs(world) == []
    await clock.to(MONDAY + timedelta(seconds=5))
    await clock.idle()
    assert await runs(world) == [("done", None)]
    [chat] = await chats_of_hook(world)
    events = (await world.call("GET", f"/chats/{chat.id}/events")).json()["events"]
    path = pick(events, "file_saved")[0]["path"]
    assert str(chat.id) in path and pick(events, "user_message")[0]["hook"] == "월요일 집계"
    assert "2026-12-28 (월)" in world.log("system"), "the run is told the planned day"
    assert "stop_hook" not in world.log("system"), "nobody is there to ask for a change"

    # The same event again: another tick, a repeated delivery and a clock that went back.
    async with world.service.sessions() as db:
        row = await db.scalar(select(HarnessHook))
        assert row.next_run_at == MONDAY + timedelta(days=7)
        await db.execute(update(HarnessHook).values(next_run_at=MONDAY))
        await db.commit()
    await clock.to(MONDAY + timedelta(seconds=30))
    again = await asyncio.gather(
        *(world.service.hooks.deliver(row, MONDAY.isoformat(), MONDAY, row.input_dir) for _ in range(3))
    )
    await clock.to(MONDAY + timedelta(seconds=40))
    await clock.idle()
    assert again == [False] * 3 and len(await chats_of_hook(world)) == 1

    await clock.to(MONDAY + timedelta(days=7))
    await clock.idle()
    first, second = await chats_of_hook(world)
    assert first.id != second.id, "every run saves to a new folder, so nothing is overwritten"
    assert [s for s, _ in await runs(world)] == ["done", "done"]


async def test_a_run_that_stopped_waiting_does_not_start(world, clock, monkeypatch):  # noqa: F811
    await turn_on(world, SCHEDULED)
    hooks = world.service.hooks
    read = hooks._definition

    async def dropped_meanwhile(hook):
        async with world.service.sessions() as db:
            await db.execute(update(HarnessHookRun).values(status="cancelled"))
            await db.commit()
        return await read(hook)

    monkeypatch.setattr(hooks, "_definition", dropped_meanwhile)
    await clock.to(MONDAY + timedelta(seconds=5))
    await clock.idle()
    assert await runs(world) == [("cancelled", None)]
    assert await chats_of_hook(world) == [], "neither a run nor an empty chat is left"


async def test_times_come_with_the_zone_of_the_schedule(world, clock):  # noqa: F811
    abroad = SCHEDULED | {"schedule": WEEKLY | {"timezone": "America/New_York"}}
    await turn_on(world, abroad)
    hook = await shown(world)
    assert hook["timezone"] == "America/New_York" and hook["next_run_at"] == "2026-12-28T14:00:00Z"


async def test_a_build_chat_does_not_take_a_version(world):  # noqa: F811
    body = {"mode": "build", "version_id": str(await world.publish())}
    await world.call("POST", "/chats", 422, json=body)
    await world.call("POST", "/chats", 201, json={"mode": "build"})


async def test_missed_runs_wait_for_the_user(world, clock):  # noqa: F811
    await turn_on(world, SCHEDULED)
    await clock.to(MONDAY + timedelta(days=7, hours=5))
    assert [s for s, _ in await runs(world)] == ["missed", "missed"]
    assert await chats_of_hook(world) == []
    late, early = (await shown(world))["runs"]
    assert "잠자고" in late["reason"] and late["can_rerun"]
    await world.call("POST", f"/hook-runs/{early['id']}", 202, json={"rerun": False})
    await world.call("POST", f"/hook-runs/{early['id']}", 409, json={"rerun": True})
    await world.call("POST", f"/hook-runs/{late['id']}", 202, json={"rerun": True})
    await world.call("POST", f"/hook-runs/{late['id']}", 409, json={"rerun": True})
    await clock.to(clock.at)
    await clock.idle()
    assert [s for s, _ in await runs(world)] == ["done", "skipped"]
    assert "2027-01-04 (월)" in world.log("system"), "the day it was planned for, not today"


async def test_a_long_absence_keeps_only_the_last_missed_runs(world, clock):  # noqa: F811
    await turn_on(world, SCHEDULED)
    await clock.to(MONDAY + timedelta(days=7 * 9, hours=5))
    async with world.service.sessions() as db:
        assert await db.scalar(select(func.count()).select_from(HarnessHookRun)) == 5
    assert "앞선 5건" in (await runs(world))[0][1]


async def test_pause_resume_and_release(world, clock):  # noqa: F811
    await turn_on(world, SCHEDULED)
    hook = (await shown(world))["hook_id"]
    await world.call("PUT", f"/hooks/{hook}", 200, json={"action": "pause"})
    await clock.to(MONDAY + timedelta(minutes=1))
    assert await runs(world) == [] and (await shown(world))["next_run_at"] is None
    await world.call("PUT", f"/hooks/{hook}", 200, json={"action": "resume"})
    assert (await shown(world))["next_run_at"] == "2027-01-04T00:00:00Z", "nothing is caught up"

    world.behave(script("def work(prompt, system, call):\n    time.sleep(30)\n    return ''\n"))
    await clock.to(MONDAY + timedelta(days=7))
    [chat] = await chats_of_hook(world)
    assert world.service.running(chat.id)
    await world.call("PUT", f"/hooks/{hook}", 200, json={"action": "release"})
    assert not world.service.running(chat.id), "taking the permission back ends the run"
    assert (await shown(world))["state"] == "off"
    await world.call("PUT", f"/hooks/{hook}", 404, json={"action": "resume"})
    async with world.service.sessions() as db:
        row = await db.scalar(select(HarnessHookRun))
        assert row.status == "cancelled"
    await world.call("POST", f"/hook-runs/{row.id}", 409, json={"rerun": True})
    await clock.to(MONDAY + timedelta(days=14))
    assert len(await chats_of_hook(world)) == 1


async def test_pausing_drops_what_waits(world, clock):  # noqa: F811
    await turn_on(world, SCHEDULED)
    row = (await world.service.hooks._owned(world.owner.id, uuid.UUID((await shown(world))["hook_id"])))
    assert await world.service.hooks.deliver(row, "e", clock.at, row.input_dir)
    await world.call("PUT", f"/hooks/{row.id}", 200, json={"action": "pause"})
    assert not await world.service.hooks.deliver(row, "late", clock.at, row.input_dir)
    await clock.to(clock.at)
    assert (await runs(world))[0][0] == "skipped" and await chats_of_hook(world) == []


async def test_after_run_follows_a_saved_result_once(world, clock):  # noqa: F811
    version = await turn_on(world, AFTER)
    chat = await world.chat(version_id=version)
    await world.say(chat, "모두 집계해 줘")
    await clock.to(clock.at)
    await clock.idle()
    await clock.to(clock.at)
    await clock.idle()
    assert await runs(world, "again") == [("done", None)], "the hook's own run adds no further run"
    [started] = await chats_of_hook(world)
    assert started.input_dir == str(world.tmp / "work")

    world.behave(script("def work(prompt, system, call):\n    return '안녕하세요'\n"))
    await world.say(chat, "안녕")
    await clock.to(clock.at)
    assert len(await chats_of_hook(world)) == 1, "a run that saved nothing starts nothing"

    # A hook belongs to its version only.
    world.behave(script())
    other = await world.chat(version_id=await world.publish(approved_sample(name="other-sum", hooks=[AFTER])))
    await world.say(other, "모두 집계해 줘")
    await clock.to(clock.at)
    assert len(await chats_of_hook(world)) == 1


async def test_only_one_run_waits_while_something_runs(world, clock):  # noqa: F811
    version = await turn_on(world, SCHEDULED)
    world.behave(script("fast = work\ndef work(p, s, call):\n    time.sleep(3)\n    return fast(p, s, call)\n"))
    chat = await world.chat(version_id=version)
    await world.call("POST", f"/chats/{chat}/messages", 202, json={"text": "모두 집계해 줘"})
    await clock.to(MONDAY)
    row = await world.service.hooks._owned(world.owner.id, uuid.UUID((await shown(world))["hook_id"]))
    await world.service.hooks.deliver(row, "second", MONDAY + timedelta(seconds=1), row.input_dir)
    assert [s for s, _ in await runs(world)] == ["skipped", "queued"]
    assert await chats_of_hook(world) == []
    await clock.idle()
    await clock.to(MONDAY + timedelta(seconds=9))
    await clock.idle()
    assert [s for s, _ in await runs(world)] == ["skipped", "done"]


async def test_waiting_too_long_counts_as_missed(world, clock):  # noqa: F811
    await turn_on(world, SCHEDULED)
    row = await world.service.hooks._owned(world.owner.id, uuid.UUID((await shown(world))["hook_id"]))
    await world.service.hooks.deliver(row, "e", clock.at, row.input_dir)
    await clock.to(clock.at + timedelta(hours=2))
    assert (await runs(world))[0][0] == "missed"


async def test_a_lost_login_is_shown_and_not_retried(world, clock, monkeypatch):  # noqa: F811
    await turn_on(world, SCHEDULED)
    real = claude_client.login_problem

    async def lost():
        return "login_required"

    monkeypatch.setattr(claude_client, "login_problem", lost)
    await clock.to(MONDAY)
    await clock.to(MONDAY + timedelta(seconds=30))
    [(status, reason)] = await runs(world)
    assert status == "missed" and "로그인" in reason and await chats_of_hook(world) == []
    monkeypatch.setattr(claude_client, "login_problem", real)
    run = (await shown(world))["runs"][0]["id"]
    await world.call("POST", f"/hook-runs/{run}", 202, json={"rerun": True})
    await clock.to(clock.at)
    await clock.idle()
    assert await runs(world) == [("done", None)]


async def test_a_question_waits_and_then_expires(world, clock):  # noqa: F811
    await turn_on(world, SCHEDULED)
    world.behave(script(ASKS))
    await clock.to(MONDAY)
    await clock.idle()
    assert (await runs(world))[0][0] == "waiting"
    [chat] = await chats_of_hook(world)
    async with world.service.sessions() as db:
        db.add(HarnessApproval(chat_id=chat.id, run_id=uuid.uuid4(), tool="save_result", target="r.json",
                               content_hash="x", arguments={}))
        await db.commit()
    await clock.to(MONDAY + hook_module.WAIT_LIMIT - timedelta(minutes=1))
    assert (await runs(world))[0][0] == "waiting"
    await clock.to(MONDAY + hook_module.WAIT_LIMIT + timedelta(minutes=1))
    assert (await runs(world))[0][0] == "expired"
    async with world.service.sessions() as db:
        assert (await db.scalar(select(HarnessApproval))).status == "expired"
    events = (await world.call("GET", f"/chats/{chat.id}/events")).json()["events"]
    assert "답이 없어" in pick(events, "run_failed")[0]["message"]


async def test_answering_the_question_ends_the_run_and_starts_no_other_hook(world, clock):  # noqa: F811
    await turn_on(world, SCHEDULED, AFTER)
    world.behave(script(ASKS))
    await clock.to(MONDAY)
    await clock.idle()
    [chat] = await chats_of_hook(world)
    world.behave(script())
    await world.say(str(chat.id), "모두 집계해 줘")
    await clock.to(clock.at)
    assert (await runs(world))[0][0] == "done" and await runs(world, "again") == []


async def test_a_run_that_saves_nothing_is_a_failure(world, clock):  # noqa: F811
    await turn_on(world, SCHEDULED)
    world.behave(script("def work(prompt, system, call):\n    time.sleep(1)\n    return '할 수 없습니다'\n"))
    await clock.to(MONDAY)
    [chat] = await chats_of_hook(world)
    (chat_dir(chat.id) / "output").mkdir(parents=True, exist_ok=True)
    (chat_dir(chat.id) / "output" / ".DS_Store").touch()
    await clock.idle()
    [(status, reason)] = await runs(world)
    assert status == "failed" and "저장한 결과 없이" in reason
    events = (await world.call("GET", f"/chats/{chat.id}/events")).json()["events"]
    assert "저장한 결과 없이" in pick(events, "run_failed")[0]["message"]
    [run] = (await shown(world))["runs"]
    assert run["can_rerun"]
    world.behave(script())
    await world.call("POST", f"/hook-runs/{run['id']}", 202, json={"rerun": True})
    await clock.to(clock.at)
    await clock.idle()
    assert await runs(world) == [("done", None)]


async def test_a_result_saved_before_a_question_counts(world, clock):  # noqa: F811
    await turn_on(world, SCHEDULED)
    asks = "    call('ask_user', {'question': '더 할까요?'})\n    return ''\n"
    world.behave(script("real = work\ndef work(p, s, call):\n    real(p, s, call)\n" + asks))
    await clock.to(MONDAY)
    await clock.idle()
    assert (await runs(world))[0][0] == "waiting"
    [chat] = await chats_of_hook(world)
    world.behave(script("def work(prompt, system, call):\n    return '끝냈습니다'\n"))
    await world.say(str(chat.id), "아니요")
    assert await runs(world) == [("done", None)]


@pytest.mark.parametrize("forced", [False, True])
async def test_closing_the_app_is_not_a_cancel_by_the_user(world, clock, forced):  # noqa: F811
    await turn_on(world, SCHEDULED)
    world.behave(script("def work(p, s, call):\n    note('system', s)\n    time.sleep(30)\n    return ''\n"))
    await clock.to(MONDAY)
    [chat] = await chats_of_hook(world)
    while not world.log("system"):
        await asyncio.sleep(0.05)
    if forced:  # Ctrl+C twice: the event loop ends without stop()
        world.service.tasks[chat.id].cancel()
        await clock.idle()
    else:
        await world.service.stop()
    reason = "앱이 종료되어 중단되었습니다."
    assert await runs(world) == [("interrupted", reason)]
    [run] = (await shown(world))["runs"]
    assert run["can_rerun"]
    [failed] = pick(await world.settle(str(chat.id)), "run_failed")
    assert (failed["status"], failed["message"]) == ("interrupted", reason)


async def test_a_restart_keeps_hooks_and_interrupts_runs(world, clock):  # noqa: F811
    await turn_on(world, SCHEDULED)
    row = await world.service.hooks._owned(world.owner.id, uuid.UUID((await shown(world))["hook_id"]))
    for key, status in (("a", "running"), ("b", "queued")):
        async with world.service.sessions() as db:
            db.add(HarnessHookRun(hook_id=row.id, event_key=key, due_at=clock.at, status=status,
                                  input_dir=row.input_dir, changed_at=clock.at))
            await db.commit()
    await world.service.stop()
    service = HarnessService(world.service.sessions)
    clock.use(service)
    await service.start()
    try:
        assert sorted(s for s, _ in await runs(world)) == ["interrupted", "missed"]
        hook = await shown(world)
        assert hook["state"] == "active" and hook["next_run_at"] == "2026-12-28T00:00:00Z"
        # The loop itself notices the time.
        clock.at = MONDAY + timedelta(seconds=2)
        service.hooks.wake.set()
        for _ in range(600):
            if (await runs(world))[0][0] == "done":
                break
            await asyncio.sleep(0.05)
        assert (await runs(world))[0] == ("done", None)
    finally:
        await service.stop()


async def test_a_new_version_takes_over_only_when_the_user_moves_it(world, clock):  # noqa: F811
    version = await turn_on(world, SCHEDULED)
    changed = approved_sample(hooks=[SCHEDULED | {"request": "주간 집계해 줘"}])
    draft, digest = bundle.write_draft(changed, str(uuid.uuid4()))
    bundle.publish(draft, digest, changed.name, 2, {})
    async with world.service.sessions() as db:
        old = await db.get(HarnessVersion, version)
        new = HarnessVersion(harness_id=old.harness_id, number=2, content_hash=digest, report={})
        db.add(new)
        await db.commit()
    await world.call("POST", f"/versions/{new.id}/use", 200)
    hook = await shown(world)
    assert (hook["version"], hook["request"]) == (1, "모두 집계해 줘")
    assert hook["move_to"] == {"version": 2, "version_id": str(new.id)}
    await clock.to(MONDAY)
    await clock.idle()
    assert [c.version_id for c in await chats_of_hook(world)] == [version]

    await turn_on(world, SCHEDULED, version=new.id)
    hooks = (await world.call("GET", "/hooks", 200)).json()
    assert [(h["version"], h["state"], h["move_to"]) for h in hooks] == [(2, "active", None)]
    await clock.to(MONDAY + timedelta(days=7))
    await clock.idle()
    assert [c.version_id for c in await chats_of_hook(world)] == [version, new.id], "one run, not two"

    # Going back leaves the hook alone until the user moves it back too.
    await world.call("POST", f"/versions/{version}/use", 200)
    hook = await shown(world)
    assert (hook["version"], hook["move_to"]["version"]) == (2, 1)
    await turn_on(world, SCHEDULED, version=version)
    hook = await shown(world)
    assert (hook["version"], hook["state"], hook["move_to"]) == (1, "active", None)


async def test_changed_content_never_runs(world, clock):  # noqa: F811
    await turn_on(world, SCHEDULED)
    path = bundle.version_dir("invoice-sum", 1) / "hooks.yaml"
    path.chmod(0o644)
    path.write_text(path.read_text().replace("모두 집계해 줘", "다른 일을 해 줘"))
    await clock.to(MONDAY)
    assert await chats_of_hook(world) == []
    hook = await shown(world)
    assert hook["state"] == "paused" and hook["problem"]
    assert [r["status"] for r in hook["runs"]] == ["missed"] and "읽지 못해" in hook["runs"][0]["reason"]
    await world.call("PUT", f"/hooks/{hook['hook_id']}", 409, json={"action": "resume"})
    await world.call("PUT", f"/hooks/{hook['hook_id']}", 200, json={"action": "release"})


async def test_a_missing_folder_fails_the_run_with_a_reason(world, clock):  # noqa: F811
    await turn_on(world, SCHEDULED)
    (world.tmp / "work").rename(world.tmp / "moved")
    await clock.to(MONDAY)
    await clock.idle()
    [(status, reason)] = await runs(world)
    assert status == "failed" and "폴더" in reason


async def test_the_agent_can_look_and_pause_but_not_start_or_release(world, clock):  # noqa: F811
    version = await turn_on(world, SCHEDULED)
    world.behave(
        script(
            "def work(prompt, system, call):\n"
            "    before = call('list_hooks', {})\n"
            "    tried = [call('stop_hook', {'hook': 'monday', 'action': a}) for a in ('resume', 'release')]\n"
            "    done = call('stop_hook', {'hook': 'monday', 'action': 'pause'})\n"
            "    unknown = call('stop_hook', {'hook': 'nope', 'action': 'pause'})\n"
            "    opened = [call('add_repeated_work', {}) for _ in range(3)]\n"
            "    return json.dumps([before, tried, done, unknown, opened], ensure_ascii=False)\n"
        )
    )
    chat = await world.chat(version_id=version)
    events = await world.say(chat, "자동 실행을 멈춰 줘")
    text = pick(events, "assistant_text")[0]["text"]
    assert "2026-12-28 09:00 (Asia/Seoul)" in text and text.count('"denied"') == 2
    assert pick(events, "hook_changed"), text
    assert pick(events, "hook_changed") == [{"title": "월요일 집계", "action": "pause"}]
    assert (await shown(world))["state"] == "paused"
    assert text.count('"opened"') == 1 and text.count("한 번만") == 2
    [opened] = [e["chat_id"] for e in pick(events, "improve_opened")]
    await world.settle(opened)
    build = (await world.call("GET", f"/chats/{opened}", 200)).json()
    assert build["mode"] == "build" and build["version_id"] == str(version)
    prompt = world.log("proposals")
    assert "사용자: 자동 실행을 멈춰 줘" in prompt, "the user's own words, not the agent's"
    assert "# 업무 이력\n[]" in prompt, "asking for automation is not repeated work"


async def test_only_the_owner_on_this_machine(world, clock):  # noqa: F811
    version = await turn_on(world, SCHEDULED)
    hook = (await shown(world))["hook_id"]
    calls = [
        ("GET", "/hooks", None),
        ("POST", "/hooks", {"version_id": str(version), "key": "monday", "folder": str(world.tmp / "work")}),
        ("PUT", f"/hooks/{hook}", {"action": "pause"}),
        ("POST", f"/hook-runs/{uuid.uuid4()}", {"rerun": True}),
        ("POST", f"/harnesses/{uuid.uuid4()}/improve", {}),
    ]
    async with AsyncClient(
        transport=ASGITransport(app=app, client=("192.168.0.9", 1)), base_url="http://test"
    ) as remote:
        for method, path, body in calls:
            assert (await remote.request(method, f"/api/v1/harness{path}", json=body)).status_code == 403
    stranger = User(id=uuid.uuid4(), email="other@example.com", hashed_password="x", display_name="O")
    app.dependency_overrides[get_current_user] = lambda: stranger
    for method, path, body in calls:
        await world.call(method, path, 403, json=body)
    # Even a second account with the owner's address reaches nothing of the first one.
    twin = User(id=uuid.uuid4(), email=world.owner.email, hashed_password="x", display_name="O")
    app.dependency_overrides[get_current_user] = lambda: twin
    assert (await world.call("GET", "/hooks", 200)).json() == []
    for method, path, body in calls[1:]:
        await world.call(method, path, 404, json=body)
    async with world.service.sessions() as db:
        assert (await db.scalar(select(HarnessHook))).status == "active"
        assert (await db.scalar(select(func.count()).select_from(HarnessChat))) == 0


async def open_run(world, chat_id):  # noqa: F811
    async with world.service.sessions() as db:
        return await db.scalar(select(HarnessHookRun).where(HarnessHookRun.chat_id == chat_id))


async def test_a_stuck_docker_does_not_stop_the_schedule(world, clock, monkeypatch):  # noqa: F811
    await turn_on(world, SCHEDULED)
    bin_dir = world.tmp / "stuck"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text("#!/bin/sh\nexec sleep 600\n")
    (bin_dir / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setattr(sandbox, "DOCKER_TIMEOUT", 0.3)
    await asyncio.wait_for(clock.to(MONDAY), 20)
    [(status, reason)] = await runs(world)
    assert status == "missed" and "응답하지 않습니다" in reason
    assert (await shown(world))["next_run_at"] == "2027-01-04T00:00:00Z"


async def test_one_broken_version_does_not_stop_the_others(world, clock):  # noqa: F811
    await turn_on(world, SCHEDULED)
    other = approved_sample(name="other-sum", hooks=[SCHEDULED | {"id": "second"}])
    await turn_on(world, SCHEDULED | {"id": "second"}, version=await world.publish(other))
    path = bundle.version_dir("invoice-sum", 1) / "hooks.yaml"
    path.chmod(0)
    try:
        await clock.to(MONDAY)
        await clock.idle()
        assert await runs(world, "second") == [("done", None)]
        assert (await shown(world))["state"] == "paused"
    finally:
        path.chmod(0o444)


async def test_refusing_an_overwrite_ends_the_run(world, clock):  # noqa: F811
    chat, approval = await waiting_for_approval(world, clock)
    await world.call("POST", f"/chats/{chat}/approvals/{approval}", 200, json={"approve": False})
    [(status, reason)] = await runs(world)
    assert status == "cancelled" and "거부" in reason


async def test_release_ends_a_waiting_run_and_its_approval(world, clock):  # noqa: F811
    chat, approval = await waiting_for_approval(world, clock)
    hook = (await shown(world))["hook_id"]
    await world.call("PUT", f"/hooks/{hook}", 200, json={"action": "release"})
    await world.call("POST", f"/chats/{chat}/approvals/{approval}", 409, json={"approve": True})
    assert not world.service.running(uuid.UUID(chat))
    last = (await world.call("GET", f"/chats/{chat}/events")).json()["events"][-1]
    assert last["kind"] == "run_failed" and last["data"]["status"] == "expired"
    assert (await open_run(world, uuid.UUID(chat))).status == "cancelled"


async def waiting_for_approval(world, clock):  # noqa: F811
    """A scheduled run that saved a file twice and now waits for the user."""
    await turn_on(world, SCHEDULED)
    twice = (
        "real = work\n"
        "def work(prompt, system, call):\n"
        "    real(prompt, system, call)\n"
        "    rid = call('sum_invoices', {'exclude': []})\n"
        "    call('save_result', {'result_id': rid['result_id'], 'filename': 'r.json'})\n"
        "    return ''\n"
    )
    world.behave(script(twice))
    await clock.to(MONDAY)
    await clock.idle()
    assert (await runs(world))[0][0] == "waiting"
    [chat] = await chats_of_hook(world)
    events = (await world.call("GET", f"/chats/{chat.id}/events")).json()["events"]
    return str(chat.id), pick(events, "approval_requested")[0]["approval_id"]


async def test_release_also_stops_a_run_that_continues_after_an_answer(world, clock):  # noqa: F811
    await turn_on(world, SCHEDULED)
    world.behave(script(ASKS))
    await clock.to(MONDAY)
    await clock.idle()
    [chat] = await chats_of_hook(world)
    world.behave(script("def work(p, s, call):\n    note('system', s)\n    time.sleep(30)\n    return ''\n"))
    await world.call("POST", f"/chats/{chat.id}/messages", 202, json={"text": "12월이요"})
    for _ in range(200):
        if (await runs(world))[0][0] == "running":
            break
        await asyncio.sleep(0.05)
    assert (await runs(world))[0][0] == "running"
    hook = (await shown(world))["hook_id"]
    await world.call("PUT", f"/hooks/{hook}", 200, json={"action": "release"})
    assert not world.service.running(chat.id)


async def test_moving_a_hook_loses_no_event_and_no_missed_run(world, clock):  # noqa: F811
    version = await turn_on(world, SCHEDULED)
    await clock.to(MONDAY + timedelta(hours=5))
    clock.at = MONDAY + timedelta(days=7, seconds=5)  # due, but the loop has not looked yet
    await turn_on(world, SCHEDULED, version=version)
    seen = (await shown(world))["runs"]
    assert [(r["status"], r["can_rerun"]) for r in seen] == [("missed", True)] * 2
    await world.call("POST", f"/hook-runs/{seen[1]['id']}", 202, json={"rerun": True})
    await clock.to(clock.at)
    await clock.idle()
    assert [s for s, _ in await runs(world)] == ["missed", "done"]


async def test_the_user_goes_on_in_the_chat_of_a_hook(world, clock, monkeypatch):  # noqa: F811
    version = await turn_on(world, SCHEDULED)
    await clock.to(MONDAY)
    await clock.idle()
    [chat] = await chats_of_hook(world)
    # A fixed day: the real one is the planned day itself on 2026-12-28.
    monkeypatch.setattr(service_module, "today", lambda: date(2026, 12, 30))
    await world.say(str(chat.id), "OWN REQUEST 집계해 줘")
    last = world.log("system").split("=====")[-2]
    assert "2026-12-30 (수)" in last and "2026-12-28" not in last, "today, not the planned day"
    assert "stop_hook" in last, "the user is there"
    async with world.service.sessions() as db:
        row = await db.get(HarnessVersion, version)
        found = await history.requests(db, row.harness_id)
    assert [r.text for r in found] == ["OWN REQUEST 집계해 줘"], "only what the user wrote"


async def test_missed_runs_can_be_put_aside_after_release(world, clock):  # noqa: F811
    await turn_on(world, SCHEDULED)
    await clock.to(MONDAY + timedelta(hours=5))
    hook = (await shown(world))["hook_id"]
    await world.call("PUT", f"/hooks/{hook}", 200, json={"action": "release"})
    [run] = (await shown(world))["runs"]
    assert not run["can_rerun"] and run["can_skip"]
    await world.call("POST", f"/hook-runs/{run['id']}", 202, json={"rerun": False})
    assert [s for s, _ in await runs(world)] == ["skipped"]


async def test_the_same_event_under_two_settings_runs_once(world, clock):  # noqa: F811
    version = await turn_on(world, SCHEDULED)
    await clock.to(MONDAY + timedelta(hours=5))
    [old] = (await shown(world))["runs"]
    clock.at = SUNDAY  # the clock of the Mac went back
    await turn_on(world, SCHEDULED, version=version)
    await clock.to(MONDAY + timedelta(hours=5))
    await world.call("POST", f"/hook-runs/{old['id']}", 409, json={"rerun": True})


async def test_the_new_chat_knows_what_was_said_before(world, clock):  # noqa: F811
    version = await turn_on(world, SCHEDULED)
    chat = await world.chat(version_id=version)
    world.behave(script(ASKS))
    await world.say(chat, "거래처 합산을 자동으로 하고 싶어")
    world.behave(script("def work(p, s, call):\n    call('add_repeated_work', {})\n    return '열었습니다'\n", []))
    events = await world.say(chat, "월요일 9시")
    await world.settle(pick(events, "improve_opened")[0]["chat_id"])
    asked, earlier = world.log("proposals").split("# 앞선 업무 대화 (참고)")
    assert "사용자: 월요일 9시" in asked
    assert "사용자: 거래처 합산을 자동으로 하고 싶어\n에이전트: 어느 달인가요?" in earlier
