"""Going back to a version, exports, load tests and comparisons through the real API."""

import asyncio
import io
import json
import uuid
import zipfile

import pytest
from sqlalchemy import select, update

from backend.harness import agent, batch, bundle, sandbox, trial
from backend.harness.service import HarnessService
from backend.harness.toolbox import Toolbox
from backend.shared.models import HarnessBatch, HarnessChat, HarnessRun, HarnessVersion

from .harness_improve_support import (
    approve,
    approved_sample,
    build_view,
    choose,
    harness_of,
    improve,
    past,
    proposal,
    script,
)
from .harness_support import docker_image, pick, world  # noqa: F401
from .test_harness_version import HISTORY

LIMIT = "Claude usage limit reached"


@pytest.fixture
async def two(world):  # noqa: F811
    """A harness whose version 2 adds a skill, made by really building it."""
    world.behave(script(proposals=[proposal()]))
    first = await world.publish(approved_sample())
    await past(world, first, HISTORY)
    chat, _ = await improve(world, first)
    await choose(world, chat)
    second = (await approve(world, chat))["version_id"]
    return first, second


async def listed(world):  # noqa: F811
    rows = (await world.call("GET", "/harnesses", 200)).json()
    return {r["version"]: r for r in rows}


async def ended(world, made, tries=1200):  # noqa: F811
    """Wait for a batch to end and return it."""
    harness = None
    async with world.service.sessions() as db:
        harness = (await db.get(HarnessBatch, uuid.UUID(made["id"]))).harness_id
    for _ in range(tries):
        rows = (await world.call("GET", f"/harnesses/{harness}/batches", 200)).json()
        row = next(r for r in rows if r["id"] == made["id"])
        if row["status"] != "running" and not world.service.tasks:
            return row
        await asyncio.sleep(0.05)
    raise AssertionError("the batch did not end")


async def measured(world, made):  # noqa: F811
    """Wait until the first request of a batch has a result."""
    for _ in range(1200):
        async with world.service.sessions() as db:
            harness = (await db.get(HarnessBatch, uuid.UUID(made["id"]))).harness_id
        rows = (await world.call("GET", f"/harnesses/{harness}/batches", 200)).json()
        if next(r for r in rows if r["id"] == made["id"])["groups"][0]["counts"]["passed"]:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("nothing was measured")


async def start(world, expect=202, **body):  # noqa: F811
    return (await world.call("POST", "/batches", expect, json=body)).json()


async def test_version_one_is_back_after_a_restart(world, two):  # noqa: F811
    first, second = two
    assert [(n, r["current"]) for n, r in sorted((await listed(world)).items())] == [(1, False), (2, True)]
    assert (await listed(world))[2]["skills"][0]["name"] == "weekly_sum"
    hashes = [bundle.content_hash(bundle.version_dir("invoice-sum", n)) for n in (1, 2)]

    await world.service.stop()
    service = HarnessService(world.service.sessions)
    await service.start()
    world.http._transport.app.state.harness = world.service = service
    work = await world.chat(version_id=second)
    assert pick(await world.say(work, "주간 집계해 줘"), "file_saved"), "version 2 runs after a restart"

    await world.call("POST", f"/versions/{first}/use", 200)
    rows = await listed(world)
    assert (rows[1]["current"], rows[2]["current"], rows[1]["skills"]) == (True, False, [])
    work = await world.chat(version_id=first)
    assert pick(await world.say(work, "집계해 줘"), "file_saved")
    assert "weekly_sum:" not in world.log("system").split("=====")[-2], "version 1 has no skill"
    assert hashes == [bundle.content_hash(bundle.version_dir("invoice-sum", n)) for n in (1, 2)]

    # New work starts from the version in use, and never takes a number again.
    chat, _ = await improve(world, first)
    seen = await build_view(world, chat)
    assert (seen["base_version"], seen["version"]) == (1, 3)
    await choose(world, chat)
    assert (await approve(world, chat))["version"] == 3
    rows = await listed(world)
    assert rows[3]["current"] and rows[3]["base_version"] == 1
    assert (await build_view(world, chat))["version"] == 3


