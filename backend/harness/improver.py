"""Make a new version of an approved harness by adding repeated work as skills and hooks."""

import asyncio
import re
import uuid
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from backend.shared.config import settings

from . import bundle, prompts
from .builder import Builder, _explain, _model_test, _telling, enough_tests
from .bundle import Harness, HarnessTest, Hook
from .history import Request
from .schedule import Schedule, date_text, today

MIN_REPEATS = 2
TESTS_PER = {"skill": 2, "hook": 1}
NOTHING_FOUND = (
    "두 번 이상 반복된 업무를 찾지 못했습니다. 추가하고 싶은 업무가 있으면 직접 적어 주세요. "
    "예: 매주 월요일 9시에 거래처별로 합산해 줘."
)
# Asking for "repeated work" names no work, so it cannot stand in for a history.
GENERIC = re.compile(
    r"((반복|추가|찾|넣|만들|만드|스킬|훅|실행|돌리|돌려|있|싶|부탁|원하|알려|보여)\S*"
    r"|(업무|작업)(?!일지|보고)\S*|자동(?!차)\S*|제안(?!서)\S*"
    r"|(일|것|거|걸|게)(을|를|이|은|도|들|들을|들이)?|해(서|줘|요|주세요|줄래|줄래요|주면|주라)?"
    r"|하(는|고|던|면)|줘|줘요|줄래|줄래요|줄|수|주세요|주실래요|주면|좀|이|그|이런|그런|내|제|내가|제가"
    r"|중|중에|자주|계속|매번|혹시|다|모두|전부)[.,!?~]*"
)


def spec_of(harness: Harness) -> dict:
    keys = {"title", "summary", "inputs", "rules", "assumptions", "outputs"}
    return harness.model_dump(include=keys)


def key_of(item: dict) -> str:
    return f"{'skill' if item['kind'] == 'skill' else 'hook'}:{item['name']}"


