"""Build chats through the real API with a scripted model: tests, repair and what it may see."""

import json

import pytest

from backend.harness import bundle, sandbox
from tests.unit.harness_fixtures import SUM_TOOL, sample

from .harness_support import docker_image, pick, world  # noqa: F401

SPEC = {
    "name": "Invoice Sum!",
    "title": "거래명세서 집계",
    "summary": "거래처별로 합산한다.",
    "inputs": "거래처, 상태, 금액",
    "rules": ["취소 건은 뺀다."],
    "assumptions": ["금액은 원 단위다."],
    "outputs": [o.model_dump() for o in sample().outputs],
}
TOOL = sample().tools[0].model_dump()
BAD = SUM_TOOL.replace("+ int(", "+ 1 + int(")


def case(name, amount, expected=None):
    return {
        "name": name,
        "request": "모두 집계해 줘",
        "files": [
            {"name": "a.csv", "encoding": "cp949", "content": f"거래처,상태,금액\n가나,정상,{amount}\n"}
        ],
        "calculation": "SECRET-CALCULATION",
        "expected": [
            {"table": "totals", "rows": [["가나", expected or amount]]},
            {"table": "missing", "rows": []},
        ],
        # Claims that must be ignored.
        "author": "user",
        "status": "passed",
    }


# The script decides by the schema which kind of call it is answering.
SCRIPT = """
import json, pathlib
HERE = pathlib.Path(__file__).parent
SPEC, TOOL, GOOD, BAD, CASES, FRESH = json.loads({data!r})
def note(kind, text):
    with open(HERE / (kind + ".log"), "a") as f: f.write(text + "\\n=====\\n")
def count(kind):
    p = HERE / (kind + ".log"); return p.read_text().count("=====") if p.exists() else 0
def behave(prompt, system, schema, call, resume):
    if schema is None:
        rid = call("sum_invoices", {{"exclude": ["취소"]}})
        if "result_id" not in rid: return "실패"
        call("save_result", {{"result_id": rid["result_id"], "filename": "r.json"}})
        return "모든 테스트를 통과했습니다."
    keys = schema["properties"]
    kind = "analysis" if "decision" in keys else "tests" if "tests" in keys else (
        "repair" if "reason" in keys else "draft")
    n = count(kind); note(kind, prompt)
    return HOOKS[kind](n, prompt)
def draft(n, prompt): return {{"instructions": "집계", "tools": [TOOL | {{"code": GOOD}}]}}
def tests(n, prompt): return {{"tests": CASES if n == 0 else FRESH}}
HOOKS = {{"analysis": lambda n, p: {{"decision": "build", "questions": [], "spec": SPEC}},
         "draft": draft, "tests": tests, "repair": None}}
"""


def script(extra="", cases=None, fresh=None):
    cases = cases or [case(f"t{i}", 100 * i) for i in (1, 2, 3)]
    fresh = fresh or [case("new1", 7), case("new2", 8)]
    return SCRIPT.format(data=json.dumps([SPEC, TOOL, SUM_TOOL, BAD, cases, fresh])) + extra


async def state(world, chat):  # noqa: F811
    import uuid

    return (await world.service.chat(uuid.UUID(chat), world.owner.id)).state


async def test_build_asks_then_delivers_a_tested_harness(world):  # noqa: F811
    world.behave(
        script(
            'ASK = {"decision": "ask", "questions": ["단위는 원인가요?"]}\n'
            'HOOKS["analysis"] = lambda n, p: ASK if n == 0 else '
            '{"decision": "build", "questions": [], "spec": SPEC}\n'
        )
    )
    chat = await world.chat("build")
    events = await world.say(chat, "집계 에이전트를 만들어 줘")
    assert pick(events, "build_questions") == [{"questions": ["단위는 원인가요?"]}]
    events = await world.say(chat, "네, 원입니다")
    prompt = (world.tmp / "bin/analysis.log").read_text().split("=====")[1]
    assert "단위는 원인가요?" in prompt and "네, 원입니다" in prompt
    assert "업체명" in prompt and "A상사" not in prompt, "files are previewed with values hidden"
    assert pick(events, "build_ready")[0]["passed"] == 3
    now = await state(world, chat)
    assert now["phase"] == "review"
    assert (await world.call("GET", f"/chats/{chat}")).json()["title"] == "거래명세서 집계"
    root = bundle.home() / "drafts" / chat
    assert bundle.content_hash(root) == now["tested_hash"]
    harness = bundle.load(root)
    assert harness.name == "invoice-sum" and harness.model == "claude-opus-5-6"
    assert {t.author for t in harness.tests} == {"model"}, "a claimed author is dropped"
    assert not list((bundle.home() / "chats" / chat / "tests").iterdir())


