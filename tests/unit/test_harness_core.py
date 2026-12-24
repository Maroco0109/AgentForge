"""Harness format, permission gate and Claude Code client."""

import ast
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from backend.harness import bundle, claude_client, folders
from backend.harness.gate import Grant, Policy, Verdict, decide, text_hash
from backend.harness.sandbox import hide_values
from backend.harness.toolbox import BASE_SPECS, render
from backend.shared.config import settings

from .harness_fixtures import sample

DRAFT = "11111111-1111-4111-8111-111111111111"


@pytest.fixture(autouse=True)
def harness_home(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "HARNESS_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


class TestBundle:
    def test_round_trip_keeps_everything(self):
        harness = sample(
            skills=[{"name": "monthly", "description": "월 집계: 정리 ---", "body": "1. 집계\n---\n2. 저장"}],
            tests=[
                {
                    "id": "t1",
                    "name": "정상",
                    "author": "user",
                    "request": "집계해 줘",
                    "files": [{"name": "a.csv", "content": "가\r\n나", "encoding": "cp949"}],
                    "expected": {"totals": [["A", 1]], "missing": []},
                }
            ],
        )
        root, digest = bundle.write_draft(harness, DRAFT)
        assert bundle.load(root, digest) == harness
        assert (root / "skills/monthly/SKILL.md").is_file()

    def test_any_change_after_approval_is_refused(self):
        root, digest = bundle.write_draft(sample(), DRAFT)
        path = bundle.publish(root, digest, "invoice-sum", 1, {"passed": 1})
        assert bundle.load(path, digest).title == "거래명세서 집계"
        tool = path / "tools/sum_invoices.py"
        assert not tool.stat().st_mode & stat.S_IWUSR
        tool.chmod(0o644)
        tool.write_text("print('changed')")
        with pytest.raises(bundle.HarnessError, match="changed"):
            bundle.load(path, digest)

    def test_extra_file_and_link_break_the_hash(self, tmp_path):
        root, digest = bundle.write_draft(sample(), DRAFT)
        (root / "tools/extra.py").write_text("")
        assert bundle.content_hash(root) != digest
        (root / "link").symlink_to(tmp_path)
        with pytest.raises(bundle.HarnessError):
            bundle.content_hash(root)

    def test_publish_refuses_untested_content_and_existing_version(self):
        root, digest = bundle.write_draft(sample(), DRAFT)
        with pytest.raises(bundle.HarnessError, match="tested"):
            bundle.publish(root, "0" * 64, "invoice-sum", 1, {})
        assert not bundle.version_dir("invoice-sum", 1).exists()
        bundle.publish(root, digest, "invoice-sum", 1, {})
        with pytest.raises(bundle.HarnessError, match="exists"):
            bundle.publish(root, digest, "invoice-sum", 1, {})

    @pytest.mark.parametrize("slug", ["../x", "A", "", "a/b"])
    def test_version_path_stays_inside_home(self, slug):
        with pytest.raises(bundle.HarnessError):
            bundle.version_dir(slug, 1)

    @pytest.mark.parametrize("name", ["../a.csv", ".hidden", "a/b", "", "a\n.csv", " a.csv"])
    def test_test_files_need_plain_names(self, name):
        with pytest.raises(ValidationError):
            bundle.TestFile(name=name, content="x")

    def test_tool_code_check(self):
        assert bundle.check_tool_code("import csv, json\nfrom os import path") == []
        assert "pandas" in bundle.check_tool_code("import pandas as pd")[0]
        assert "syntax" in bundle.check_tool_code("def x(:")[0]

    def test_reserved_and_bad_tool_schemas(self):
        tool = sample().tools[0].model_dump()
        for change in (
            {"name": "save_result"},
            {"parameters": {"type": "object", "properties": {"a": {"$ref": "#/x"}}}},
            {"parameters": {"type": "array", "items": {"type": "string"}}},
        ):
            with pytest.raises(ValidationError):
                sample(tools=[tool | change])

    def test_tables_are_checked_and_compared_by_value(self):
        spec = sample().outputs
        good = {"totals": [["A", 1500], ["B", 700]], "missing": []}
        assert bundle.check_tables(spec, good) == []
        assert bundle.same_tables(
            spec, good, {"totals": [["B", 700.0], [" A", 1500]], "missing": []}
        )
        assert not bundle.same_tables(spec, good, good | {"totals": [["A", 1500]]})
        assert not bundle.same_tables(spec, good, good | {"totals": [["A", 1500]] * 2})
        for bad in (
            {"totals": []},
            good | {"extra": []},
            good | {"totals": [["A"]]},
            good | {"totals": [["A", "1500"]]},
            good | {"totals": [["A", 1.5]]},
            [],
        ):
            assert bundle.check_tables(spec, bad)


class TestGate:
    @pytest.fixture
    def policy(self, tmp_path):
        specs = {name: spec for name, (_, spec) in BASE_SPECS.items()}
        (tmp_path / "out").mkdir()
        return Policy(tools=specs, output_dir=tmp_path / "out")

    def save(self, policy, filename, text="data"):
        return decide(policy, "save_result", {"result_id": "r", "filename": filename}, text)

    def test_reading_and_new_files_are_allowed(self, policy):
        assert decide(policy, "list_files", {}).verdict is Verdict.ALLOW
        assert self.save(policy, "결과.csv").verdict is Verdict.ALLOW

    @pytest.mark.parametrize("tool", ["delete_file", "Bash", "", None, ["list_files"]])
    def test_unknown_tools_are_denied(self, policy, tool):
        assert decide(policy, tool, {}).verdict is Verdict.DENY

    @pytest.mark.parametrize("args", [None, [], {"file": 1}, {}, {"file": "a", "path": "/etc"}])
    def test_bad_arguments_are_denied(self, policy, args):
        assert decide(policy, "preview_file", args).verdict is Verdict.DENY

    @pytest.mark.parametrize(
        "name", ["../a.csv", "/etc/a.csv", "a/b.csv", ".a.csv", "a.sh", "a.csv\x00", "", "x" * 300 + ".csv"]
    )
    def test_paths_outside_the_output_folder_are_denied(self, policy, name):
        assert self.save(policy, name).verdict is Verdict.DENY

    def test_unknown_result_is_denied(self, policy):
        assert self.save(policy, "a.csv", None).verdict is Verdict.DENY

    def test_overwrite_needs_approval_for_that_exact_content(self, policy):
        (policy.output_dir / "a.csv").write_text("old")
        decision = self.save(policy, "a.csv")
        assert decision.verdict is Verdict.ASK
        assert decision.grant == Grant("save_result", "a.csv", text_hash("data"))
        policy.approved.add(decision.grant)
        assert self.save(policy, "a.csv").verdict is Verdict.ALLOW
        assert self.save(policy, "a.csv", "other").verdict is Verdict.ASK
        (policy.output_dir / "b.csv").write_text("old")
        assert self.save(policy, "b.csv").verdict is Verdict.ASK

    def test_links_and_folders_are_denied(self, policy, tmp_path):
        (policy.output_dir / "l.csv").symlink_to(tmp_path / "secret")
        (policy.output_dir / "d.csv").mkdir()
        assert self.save(policy, "l.csv").verdict is Verdict.DENY
        assert self.save(policy, "d.csv").verdict is Verdict.DENY

    def test_nothing_runs_while_waiting_for_the_user(self, policy):
        policy.waiting = True
        assert decide(policy, "list_files", {}).verdict is Verdict.DENY

    def test_unexpected_errors_are_denied(self, policy):
        policy.tools["preview_file"] = {"type": "broken"}
        assert decide(policy, "preview_file", {"file": "a"}).verdict is Verdict.DENY


def test_csv_output_cannot_carry_formulas():
    spec = sample().outputs[:1]
    text = render(spec, {"totals": [["=HYPERLINK(1)", -5]]}, "a.csv")
    assert "'=HYPERLINK(1),-5" in text


INIT = {
    "type": "system",
    "subtype": "init",
    "apiKeySource": "none",
    "model": "claude-opus-5-6",
    "tools": ["mcp__agentforge__list_files"],
}
RESULT = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "result": "끝",
    "session_id": "s1",
    "num_turns": 1,
    "usage": {"input_tokens": 3, "output_tokens": 2},
}
ACCESS = claude_client.McpAccess("http://127.0.0.1:1/mcp", "token-value", ("list_files",))