async def test_a_changed_or_foreign_version_cannot_be_used(world, two):  # noqa: F811
    first, _ = two
    await world.call("POST", f"/versions/{uuid.uuid4()}/use", 404)
    async with world.service.sessions() as db:
        values = {"content_hash": "0" * 64}
        await db.execute(update(HarnessVersion).where(HarnessVersion.id == first).values(**values))
        await db.commit()
    await world.call("POST", f"/versions/{first}/use", 409)
    await world.call("GET", f"/versions/{first}/export/check", 409)
    assert (await listed(world))[2]["current"]


async def test_an_export_holds_the_harness_without_the_owners_data(world, two):  # noqa: F811
    _, second = two
    await world.chat(version_id=second)  # its linked folder has A상사 and B물산
    seen = (await world.call("GET", f"/versions/{second}/export/check", 200)).json()
    assert (seen["blocked"], seen["unchecked"], seen["left_out"]) == ([], [], 1)
    answer = await world.call("GET", f"/versions/{second}/export?seen={seen['seen']}", 200)
    archive = zipfile.ZipFile(io.BytesIO(answer.content))
    assert "invoice-sum-v2.zip" in answer.headers["content-disposition"]
    whole = "".join(archive.read(n).decode() for n in archive.namelist())
    assert "weekly_sum" in whole and str(world.tmp) not in whole and "기존 4" not in whole
    for name in archive.namelist():
        if name.endswith(".json"):
            json.loads(archive.read(name))


async def test_one_hundred_fixed_requests_add_up(world, two):  # noqa: F811
    _, second = two
    before = world.log("work")
    made = await start(world, kind="mock", version_id=second)
    row = await ended(world, made, 4000)
    assert (row["status"], [g["concurrency"] for g in row["groups"]]) == ("done", [1, 5])
    for group in row["groups"]:
        assert group["planned"] == 100 == sum(group["counts"].values())
        assert group["counts"]["passed"] == 100, group["problems"]
        assert group["mean_seconds"] <= group["p95_seconds"] and group["tokens"] == {}
    assert row["groups"][0]["wall_seconds"] > row["groups"][1]["wall_seconds"]
    assert world.log("work") == before, "no model was called"
    assert not any((bundle.home() / "batches").iterdir()), "copies are removed"


async def test_tests_without_a_recording_are_named(world, two):  # noqa: F811
    _, second = two
    harness = (await world.service.load_version(uuid.UUID(str(second))))[0]
    async with world.service.sessions() as db:
        chats = (await db.scalars(select(HarnessChat))).all()
        chat = next(c for c in chats if c.state.get("approved_version") == str(second))
        gone = next(t for t in harness.tests if chat.state["results"][t.id]["calls"])
        results = chat.state["results"] | {gone.id: {"status": "passed", "calls": []}}
        chat.state = chat.state | {"results": results}
        await db.commit()
    row = await ended(world, await start(world, kind="mock", version_id=second, count=2))
    assert row["status"] == "done" and gone.name in row["skipped_tests"]
    assert len(row["skipped_tests"]) < len(harness.tests)


async def test_a_live_check_measures_the_model_and_starts_no_hook(world, two):  # noqa: F811
    _, second = two
    async with world.service.sessions() as db:
        runs = len((await db.scalars(select(HarnessRun))).all())
    row = await ended(world, await start(world, kind="live", version_id=second))
    group = row["groups"][0]
    assert (row["status"], group["planned"], group["counts"]["passed"]) == ("done", 5, 5)
    assert group["tokens"]["input_tokens"] == 5
    async with world.service.sessions() as db:
        assert len((await db.scalars(select(HarnessRun))).all()) == runs