class Improver(Builder):
    """A build chat that starts from an approved version instead of an empty page.

    Existing instructions, rules, tables, tools and tests come from that version. The model only
    writes skills and new tools, so nothing the user approved before can change unnoticed.
    """

    def __init__(self, service, chat, run, base: Harness):
        super().__init__(service, chat, run)
        self.base_version = base

    # --- 1. find repeated work ---------------------------------------------

    async def propose(self, dialogue: str, said: list[str], history: list[Request]) -> None:
        """List repeated work with its dates. Nothing is added until the user chooses.

        What is on the list or in the current draft stays, so a small change loses nothing. Only
        the message just sent can change it.
        """
        await self.step(f"지난 요청 {len(history)}건에서 반복되는 업무를 찾고 있습니다.")
        base = self.base_version
        drafted = self.state.get("chosen", []) if self.before else []
        listed = self.state["proposals"] if self.state.get("phase") == "proposals" else drafted
        now = {key_of(i): i for i in listed}
        existing = {f"skill:{s.name}" for s in base.skills} | {f"hook:{h.id}" for h in base.hooks}
        parts = [
            prompts.spec_text(spec_of(base)),
            "# 이미 있는 스킬과 자동 실행\n"
            + prompts.as_json(
                [s.model_dump(include={"name", "description"}) for s in base.skills]
                + [h.model_dump(mode="json", exclude_none=True) for h in base.hooks]
            ),
            "# 지금 목록에 있는 것\n" + prompts.as_json([_shown(i) for i in listed]),
            "# 업무 이력\n" + prompts.as_json([r.show(n) for n, r in enumerate(history)]),
            f"# 대화\n{dialogue or '사용자가 반복 업무 추가 버튼을 눌렀다.'}",
            f"# 오늘\n{date_text(today())}",
        ]
        prompt, problem = "\n\n".join(parts), ""
        for left in (2, 1, 0):
            answer = await self.think(prompts.HISTORIAN, prompt + problem, prompts.PROPOSALS)
            items, errors, unasked = [], [], []
            for raw in answer["proposals"]:
                try:
                    item = _proposal(raw, history, said)
                    if item is None or _shown(item) == _shown(now.get(key_of(item), {})):
                        continue
                    if key_of(item) in now and not _quoted(raw["user_words"], said[-1:]):
                        unasked.append(key_of(item))
                        continue
                    if key_of(item) in existing:
                        if not item["asked"]:
                            unasked.append(key_of(item))
                            continue
                        item["replaces"] = [t.name for t in base.tests if t.covers == key_of(item)]
                    items.append(item)
                except (ValidationError, ValueError) as exc:
                    errors.append(f"{raw.get('name')}: {_explain(exc)}")
            keys = [key_of(i) for i in items]
            errors += [f"{k}: 같은 이름을 두 번 썼다" for k in set(keys) if keys.count(k) > 1]
            if left:  # after the last try, such a change is just left out
                errors += [
                    f"{k}: 이미 있는 이름이다. 사용자가 마지막 메시지에서 바꿔 달라고 했으면 "
                    "그 말을 user_words에 그대로 옮기고, 아니면 제안에서 뺀다"
                    for k in unasked
                ]
            if not errors:
                break
            problem = "\n\n# 이전 답의 문제\n" + "\n".join(errors) + "\n고쳐서 전체를 다시 낸다."
        else:
            raise bundle.HarnessError("반복 업무를 정리하지 못했습니다. 다시 요청해 주세요.")
        in_draft = {key_of(i) for i in drafted}
        for item in items:
            # New ids each time, so a choice made on an older list can never mean something else.
            known = key_of(item) in in_draft
            item |= {"id": uuid.uuid4().hex[:8], "in_draft": known, "changed": known}
        message = answer["message"].strip()
        if items or not self.state.get("proposals"):
            kept = [i | {"in_draft": k in in_draft} for k, i in now.items() if k not in keys]
            await self.save(phase="proposals", proposals=kept + items, tested_hash=None)
        elif not message:
            message = "새로 더할 것이 없어 그대로 두었습니다."
        await self.run.emit(
            "proposals_ready",
            {
                "titles": [i["title"] for i in items],
                "message": message or ("" if items else NOTHING_FOUND),
            },
        )

    # --- 2. add what the user chose ----------------------------------------

    async def add(self, chosen: list[str]) -> None:
        """Build a draft from the approved version plus the chosen proposals, and test all of it."""
        items = [p for p in self.state.get("proposals", []) if p["id"] in chosen]
        if not items or len(items) != len(set(chosen)):
            raise bundle.HarnessError("추가할 항목을 찾을 수 없습니다. 다시 골라 주세요.")
        base = self.base_version
        confirmed = {a["text"] for a in self.state.get("assumptions", []) if a["confirmed"]}
        kept, fresh = self.carry_over(items)
        await self.save(
            phase="building",
            chosen=[{k: v for k, v in i.items() if k != "changed"} for i in items],
            results={},
            tested_hash=None,
            needs_fresh=False,
            doubts={},
            changes="",
            assumptions=[{"text": a, "confirmed": True} for a in base.assumptions],
        )
        await self.step("고른 업무와 그 테스트를 따로 만들고 있습니다.")
        async with asyncio.TaskGroup() as group:
            draft = group.create_task(self.write_parts(items))
            cases = group.create_task(self.item_tests(fresh))
        harness, tests = draft.result(), cases.result()
        known = {a["text"] for a in self.state["assumptions"]}
        self.state["assumptions"] += [
            {"text": a, "confirmed": a in confirmed} for a in harness.assumptions if a not in known
        ]
        harness.tests = kept + tests
        if not enough_tests(harness.tests):
            # Fewer items now, so tests that the user removed earlier are needed again.
            ids, keys = {t.id for t in kept}, {key_of(i) for i in items}
            lost = [t for t in base.tests if t.id not in ids and t.covers not in keys]
            back = [t for t in lost if t.author == "model"]
            harness.tests = back + harness.tests
            if back:
                await self.step(
                    f"테스트가 모자라 뺐던 이전 버전의 테스트 {len(back)}건을 되돌렸습니다."
                )
        await self.test_and_repair(harness, [t.id for t in harness.tests])

    def carry_over(self, items: list[dict]) -> tuple[list[HarnessTest], list[dict]]:
        """Tests that still count for these items, and the items that need new tests."""
        chosen = {key_of(i): i for i in items}
        if self.before is None:
            return [t for t in self.base_version.tests if t.covers not in chosen], items
        earlier = {key_of(i): i for i in self.state.get("chosen", [])}
        same = {k for k, i in chosen.items() if _shown(earlier.get(k, {})) == _shown(i)}
        base_ids, kept = {t.id for t in self.base_version.tests}, []
        for test in self.before.tests:
            if test.author == "user" or test.id in base_ids:
                # With the answers the user corrected, and without the tests the user removed.
                if test.covers not in chosen or test.covers in same:
                    kept.append(test)
            elif test.covers in same:
                # Also one that failed. Only a right result or a corrected answer settles it.
                kept.append(test)
        # A change that is not chosen any more gives back the tests it had replaced.
        given_up = earlier.keys() - chosen.keys()
        kept += [t for t in self.base_version.tests if t.covers in given_up]
        fresh = [
            i
            for k, i in chosen.items()
            if _telling([t for t in kept if t.covers == k]) < TESTS_PER[k.split(":")[0]]
        ]
        return kept, fresh

    async def write_parts(self, items: list[dict]) -> Harness:
        if not any(i["kind"] == "skill" for i in items):
            try:
                return self.compose({}, {"skills": [], "tools": [], "assumptions": []})
            except (ValidationError, ValueError) as exc:
                raise bundle.HarnessError(f"더할 수 없습니다: {_explain(exc)[:500]}") from exc
        prompt = "\n\n".join([*self.context(items), "위 스킬을 만든다."])
        made = await self.assemble({}, prompts.IMPROVER, prompt, prompts.ADDITION)
        assert isinstance(made, Harness)
        return made

    def context(self, items: list[dict]) -> list[str]:
        skills = [_shown(i) for i in items if i["kind"] == "skill"]
        return [
            prompts.spec_text(spec_of(self.base_version)),
            prompts.parts_text(self.base_version),
            "# 더할 스킬\n" + prompts.as_json(skills),
        ]

    def compose(self, spec: dict, answer: dict) -> Harness:
        """The approved version plus the additions. Existing parts are copied, never rewritten."""
        base, items = self.base_version, self.state["chosen"]
        wanted = [i["name"] for i in items if i["kind"] == "skill"]
        made = {s["name"]: s for s in answer.get("skills") or []}
        if set(made) != set(wanted):
            raise ValueError(f"스킬은 정확히 이것이어야 한다: {', '.join(wanted) or '없음'}")
        tools = answer.get("tools") or []
        if taken := {t.name for t in base.tools} & {t["name"] for t in tools}:
            raise ValueError(f"기존 도구는 바꿀 수 없다. 새 이름을 쓴다: {', '.join(taken)}")
        hooks = {h.id: h for h in base.hooks} | {
            i["name"]: _hook(i) for i in items if i["kind"] != "skill"
        }
        skills = {s.name: s.model_dump() for s in base.skills} | made
        confirmed = [a["text"] for a in self.state["assumptions"]]
        added = [a for a in answer.get("assumptions", []) if a.strip()]
        data = base.model_dump(exclude={"tests"}) | {
            "model": settings.HARNESS_MODEL,
            "assumptions": list(dict.fromkeys(confirmed + added)),
            "tools": [t.model_dump() for t in base.tools]
            + [{k: t[k] for k in ("name", "description", "parameters", "code")} for t in tools],
            "skills": list(skills.values()),
            "hooks": [h.model_dump() for h in hooks.values()],
        }
        harness = Harness.model_validate(data)
        errors = [f"{t['name']}: {e}" for t in tools for e in bundle.check_tool_code(t["code"])]
        if errors:
            raise ValueError("; ".join(errors))
        return harness

    async def item_tests(self, items: list[dict], known: str = "") -> list[HarnessTest]:
        """A separate call writes the tests from the chosen items, without seeing skills or code."""
        if not items:
            return []
        base = self.base_version
        by_key = {key_of(i): i for i in items}
        need = {k: TESTS_PER[k.split(":")[0]] for k in by_key}
        shown = ("title", "description", "rules", "request")
        # An example of the user may hold real data, so only invented files are shown.
        example = next((t for t in base.tests if t.files and t.author == "model"), None)
        parts = [
            prompts.spec_text(spec_of(base)),
            "# 확인할 항목\n"
            + prompts.as_json(
                [{"key": k, "tests": need[k]} | {f: i[f] for f in shown} for k, i in by_key.items()]
            ),
            f"# 오늘 날짜\n{date_text(today())}\n요청의 날짜는 이 날을 기준으로 한다.",
        ]
        if example:
            files = [f.model_dump() for f in example.files]
            parts.append("# 입력 파일 형식의 예 (내용은 새로 만든다)\n" + prompts.as_json(files))
        prompt, problem = "\n\n".join([*parts, known]), ""
        total = sum(need.values())
        schema = prompts.addition_tests_schema(list(by_key), total, total + 2)
        for _ in range(3):
            answer = await self.think(prompts.ADDITION_TESTER, prompt + problem, schema)
            tests, errors = [], []
            for raw in answer["tests"]:
                try:
                    test = _model_test(raw, base.outputs)
                    test.covers = raw["covers"]
                    if raw["covers"].startswith("hook:"):
                        # Exactly what will be sent when nobody is there to answer a question.
                        test.request = by_key[raw["covers"]]["request"]
                    tests.append(test)
                except (ValidationError, ValueError) as exc:
                    errors.append(f"{raw.get('name')}: {_explain(exc)}")
            for key, count in need.items():
                if (usable := _telling([t for t in tests if t.covers == key])) < count:
                    errors.append(
                        f"{key}: 행이 있는 정답을 가진 테스트가 {count}개 필요하지만 {usable}개다."
                    )
            if not errors:
                return tests
            problem = "\n\n# 이전 답의 문제\n" + "\n".join(errors) + "\n모든 테스트를 다시 낸다."
        raise bundle.HarnessError("추가한 업무를 확인할 테스트를 만들지 못했습니다.")

    # --- 3. what differs from a first build --------------------------------

    def compare_with(self, harness: Harness) -> Harness:
        return self.base_version

    def removable(self, test: HarnessTest) -> bool:
        """A test of the approved version may go too, but only when the user says so."""
        return test.author == "user" or test.id in {t.id for t in self.base_version.tests}

    async def fresh_tests(self, known: str) -> list[HarnessTest]:
        skills = [i for i in self.state["chosen"] if i["kind"] == "skill"]
        return await self.item_tests(skills, known)

    async def repair(self, harness: Harness, failed: list[HarnessTest]) -> Harness | str:
        items = self.state["chosen"]
        if not any(i["kind"] == "skill" for i in items):
            return (
                "더한 것이 자동 실행뿐이라 고칠 스킬이나 도구가 없습니다. "
                "요청 문장을 바꾸려면 채팅으로 알려 주세요."
            )
        old = {t.name for t in self.base_version.tools}
        now: dict[str, Any] = {
            "skills": [
                s.model_dump() for s in harness.skills if s.name in {i["name"] for i in items}
            ],
            "tools": [t.model_dump() for t in harness.tools if t.name not in old],
        }
        prompt = "\n\n".join(
            [
                *self.context(items),
                "# 지금 만든 것\n" + prompts.as_json(now),
                self.failed_runs(failed),
            ]
        )
        return await self.assemble({}, prompts.ADDITION_FIXER, prompt, prompts.ADDITION_REPAIR)