async def test_repair_never_sees_expected_answers_and_is_checked_on_new_data(world):  # noqa: F811
    world.behave(
        script(
            'HOOKS["draft"] = lambda n, p: {"instructions": "집계", "tools": [TOOL | {"code": BAD}]}\n'
            'HOOKS["repair"] = lambda n, p: {"current_result_is_right": False, "reason": "", '
            '"instructions": "집계", "tools": [TOOL | {"code": GOOD}]}\n',
            cases=[case("t1", 4110), case("t2", 5220), case("t3", 6330)],
        )
    )
    chat = await world.chat("build", folder=False)
    events = await world.say(chat, "만들어 줘")
    ready = pick(events, "build_ready")[0]
    assert (ready["passed"], ready["total"], ready["repairs"]) == (5, 5, 1), pick(events, "build_test")
    prompt = (world.tmp / "bin/repair.log").read_text()
    assert "4111" in prompt, "the actual result is shown"
    assert "expected" not in prompt and "SECRET-CALCULATION" not in prompt
    assert not any(str(n) in prompt.replace(f"가나,정상,{n}", "") for n in (4110, 5220, 6330))
    first, second = (world.tmp / "bin/tests.log").read_text().split("=====")[:2]
    assert "sum_invoices" not in first + second, "the tester never sees the tool"


async def test_overfitted_repair_is_caught_and_repairs_are_limited(world):  # noqa: F811
    world.behave(
        script(
            'HOOKS["draft"] = lambda n, p: {"instructions": "집계", "tools": [TOOL | {"code": BAD}]}\n'
            "FIT = \"import sys, os\\nraw = open('/in/a.csv', encoding='cp949').read()\\n"
            "known = {'100': 100, '200': 200, '300': 300}\\n"
            "import json\\nv = raw.strip().split(',')[-1]\\n"
            "print(json.dumps({'totals': [['가나', known.get(v, 0)]], 'missing': []}))\"\n"
            'HOOKS["repair"] = lambda n, p: {"current_result_is_right": False, "reason": "", '
            '"instructions": "집계", "tools": [TOOL | {"code": FIT}]}\n'
        )
    )
    chat = await world.chat("build", folder=False)
    ready = pick(await world.say(chat, "만들어 줘"), "build_ready")[0]
    assert ready["repairs"] == 3 and not ready["ready"]
    assert (ready["passed"], ready["total"]) == (3, 5)
    assert (await state(world, chat))["phase"] == "attention"


async def test_wrong_expected_answer_is_not_changed_automatically(world):  # noqa: F811
    world.behave(
        script(
            'HOOKS["repair"] = lambda n, p: {"current_result_is_right": True, "reason": "규칙대로입니다"}\n',
            cases=[case("t1", 100), case("t2", 200), case("t3", 300, expected=999)],
        )
    )
    chat = await world.chat("build", folder=False)
    events = await world.say(chat, "만들어 줘")
    assert not pick(events, "build_ready")[0]["ready"]
    assert any("규칙대로입니다" in e["text"] for e in pick(events, "build_step"))
    expected = [t.expected["totals"] for t in bundle.load(bundle.home() / "drafts" / chat).tests]
    assert [["가나", 999]] in expected
    assert len((await state(world, chat))["doubts"]) == 1, "the user is asked about that answer"


async def test_unusable_code_is_sent_back_before_it_runs(world):  # noqa: F811
    world.behave(
        script(
            'HOOKS["draft"] = lambda n, p: {"instructions": "집계", "tools": '
            '[TOOL | {"code": "import pandas" if n == 0 else GOOD}]}\n'
        )
    )
    chat = await world.chat("build", folder=False)
    assert pick(await world.say(chat, "만들어 줘"), "build_ready")[0]["ready"]
    assert "pandas" in (world.tmp / "bin/draft.log").read_text().split("=====")[1]


@pytest.mark.parametrize("reply", ["묻지 않고 저장도 하지 않음", None])
async def test_no_saved_result_never_counts_as_passed(world, reply):  # noqa: F811
    world.behave(
        script(
            "old = behave\n"
            "def behave(prompt, system, schema, call, resume):\n"
            "    if schema is not None: return old(prompt, system, schema, call, resume)\n"
            f"    if {reply!r} is None: call('ask_user', {{'question': '기간은요?'}})\n"
            "    return '테스트 통과, 저장 완료'\n"
            'HOOKS["repair"] = lambda n, p: {"current_result_is_right": True, "reason": "x"}\n'
        )
    )
    chat = await world.chat("build", folder=False)
    ready = pick(await world.say(chat, "만들어 줘"), "build_ready")[0]
    assert ready["passed"] == 0 and not ready["ready"]
    statuses = {r["status"] for r in (await state(world, chat))["results"].values()}
    assert statuses == ({"question"} if reply is None else {"failed"})