async def test_nothing_new_starts_after_the_usage_limit(world, two, monkeypatch):  # noqa: F811
    _, second = two
    real, calls = batch.run_trial, []

    async def limited(*args):
        calls.append(1)
        if len(calls) > 2:
            raise batch.claude_client.ClaudeError("usage_limit")
        return await real(*args)

    monkeypatch.setattr(batch, "run_trial", limited)
    row = await ended(world, await start(world, kind="live", version_id=second))
    assert (row["status"], len(calls)) == ("limited", 3) and "한도" in row["reason"]
    assert (row["groups"][0]["counts"]["passed"], row["groups"][0]["counts"]["not_run"]) == (2, 3)


async def test_two_versions_are_compared_with_the_tests_both_can_pass(world, two):  # noqa: F811
    first, second = two
    # Version 2 now stops halfway on what version 1 can do.
    worse = "old = work\ndef work(p, s, c): return '모름' if 'weekly_sum:' in s else old(p, s, c)\n"
    world.behave(script(worse))
    async with world.service.sessions() as db:
        harness = str((await db.get(HarnessVersion, first)).harness_id)
    await start(world, 422, kind="compare", version_id=second, other_version_id=str(second))
    await start(world, 404, kind="compare", version_id=second)
    made = await start(world, kind="compare", version_id=second, other_version_id=str(first))
    row = await ended(world, made)
    assert [g["version"] for g in row["groups"]] == [1, 2]
    assert [g["planned"] for g in row["groups"]] == [4, 4] and len(row["skipped_tests"]) == 2
    assert [g["counts"]["passed"] for g in row["groups"]] == [4, 0]
    found = row["differences"]
    assert len(found) == 4 and found[0]["old"]["status"] == "passed" != found[0]["new"]["status"]
    assert found[0]["old"]["actual"]["totals"] and not found[0]["new"]["actual"]
    assert (await world.call("GET", f"/harnesses/{harness}/batches", 200)).json()[0]["kind"] == "compare"


async def test_a_batch_can_be_stopped_and_blocks_a_second_one(world, two):  # noqa: F811
    first, second = two
    made = await start(world, kind="mock", version_id=second)
    await start(world, 409, kind="mock", version_id=second)
    for _ in range(400):
        row = (await world.call("GET", f"/harnesses/{await harness_of(world, second)}/batches")).json()[0]
        if row["groups"][0]["counts"]["passed"] >= 2:
            break
        await asyncio.sleep(0.05)
    answer = await world.call("POST", f"/batches/{made['id']}/cancel", 200)
    assert answer.json() == {"cancelled": True}
    row = await ended(world, made)
    assert row["status"] == "cancelled"
    assert all(sum(g["counts"].values()) == 100 for g in row["groups"])
    assert row["groups"][1]["counts"]["not_run"] == 100
    await start(world, 409, kind="mock", version_id=str(first))  # it was not built here
    await world.call("POST", f"/batches/{uuid.uuid4()}/cancel", 404)
    await start(world, 422, kind="live", version_id=second, count=21)


async def test_a_restart_keeps_what_was_measured(world, two):  # noqa: F811
    _, second = two
    made = await start(world, kind="mock", version_id=second)
    await measured(world, made)
    await world.service.stop()
    async with world.service.sessions() as db:
        row = await db.get(HarnessBatch, uuid.UUID(made["id"]))
        assert row.status == "interrupted" and row.result["groups"][0]["items"]
        row.status = "running"  # as after a crash
        await db.commit()
    service = HarnessService(world.service.sessions)
    await service.start()
    world.http._transport.app.state.harness = world.service = service
    row = await ended(world, made)
    assert row["status"] == "interrupted" and row["groups"][0]["counts"]["passed"]