def _shown(item: dict) -> dict:
    keys = ("kind", "name", "title", "description", "rules", "request", "when")
    return {k: item[k] for k in keys if k in item}


def _quoted(words: str, said: list[str]) -> str:
    """The user's own words about this work, or nothing when the user never wrote them."""
    words = " ".join(words.split()).strip("\"'“”‘’ ")
    if all(GENERIC.fullmatch(w) for w in words.split()):
        return ""
    return words if len(words) > 3 and any(words in " ".join(s.split()) for s in said) else ""


def _hook(item: dict) -> Hook:
    fields = {k: item[k] for k in ("kind", "title", "request")}
    return Hook(id=item["name"], schedule=item.get("schedule"), **fields)


def _proposal(raw: dict, history: list[Request], said: list[str]) -> dict | None:
    """Check one proposal. The dates come from the log, never from the model's own words."""
    asked = _quoted(raw["user_words"], said)
    numbers = sorted({n for n in raw["evidence"] if 0 <= n < len(history)})
    if not asked and len(numbers) < MIN_REPEATS:
        return None
    item = {k: raw[k] for k in ("kind", "name", "title", "description", "request")}
    item["rules"] = [r for r in raw["rules"] if r.strip()]
    if raw["kind"] == "skill":
        bundle.Skill(name=raw["name"], description=raw["description"], body="-")
        if not raw["request"].strip():
            raise ValueError("request가 비어 있다")
    else:
        if raw["kind"] == "schedule":
            schedule = Schedule.model_validate(raw.get("schedule") or {})
            item["schedule"] = schedule.model_dump()
        hook = _hook(item)
        item["when"] = hook.when()
    if raw["kind"] == "schedule" and not asked:
        zone = ZoneInfo(schedule.timezone)
        days = {history[n].at.astimezone(zone).date() for n in numbers}
        if len(days) < MIN_REPEATS:
            return None
        if not all(schedule.matches(d) for d in days):
            raise ValueError(
                "근거로 든 날짜의 요일이 예약과 맞지 않는다. 맞는 것만 근거로 들거나 제안에서 뺀다"
            )
    item["asked"] = asked
    item["evidence"] = [
        {"date": date_text(history[n].at.date()), "request": history[n].text[:200]} for n in numbers
    ]
    return item