async def test_cancelled_build_leaves_no_testable_draft(world):  # noqa: F811
    import asyncio

    world.behave(script('import time\nHOOKS["draft"] = lambda n, p: time.sleep(60)\n'))
    chat = await world.chat("build", folder=False)
    await world.call("POST", f"/chats/{chat}/messages", 202, json={"text": "만들어 줘"})
    for _ in range(100):
        await asyncio.sleep(0.05)
        if (await state(world, chat)).get("phase") == "building":
            break
    await world.call("POST", f"/chats/{chat}/cancel", 200)
    now = await state(world, chat)
    assert now["phase"] == "stopped" and now["tested_hash"] is None


FIT = (
    "FIT = \"import sys, json\\nv = open('/in/a.csv', encoding='cp949').read().strip().split(',')[-1]\\n"
    "known = {'100': 100, '200': 200, '300': 300}\\n"
    "print(json.dumps({'totals': [['가나', known.get(v, 0)]], 'missing': []}))\"\n"
    'HOOKS["draft"] = lambda n, p: {"instructions": "집계", "tools": [TOOL | {"code": BAD}]}\n'
)
REPAIRED = '{"current_result_is_right": False, "reason": "", "instructions": "집계", "tools": [TOOL | {"code": FIT}]}'


async def test_correcting_an_answer_does_not_skip_the_check_on_new_inputs(world):  # noqa: F811
    world.behave(
        script(
            FIT + f'HOOKS["repair"] = lambda n, p: {REPAIRED} if n == 0 else '
            '{"current_result_is_right": True, "reason": "맞습니다"}\n',
            cases=[case("t1", 100), case("t2", 200), case("t3", 300, expected=999)],
        )
    )
    chat = await world.chat("build", folder=False)
    await world.say(chat, "만들어 줘")
    seen = (await world.call("GET", f"/chats/{chat}/build", 200)).json()
    wrong = next(t for t in seen["tests"] if t["status"] != "passed")
    assert "맞습니다" in wrong["doubt"] and "known" in seen["changes"]
    start = await world.last_id(chat)
    body = {"expected": {"totals": [["가나", 300]], "missing": []}}
    await world.call("PUT", f"/chats/{chat}/build/tests/{wrong['id']}/answer", 202, json=body)
    ready = pick(await world.settle(chat, start), "build_ready")[0]
    assert (ready["passed"], ready["total"], ready["ready"]) == (3, 5, False)


async def test_only_the_files_really_saved_count(world):  # noqa: F811
    world.behave(
        script(
            "old = behave\n"
            "def behave(prompt, system, schema, call, resume):\n"
            "    if schema is not None: return old(prompt, system, schema, call, resume)\n"
            "    for name, skip in (('r0.json', ['정상']), ('r1.json', ['취소'])):\n"
            "        rid = call('sum_invoices', {'exclude': skip})['result_id']\n"
            "        call('save_result', {'result_id': rid, 'filename': name})\n"
            "    return '완료'\n"
            'HOOKS["repair"] = lambda n, p: {"current_result_is_right": True, "reason": "x"}\n'
        )
    )
    chat = await world.chat("build", folder=False)
    ready = pick(await world.say(chat, "만들어 줘"), "build_ready")[0]
    assert ready["passed"] == 0, "a wrong file that was saved first stays wrong"


async def test_question_after_saving_is_not_a_pass(world):  # noqa: F811
    world.behave(
        script(
            "old = behave\n"
            "def behave(prompt, system, schema, call, resume):\n"
            "    reply = old(prompt, system, schema, call, resume)\n"
            "    if schema is None: call('ask_user', {'question': '맞나요?'})\n"
            "    return reply\n"
            'HOOKS["repair"] = lambda n, p: {"current_result_is_right": True, "reason": "x"}\n'
        )
    )
    chat = await world.chat("build", folder=False)
    assert pick(await world.say(chat, "만들어 줘"), "build_ready")[0]["passed"] == 0


async def test_unusable_requirements_are_sent_back(world):  # noqa: F811
    world.behave(
        script(
            'WRONG = SPEC | {"outputs": [SPEC["outputs"][0] | {"name": "거래처별 합계"}]}\n'
            'HOOKS["analysis"] = lambda n, p: {"decision": "build", "questions": [], '
            '"spec": WRONG if n == 0 else SPEC}\n'
        )
    )
    chat = await world.chat("build", folder=False)
    assert pick(await world.say(chat, "만들어 줘"), "build_ready")[0]["ready"]
    assert "outputs" in world.log("analysis").split("=====")[1]


