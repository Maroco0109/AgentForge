"""Counting and comparing the requests of a batch."""

from pathlib import Path

from backend.harness.batch import Target, _good_calls, _repeat, _replayable, _shared_tests, differences, summary
from tests.unit.harness_fixtures import sample


def item(n, status="passed", seconds=1.0, **extra):
    return {"n": n, "test": "t", "name": f"테스트 {n}", "status": status, "reason": "", "seconds": seconds} | extra


def group(items, planned=None, wall=10.0):
    return {"version": 1, "concurrency": 1, "planned": planned or len(items), "wall_seconds": wall, "items": items}


def test_counts_always_add_up_to_what_was_planned():
    items = [item(1), item(2, "failed"), item(3, "question"), item(4, "error", None)]
    seen = summary(group(items, planned=7))
    assert seen["counts"] == {"passed": 1, "failed": 1, "question": 1, "error": 1, "not_run": 3}
    assert sum(seen["counts"].values()) == seen["planned"] == 7
    assert seen["match_rate"] == 0.5, "a question or an error is not a wrong answer"
    assert seen["per_minute"] == 24.0 and [p["n"] for p in seen["problems"]] == [2, 3, 4]


def test_speed_and_tokens():
    items = [item(i, seconds=float(i), usage={"input_tokens": 2}) for i in range(1, 101)]
    seen = summary(group(items))
    assert (seen["mean_seconds"], seen["p95_seconds"]) == (50.5, 95.0)
    assert seen["tokens"] == {"input_tokens": 200}
    empty = summary(group([], planned=5, wall=0.0))
    assert empty["counts"]["not_run"] == 5
    assert empty["mean_seconds"] is empty["p95_seconds"] is empty["match_rate"] is empty["per_minute"] is None


def test_only_real_differences_are_listed():
    old = [item(1, actual={"t": [["a", 1], ["b", None]]}), item(2, actual={"t": []}), item(3), item(4)]
    new = [
        item(3, "failed"),
        item(1, actual={"t": [["b", ""], ["a", 1.0]]}),  # the same in another order
        item(2, actual={"t": [["c", 2]]}),
    ]
    found = differences(group(old), group(new))
    assert [f["name"] for f in found] == ["테스트 2", "테스트 3"], "4 did not run on both"
    assert (found[1]["old"]["status"], found[1]["new"]["status"]) == ("passed", "failed")


def test_failed_calls_are_not_replayed():
    def start(tool, n):
        return {"event": "tool_started", "tool": tool, "arguments": {"n": n}}

    events = [
        start("sum", 1),
        {"event": "tool_failed", "tool": "sum", "reason": "x"},
        {"event": "tool_denied", "tool": "other", "reason": "x"},
        start("sum", 2),
        start("save_result", 3),
    ]
    assert [c["arguments"]["n"] for c in _good_calls(events)] == [2, 3]


def test_a_failure_removes_the_call_that_failed_even_if_they_overlap():
    def event(kind, call, **extra):
        return {"event": kind, "tool": "sum", "call": call} | extra

    events = [event("tool_started", n, arguments={"n": n}) for n in (1, 2)] + [event("tool_failed", 1)]
    assert [c["arguments"]["n"] for c in _good_calls(events)] == [2]


def test_a_recording_that_does_not_say_what_was_saved_is_not_replayed():
    def calls(*results, saved="r_1"):
        made = [{"tool": "sum", "arguments": {}} | ({"result_id": r} if r else {}) for r in results]
        return made + [{"tool": "save_result", "arguments": {"result_id": saved}}]

    assert _replayable(calls("r_1", "r_2")) and _replayable(calls(None))
    assert not _replayable(calls(None, None)) and not _replayable(calls("r_1")[:1])
    assert not _replayable([])


def test_tests_are_repeated_up_to_the_count():
    assert _repeat(["a", "b"], 5) == ["a", "b", "a", "b", "a"] and _repeat([], 5) == []


def test_tests_of_either_version_alone_are_left_out_and_named():
    def version(number, skill, *tests):
        made = [
            {"id": i, "name": n, "author": "model", "request": "x", "covers": c}
            | {"files": [{"name": "a.csv", "content": "a"}]}
            for i, n, c in tests
        ]
        skills = [{"name": skill, "description": "d", "body": "b"}]
        return Target(number, sample(skills=skills, tests=made), Path("/"))

    both = ("m-1", "공통", None)
    old = version(2, "alpha", both, ("m-2", "알파만", "skill:alpha"), ("m-3", "뺀 것", None))
    new = version(3, "beta", both, ("m-4", "베타만", "skill:beta"))
    fair, left = _shared_tests(old, new)
    assert ([t.name for t in fair], left) == (["공통"], ["베타만", "알파만", "뺀 것"])
