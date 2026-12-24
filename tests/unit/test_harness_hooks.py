"""Schedules, hook formats and the rules for proposing repeated work."""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from backend.harness import bundle
from backend.harness.agent import system_prompt
from backend.harness.builder import blockers
from backend.harness.history import Request
from backend.harness.improver import _proposal
from backend.harness.schedule import Schedule, local
from backend.shared.config import settings

from .harness_fixtures import sample

WEEKLY = {"days": ["mon"], "time": "09:00"}


def at(text):
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


@pytest.mark.parametrize(
    ("fields", "after", "expected"),
    [
        # 09:00 in Seoul is midnight UTC. 2026-12-28 is a Monday.
        (WEEKLY, "2026-12-23T00:00", "2026-12-28T00:00"),
        (WEEKLY, "2026-12-28T00:00", "2027-01-04T00:00"),
        (WEEKLY, "2026-12-27T23:59:59", "2026-12-28T00:00"),
        ({"days": ["sun", "mon"], "time": "00:30"}, "2026-12-26T00:00", "2026-12-26T15:30"),
        ({"day_of_month": 31, "time": "10:00"}, "2027-02-01T00:00", "2027-02-28T01:00"),
        ({"day_of_month": 1, "time": "10:00"}, "2026-12-31T00:00", "2027-01-01T01:00"),
        # The clock in New York changes on 2027-03-14, the wall-clock time stays.
        ({"days": ["mon"], "time": "09:00", "timezone": "America/New_York"}, "2027-03-09T00:00", "2027-03-15T13:00"),
    ],
)
def test_next_run(fields, after, expected):
    assert Schedule(**fields).next_after(at(after)) == at(expected)


@pytest.mark.parametrize(
    "fields",
    [
        {"time": "09:00"},
        {"time": "09:00", "days": []},
        {"time": "9:00", "days": ["mon"]},
        {"time": "24:00", "days": ["mon"]},
        {"time": "09:00", "days": ["mon"], "day_of_month": 1},
        {"time": "09:00", "day_of_month": 32},
        {"time": "09:00", "days": ["mon"], "timezone": "Mars/Base"},
        {"time": "09:00", "days": ["mon"], "timezone": "../etc/passwd"},
    ],
)
def test_bad_schedules_are_refused(fields):
    with pytest.raises(ValidationError):
        Schedule(**fields)


def test_schedule_text_and_local_time():
    assert Schedule(**WEEKLY).text() == "매주 월요일 09:00 (Asia/Seoul)"
    assert Schedule(days=["wed", "mon"], time="08:30").text().startswith("매주 월·수요일")
    assert local(datetime(2026, 12, 27, 23, 0)).isoformat() == "2026-12-28T08:00:00+09:00"


def test_hook_kind_and_schedule_go_together():
    base = {"id": "weekly", "title": "t", "request": "r"}
    with pytest.raises(ValidationError):
        bundle.Hook(**base, kind="schedule")
    with pytest.raises(ValidationError):
        bundle.Hook(**base, kind="after_run", schedule=WEEKLY)
    with pytest.raises(ValidationError):
        bundle.Hook(**base, kind="on_start")


def test_skills_and_hooks_survive_storage(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "HARNESS_HOME", str(tmp_path))
    harness = sample(
        skills=[{"name": "weekly_sum", "description": "월요일 집계", "body": "1. 집계\n---\n2. 저장"}],
        hooks=[{"id": "monday", "kind": "schedule", "title": "월", "request": "집계", "schedule": WEEKLY}],
    )
    root, digest = bundle.write_draft(harness, "00000000-0000-0000-0000-000000000001")
    assert bundle.load(root, digest) == harness


def test_conversation_tools_cannot_be_replaced_by_generated_ones():
    tool = sample().tools[0].model_dump() | {"name": "stop_hook"}
    with pytest.raises(ValidationError):
        sample(tools=[tool])


def test_the_prompt_names_the_day_and_the_hook_tools_only_when_given():
    plain = system_prompt(sample())
    assert "오늘 날짜" not in plain and "stop_hook" not in plain
    full = system_prompt(sample(), date(2026, 12, 28), chat=True)
    assert "2026-12-28 (월)" in full and "stop_hook" in full


def test_added_parts_need_a_test():
    skill = {"name": "weekly_sum", "description": "d", "body": "b"}
    hook = {"id": "monday", "kind": "schedule", "title": "월", "request": "r", "schedule": WEEKLY}
    left = blockers({"phase": "review"}, sample(skills=[skill], hooks=[hook]))
    assert any("weekly_sum" in x for x in left) and any("monday" in x for x in left)