async def test_tests_without_rows_do_not_count(world):  # noqa: F811
    empty = [case(f"e{i}", i) | {"expected": []} for i in (1, 2, 3)]
    for item in empty:
        item["expected"] = [{"table": t, "rows": []} for t in ("totals", "missing")]
    same = [case(f"s{i}", 5) for i in range(3)]
    forgot = [case(f"f{i}", i) | {"expected": [{"table": "totals", "rows": [["가나", i]]}]} for i in (1, 2, 3)]
    good = [case(f"t{i}", i) for i in (1, 2, 3)]
    data = json.dumps([empty, same, forgot, good])
    world.behave(
        script(
            f"ROUNDS = json.loads({data!r})\n"
            'HOOKS["tests"] = lambda n, p: {"tests": ROUNDS[min(n % 3 if n < 3 else 3, 3)]}\n'
        )
    )
    chat = await world.chat("build", folder=False)
    events = await world.say(chat, "만들어 줘")
    assert pick(events, "run_failed") and not pick(events, "build_ready")
    assert world.log("tests").count("=====") == 3, "each set was sent back"
    ready = pick(await world.say(chat, "다시"), "build_ready")[0]
    assert ready["ready"] and "표가 빠졌다" not in world.log("tests").split("=====")[0]


async def test_failed_call_ends_the_other_call(world):  # noqa: F811
    import time

    world.behave(
        script(
            "import time, os\n"
            'HOOKS["draft"] = lambda n, p: (note("pid", str(os.getpid())), time.sleep(60))\n'
            'HOOKS["tests"] = lambda n, p: (time.sleep(1), os._exit(3))\n'
        )
    )
    chat = await world.chat("build", folder=False)
    started = time.monotonic()
    assert pick(await world.say(chat, "만들어 줘"), "run_failed")
    assert time.monotonic() - started < 30
    import os

    for pid in world.log("pid").replace("=====", "").split():
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid), 0)


def break_previews(world, monkeypatch, stalls=(), fails=(), limit=None):  # noqa: F811
    """Make the given preview calls (1 is the first) hang or fail in a real container.

    `limit` cuts off a call that hangs after so many seconds instead of the usual time.
    """
    real, asked = sandbox.run_json, []
    sleeper, broken = world.tmp / "sleeper.py", world.tmp / "broken.py"
    sleeper.write_text("import time\ntime.sleep(60)\n")
    broken.write_text("raise ValueError\n")

    async def run_json(run_id, mounts, script, payload, timeout):
        if script.name == "files.py":
            asked.append(payload["action"])
            if len(asked) in stalls:
                script = sleeper
                timeout = limit - sandbox.STARTUP_GRACE if limit else timeout
            elif len(asked) in fails:
                script = broken
        return await real(run_id, mounts, script, payload, timeout)

    monkeypatch.setattr(sandbox, "run_json", run_json)
    return asked


async def containers_of(events):
    run_id = events[-1]["run_id"]  # the first event is the user's message, which has none
    assert run_id
    label = f"label={sandbox.LABEL}={run_id}"
    return (await sandbox._docker("ps", "-aq", "--filter", label))[1].split()


@pytest.mark.parametrize(
    "stalls, asked, end",
    [
        ({1}, ["list", "list", "preview", "preview"], "run_finished"),
        ({2}, ["list", "preview", "preview", "preview"], "run_finished"),
        ({1, 2}, ["list", "list"], "run_failed"),
    ],
)
async def test_a_stalled_preview_is_asked_for_once_more(world, monkeypatch, caplog, stalls, asked, end):  # noqa: F811
    seen = break_previews(world, monkeypatch, stalls, limit=2)
    world.behave(script())
    events = await world.say(await world.chat("build"), "만들어 줘")
    assert pick(events, end) and seen == asked
    assert caplog.text.count("harness preview timed out") == 1
    assert await containers_of(events) == []


async def test_a_failed_preview_ends_the_others(world, monkeypatch):  # noqa: F811
    seen = break_previews(world, monkeypatch, stalls={3}, fails={2})
    world.behave(script())
    events = await world.say(await world.chat("build"), "만들어 줘")
    assert "ValueError" in pick(events, "run_failed")[0]["message"]
    # The other preview had plenty of time left, so it was ended together with the run.
    assert seen == ["list", "preview", "preview"] and await containers_of(events) == []