class TestClaudeClient:
    """A stand-in for the claude binary replays recorded event shapes."""

    @pytest.fixture
    def fake(self, tmp_path, monkeypatch):
        def install(events, auth=None, sleep=0):
            auth = auth or {
                "loggedIn": True,
                "authMethod": "claude.ai",
                "apiProvider": "firstParty",
                "subscriptionType": "max",
            }
            script = tmp_path / "claude"
            script.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys, time\n"
                f"if sys.argv[1] == 'auth':\n    print({json.dumps(auth)!r}); sys.exit()\n"
                f"open({str(tmp_path / 'env.json')!r}, 'w').write(json.dumps(dict(os.environ)))\n"
                f"open({str(tmp_path / 'argv.json')!r}, 'w').write(json.dumps(sys.argv))\n"
                f"open({str(tmp_path / 'pid')!r}, 'w').write(str(os.getpid()))\n"
                "sys.stdin.read()\n"
                f"time.sleep({sleep})\n"
                f"for line in {[json.dumps(e) for e in events]!r}: print(line, flush=True)\n"
            )
            script.chmod(0o755)
            monkeypatch.setattr(settings, "HARNESS_CLAUDE_BIN", str(script))

        return install

    async def ask(self, tmp_path, **kwargs):
        options = {"cwd": tmp_path / "cwd", "timeout": 10, "mcp": ACCESS} | kwargs
        return await claude_client.ask("질문", "지침", **options)

    async def test_reply_and_isolation_flags(self, tmp_path, fake, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "x")
        monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
        fake([INIT, RESULT])
        reply = await self.ask(tmp_path)
        assert (reply.text, reply.session_id) == ("끝", "s1")
        env = json.loads((tmp_path / "env.json").read_text())
        assert not [k for k in env if k.startswith("ANTHROPIC") or "BEDROCK" in k]
        argv = json.loads((tmp_path / "argv.json").read_text())
        assert argv[argv.index("--tools") + 1] == ""
        assert argv[argv.index("--setting-sources") + 1] == ""
        assert "--strict-mcp-config" in argv and "--disable-slash-commands" in argv
        assert env["CLAUDE_CODE_DISABLE_ATTACHMENTS"] == "1"
        assert "token-value" not in " ".join(argv)

    @pytest.mark.parametrize(
        "events, code",
        [
            ([INIT | {"apiKeySource": "ANTHROPIC_API_KEY"}, RESULT], "not_subscription"),
            ([INIT | {"model": "claude-haiku-5-5"}, RESULT], "wrong_model"),
            ([INIT | {"tools": INIT["tools"] + ["Bash"]}, RESULT], "wrong_tools"),
            ([INIT | {"tools": []}, RESULT], "wrong_tools"),
            (
                [INIT, {"type": "rate_limit_event", "rate_limit_info": {"isUsingOverage": True}}],
                "extra_usage",
            ),
            (
                [INIT, {"type": "assistant", "message": {"model": "claude-x", "content": []}}],
                "wrong_model",
            ),
            ([INIT, {"type": "system", "subtype": "model_refusal_fallback"}, RESULT], "refused"),
            ([INIT, RESULT | {"subtype": "error_max_turns"}], "step_limit"),
            ([INIT, RESULT | {"is_error": True, "api_error_status": 429}], "usage_limit"),
            ([INIT, RESULT | {"is_error": True, "api_error_status": 401}], "login_required"),
            ([INIT, RESULT | {"is_error": True, "api_error_status": 500}], "model_error"),
            ([INIT], "model_error"),
            ([RESULT], "model_error"),
        ],
    )
    async def test_failures_are_told_apart(self, tmp_path, fake, events, code):
        fake(events)
        with pytest.raises(claude_client.ClaudeError) as caught:
            await self.ask(tmp_path)
        assert caught.value.code == code

    @pytest.mark.parametrize(
        "auth, code",
        [
            ({"loggedIn": False}, "login_required"),
            ({"loggedIn": True, "authMethod": "api_key"}, "not_subscription"),
        ],
    )
    async def test_does_not_start_without_a_subscription(self, tmp_path, fake, auth, code):
        fake([INIT, RESULT], auth=auth)
        with pytest.raises(claude_client.ClaudeError) as caught:
            await self.ask(tmp_path)
        assert caught.value.code == code
        assert not (tmp_path / "argv.json").exists()

    async def test_slow_login_check_is_not_a_missing_login(self, tmp_path, monkeypatch):
        script = tmp_path / "claude"
        script.write_text(f"#!/bin/sh\necho $$ > {tmp_path}/pid\nexec sleep 30\n")
        script.chmod(0o755)
        monkeypatch.setattr(settings, "HARNESS_CLAUDE_BIN", str(script))
        monkeypatch.setattr(claude_client, "LOGIN_TIMEOUT", 5.0)
        assert await claude_client.login_problem() == "login_slow"
        with pytest.raises(ProcessLookupError):
            os.kill(int((tmp_path / "pid").read_text()), 0)

    async def test_huge_output_does_not_hang(self, tmp_path, fake, monkeypatch):
        monkeypatch.setattr(claude_client, "STREAM_LIMIT", 1000)
        fake([INIT | {"padding": "x" * 5_000_000}, RESULT])
        with pytest.raises(claude_client.ClaudeError):
            await self.ask(tmp_path)

    async def test_timeout_ends_the_process(self, tmp_path, fake):
        fake([INIT, RESULT], sleep=30)
        with pytest.raises(claude_client.ClaudeError) as caught:
            await self.ask(tmp_path, timeout=1.5)
        assert caught.value.code == "timeout"
        with pytest.raises(ProcessLookupError):
            os.kill(int((tmp_path / "pid").read_text()), 0)


