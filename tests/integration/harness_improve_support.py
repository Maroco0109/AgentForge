"""A scripted model for new versions, and helpers to give a harness a history."""

import json
import uuid
from datetime import datetime

from sqlalchemy import select

from backend.harness.bundle import HarnessTest
from backend.shared.models import HarnessChat, HarnessEvent, HarnessVersion
from tests.unit.harness_fixtures import SUM_TOOL, sample


MONDAYS = ("2026-12-07", "2026-12-14", "2026-12-21")
WEEKLY = {"days": ["mon"], "time": "09:00"}


def base_test(number, amount, author="model"):
    return HarnessTest(
        id=f"{author[0]}-{number}",
        name=f"기존 {number}",
        author=author,
        request="모두 집계해 줘",
        files=[{"name": "a.csv", "content": f"거래처,상태,금액\n가나,정상,{amount}\n"}],
        expected={"totals": [["가나", amount]], "missing": []},
        confirmed_by_user=author == "user",
    )


def approved_sample(**changes):
    tests = [base_test(i, i * 100) for i in (1, 2, 3)] + [base_test(4, 440, "user")]
    return sample(tests=tests, assumptions=["금액은 원 단위다."], **changes)


def proposal(**changes):
    return {
        "kind": "skill",
        "name": "weekly_sum",
        "title": "주간 집계",
        "description": "보류 건도 빼고 합산한다.",
        "rules": ["보류 건도 뺀다."],
        "request": "주간 집계해 줘",
        "user_words": "",
        "evidence": [0, 1, 2],
    } | changes


SCHEDULE = proposal(kind="schedule", name="monday", title="월요일 집계", schedule=WEEKLY, rules=[])
AFTER = proposal(kind="after_run", name="again", title="이어서 집계", rules=[])

SCRIPT = """
import json, pathlib, time
HERE = pathlib.Path(__file__).parent
PROPOSALS, CODE = json.loads({data!r})
def note(kind, text):
    with open(HERE / (kind + ".log"), "a") as f: f.write(text + "\\n=====\\n")
def count(kind):
    p = HERE / (kind + ".log"); return p.read_text().count("=====") if p.exists() else 0
def work(prompt, system, call):
    weekly = "주간" in prompt
    if weekly and "weekly_sum:" in system: call("read_skill", {{"name": "weekly_sum"}})
    rid = call("sum_invoices", {{"exclude": ["취소", "보류"] if weekly else ["취소"]}})
    if "result_id" not in rid: return "실패"
    call("save_result", {{"result_id": rid["result_id"], "filename": "r.json"}})
    return "저장했습니다."
def cases(prompt, schema):
    made = []
    for key in schema["properties"]["tests"]["items"]["properties"]["covers"]["enum"]:
        for i in range(2 if key.startswith("skill") else 1):
            made.append(case(key, i))
    return {{"tests": made}}
def case(key, i, total=None):
    text = f"거래처,상태,금액\\n가나,정상,{{50 + i}}\\n다라,보류,7{{count('tests')}}\\n"
    return {{"name": key + str(i), "covers": key, "request": "주간 집계", "calculation": "SECRET",
            "files": [{{"name": "a.csv", "encoding": "utf-8", "content": text}}],
            "expected": [{{"table": "totals", "rows": [["가나", total or 50 + i]]}},
                         {{"table": "missing", "rows": []}}]}}
SKILL = {{"name": "weekly_sum", "description": "주간 집계 요청", "body": "보류도 뺀다"}}
def addition(n, prompt, schema): return {{"skills": [SKILL], "tools": [], "assumptions": ["보류도 뺀다."]}}
def proposals(n, prompt, schema): return {{"message": "", "proposals": PROPOSALS}}
def tests(n, prompt, schema): return cases(prompt, schema)
HOOKS = {{"addition": addition, "proposals": proposals, "tests": tests, "repair": None}}
def behave(prompt, system, schema, call, resume):
    if schema is None:
        note("work", prompt); note("system", system)
        return work(prompt, system, call)
    keys = schema["properties"]
    kind = next(k for k, mark in (("proposals", "proposals"), ("tests", "tests"),
                                  ("repair", "reason"), ("addition", "skills")) if mark in keys)
    n = count(kind); note(kind, prompt)
    return HOOKS[kind](n, prompt, schema)
"""


def script(extra="", proposals=None):
    items = [proposal(), SCHEDULE] if proposals is None else proposals
    return SCRIPT.format(data=json.dumps([items, SUM_TOOL])) + extra


async def past(world, version_id, requests):
    """Record finished requests of the past. Times are Seoul wall-clock times on a UTC database."""
    async with world.service.sessions() as db:
        for when, text in requests:
            chat = HarnessChat(
                user_id=world.owner.id, mode="work", title="t", version_id=version_id, state={}
            )
            db.add(chat)
            await db.flush()
            at = datetime.fromisoformat(f"{when}T00:05:00")  # 09:05 in Seoul
            for kind, data in (
                ("user_message", {"text": text}),
                ("tool_started", {"tool": "sum_invoices", "arguments": {"exclude": ["취소"]}}),
                ("file_saved", {"filename": "r.json", "result_id": "r_0", "path": "/x"}),
            ):
                db.add(HarnessEvent(chat_id=chat.id, kind=kind, data=data, created_at=at))
        await db.commit()


async def harness_of(world, version_id) -> str:
    async with world.service.sessions() as db:
        return str((await db.get(HarnessVersion, uuid.UUID(str(version_id)))).harness_id)


async def improve(world, version_id, text=""):
    """Press the button and return the chat with its first events."""
    path = f"/harnesses/{await harness_of(world, version_id)}/improve"
    chat = (await world.call("POST", path, 201, json={"text": text})).json()["id"]
    return chat, await world.settle(chat)


async def build_view(world, chat):
    return (await world.call("GET", f"/chats/{chat}/build", 200)).json()


async def choose(world, chat, *kinds):
    """Pick proposals by kind and wait for the tested draft."""
    items = (await build_view(world, chat))["proposals"]
    chosen = [p["id"] for p in items if not kinds or p["kind"] in kinds]
    start = await world.last_id(chat)
    await world.call("POST", f"/chats/{chat}/build/proposals", 202, json={"chosen": chosen})
    return await world.settle(chat, start)


async def approve(world, chat):
    for item in (await build_view(world, chat))["assumptions"]:
        body = {"text": item["text"], "confirmed": True}
        await world.call("PUT", f"/chats/{chat}/build/assumptions", 200, json=body)
    return (await world.call("POST", f"/chats/{chat}/build/approve", 200)).json()


async def chats_of_hook(world):
    async with world.service.sessions() as db:
        chats = (await db.scalars(select(HarnessChat).order_by(HarnessChat.created_at))).all()
    return [c for c in chats if c.state.get("hook")]