async def test_stopping_works_when_docker_does_not_answer(world, two, monkeypatch):  # noqa: F811
    _, second = two
    made = await start(world, kind="mock", version_id=second)
    await asyncio.sleep(1.5)

    async def stuck(*args):
        raise sandbox.SandboxError(sandbox.NO_ANSWER)

    docker = sandbox._docker
    monkeypatch.setattr(sandbox, "_docker", stuck)
    await asyncio.wait_for(world.call("POST", f"/batches/{made['id']}/cancel", 200), 10)
    row = await ended(world, made)
    assert row["status"] == "cancelled" and row["groups"][0]["counts"]["not_run"] > 90
    assert row["groups"][0]["counts"]["error"] == 0

    # What could not be removed goes at the next start.
    monkeypatch.setattr(sandbox, "_docker", docker)
    await world.service.stop()
    world.service = HarnessService(world.service.sessions)
    await world.service.start()
    await asyncio.sleep(1)
    _, left = await docker("ps", "-aq", "--filter", f"label={sandbox.INSTANCE}={sandbox.instance()}")
    assert left == ""


async def test_an_export_knows_folders_linked_earlier(world, two):  # noqa: F811
    _, second = two
    chat = await world.chat(version_id=second, folder=False)
    for name in ("first", "second"):
        (world.tmp / name).mkdir()
        (world.tmp / name / "a.csv").write_text("거래처,금액\n보류도,1\n" if name == "first" else "x\n")
        body = {"path": str(world.tmp / name)}
        await world.call("PUT", f"/chats/{chat}/folder", 200, json=body)
    seen = (await world.call("GET", f"/versions/{second}/export/check", 200)).json()
    assert "보류도" in {r["text"] for r in seen["review"]}, "the skill text says it"


async def test_a_calculation_is_saved_even_if_another_came_after_it(world, two, tmp_path):  # noqa: F811
    first, _ = two
    harness, root, _, _ = await world.service.load_version(first)
    test = harness.tests[0]

    def compute(words, made):
        return {"tool": "sum_invoices", "arguments": {"exclude": words}, "result_id": made}

    save = {"tool": "save_result", "arguments": {"filename": "r.json", "result_id": "r_1"}}
    calls = [compute(["취소"], "r_1"), compute(["정상"], "r_2"), save]
    target = batch.Target(1, harness, root)
    done = await batch._replay(tmp_path / "b", "run", target, test, calls)
    assert done["status"] == "passed", done


async def test_copies_of_a_crash_are_removed_at_the_next_start(world):  # noqa: F811
    left = bundle.home() / "batches" / "x" / "in"
    left.mkdir(parents=True)
    (left / "a.csv").write_text("한빛상사")
    await world.service.stop()
    world.service = HarnessService(world.service.sessions)
    await world.service.start()
    assert not (bundle.home() / "batches").exists()


async def test_a_build_that_retried_a_calculation_can_be_repeated(world, two, tmp_path, monkeypatch):  # noqa: F811
    first, _ = two
    harness, root, _, _ = await world.service.load_version(first)
    compute, asked = Toolbox._compute, []

    async def once_broken(self, tool, arguments):
        asked.append(tool)
        if len(asked) == 1:
            raise sandbox.SandboxError("x")
        return await compute(self, tool, arguments)

    async def model(server, harness, root, workspace, prompt, *, run_id, emit, **rest):
        workspace.prepare()
        box = Toolbox(run_id, harness, root / "tools", workspace, emit, True)
        made = [await box.call("sum_invoices", {"exclude": w}) for w in (["취소"], ["정상"], ["취소"])]
        await box.call("save_result", {"filename": "r.json", "result_id": made[2]["result_id"]})
        return agent.Outcome("completed", "", "", "", 1, 1, {}, saved=box.saved)

    monkeypatch.setattr(Toolbox, "_compute", once_broken)
    monkeypatch.setattr(agent, "run_harness", model)
    test = harness.tests[0]
    made = await trial.run_trial(None, tmp_path / "t", "run", harness, root, test)
    assert made["status"] == "passed", made
    calls = batch._good_calls(made["calls"])
    done = await batch._replay(tmp_path / "b", "run", batch.Target(1, harness, root), test, calls)
    assert len(calls) == 3 and done["status"] == "passed", done