@pytest.mark.parametrize(
    "error, kept",
    [
        ("ValueError: 잘못된 출근 시각: 홍길동 9시반", "ValueError"),
        ("a.csv 3행: 금액을 읽을 수 없습니다: 홍길동 미정 25:99", "a.csv 3행"),
        ("홍길동 010-1234-5678", "no details"),
        ("ValueError: could not convert string to float: '35000 행사할인'", "ValueError"),
        ("KeyError: '김민수_이력서.txt'", "KeyError"),
        ("a.csv 3행: 첨부 김민수_이력서.txt 없음", "a.csv 3행"),
        ("거래(최종).csv 12행: 금액 35000 행사", "거래(최종).csv 12행"),
        ("", "no details"),
    ],
)
def test_tool_errors_keep_only_the_place(error, kept):
    assert hide_values(error) == kept


def test_an_empty_cell_and_no_value_are_the_same_result():
    spec = sample().outputs
    row = {"totals": [], "missing": [["B물산", ""]]}
    assert bundle.same_tables(spec, row, {"totals": [], "missing": [["B물산", None]]})
    assert not bundle.same_tables(spec, row, {"totals": [], "missing": [["B물산", "a.csv"]]})


def test_large_whole_numbers_keep_every_digit():
    spec = sample().outputs

    def totals(amount):
        return {"totals": [["A", amount]], "missing": []}

    big = 9_007_199_254_740_993  # the first whole number a float cannot hold
    assert bundle.same_tables(spec, totals(big), totals(big))
    assert not bundle.same_tables(spec, totals(big), totals(big - 1))
    assert bundle.same_tables(spec, totals(1500), totals(1500.0))
    assert bundle.same_tables(spec, totals(0.1 + 0.2), totals(0.3))


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_a_file_that_cannot_be_read_is_named(tmp_path):
    (tmp_path / "a.csv").write_text("거래처\nA\n", encoding="utf-8")
    (tmp_path / "a.csv").chmod(0)
    with pytest.raises(folders.FolderError, match="a.csv: 읽을 수 없습니다") as caught:
        folders.read_folder(tmp_path)
    assert str(tmp_path) not in str(caught.value)


def test_the_backend_loads_where_fcntl_does_not_exist():
    code = "import sys; sys.modules['fcntl'] = None; import backend.gateway.main"
    root = Path(__file__).parents[2]
    env = os.environ | {"PYTHONPATH": str(root), "DEBUG": "true"}
    made = subprocess.run([sys.executable, "-c", code], cwd=root, env=env, capture_output=True, text=True)
    assert made.returncode == 0, made.stderr[-500:]


def test_no_child_process_gets_the_ctrl_c_meant_for_the_app():
    seen = {}
    for path in Path(bundle.__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "create_subprocess_exec":
                options = {k.arg: getattr(k.value, "value", None) for k in node.keywords}
                seen[f"{path.name}:{node.lineno}"] = options.get("start_new_session")
    assert seen and all(value is True for value in seen.values()), seen