# --- proposals ----------------------------------------------------------------

SEOUL = ZoneInfo("Asia/Seoul")
LOG = [
    Request(datetime(2026, 12, 7, 9, 2, tzinfo=SEOUL), "거래처별로 합산해 줘"),
    Request(datetime(2026, 12, 9, 14, 0, tzinfo=SEOUL), "B물산만 보여 줘"),
    Request(datetime(2026, 12, 14, 9, 10, tzinfo=SEOUL), "이번에도 합산"),
    Request(datetime(2026, 12, 21, 8, 55, tzinfo=SEOUL), "합산해 줘"),
    Request(datetime(2026, 12, 21, 9, 5, tzinfo=SEOUL), "한 번 더 합산"),
]


def raw(**changes):
    return {
        "kind": "skill",
        "name": "weekly_sum",
        "title": "주간 집계",
        "description": "합산한다",
        "rules": ["취소 제외", " "],
        "request": "합산해 줘",
        "user_words": "",
        "evidence": [0, 2, 3],
    } | changes


def test_dates_come_from_the_log():
    item = _proposal(raw(evidence=[3, 0, 0, 2, 99, -1]), LOG, [])
    assert [e["date"] for e in item["evidence"]] == ["2026-12-07 (월)", "2026-12-14 (월)", "2026-12-21 (월)"]
    assert item["rules"] == ["취소 제외"] and item["asked"] == ""


@pytest.mark.parametrize("evidence", [[], [1], [1, 1], [1, 50]])
def test_a_single_request_is_not_repeated_work(evidence):
    assert _proposal(raw(evidence=evidence), LOG, ["반복되는 업무를 추가해 줘"]) is None


def test_only_words_the_user_really_wrote_replace_the_history():
    claim = raw(evidence=[], user_words="매주 합산해 줘")
    assert _proposal(claim, LOG, []) is None
    assert _proposal(claim, LOG, ["반복되는 업무를 추가해 줘"]) is None
    assert _proposal(claim, LOG, ["앞으로  매주 합산해 줘."])["asked"] == "매주 합산해 줘"
    assert _proposal(raw(evidence=[], user_words="."), LOG, ["네."]) is None


@pytest.mark.parametrize(
    "words",
    [
        "반복되는 업무를 추가해 줘",
        "업무를 추가",
        "자동 실행 만들어 줘",
        "스킬로 넣어 줘.",
        "반복되는 업무가 있으면 추가해 줘",
        "반복되는 업무를 찾아서 추가해 줄래?",
        "반복적으로 하는 일을 스킬로 만들어 줘",
        "반복 업무를 자동으로 돌리고 싶어",
        "내 업무 중 반복되는 걸 추가해 줘",
        "반복 업무 있으면 알려줘",
    ],
)
def test_words_that_name_no_work_are_not_a_request(words):
    assert _proposal(raw(evidence=[1], user_words=words), LOG, [words]) is None


@pytest.mark.parametrize("words", [
        "거래처별 합산 추가해 줘",
        "제안서 만들어 줘",
        "매일 실행해 줘",
        "10시로 바꿔 줘",
        "월말 업무 추가해 줘",
        "업무일지 만들어 줘",
    ],
)
def test_words_that_name_the_work_are_a_request(words):
    assert _proposal(raw(evidence=[], user_words=words), LOG, [words])["asked"] == words


def test_a_schedule_must_fit_its_dates():
    fits = _proposal(raw(kind="schedule", schedule=WEEKLY), LOG, [])
    assert fits["when"] == "매주 월요일 09:00 (Asia/Seoul)"
    with pytest.raises(ValueError, match="요일"):
        _proposal(raw(kind="schedule", schedule=WEEKLY, evidence=[0, 1, 2]), LOG, [])
    # Twice on one day is repeated work, but says nothing about a schedule.
    assert _proposal(raw(kind="schedule", schedule=WEEKLY, evidence=[3, 4]), LOG, []) is None
    with pytest.raises(ValueError):
        _proposal(raw(kind="schedule"), LOG, [])
    friday = {"days": ["fri"], "time": "09:00", "timezone": "Asia/Tokyo"}
    with pytest.raises(ValueError, match="요일"):
        _proposal(raw(kind="schedule", schedule=friday), LOG, [])


def test_every_built_in_tool_schema_can_be_judged():
    from backend.harness.schema_check import check_schema
    from backend.harness.toolbox import BASE_SPECS, CHAT_SPECS

    for name, (_, schema) in (BASE_SPECS | CHAT_SPECS).items():
        assert check_schema(schema) == [], name
