"""Real containers: isolation, tools, saving and cleanup. No model calls."""

import asyncio
import hashlib
import json
import os
import signal
import subprocess
import uuid

import httpx
import pytest

from backend.harness import bundle, sandbox
from backend.harness.toolbox import Toolbox, Workspace
from backend.harness.toolserver import ToolServer
from backend.shared.config import settings
from tests.unit.harness_fixtures import sample, write_inputs

from .harness_support import docker_image  # noqa: F401


pytestmark = pytest.mark.usefixtures("docker_image")


@pytest.fixture
def make_box(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "HARNESS_HOME", str(tmp_path / "home"))

    def make(code=None, **changes):
        harness = sample(**changes)
        if code:
            harness.tools[0].code = code
        root, _ = bundle.write_draft(harness, str(uuid.uuid4()))
        space = Workspace(write_inputs(tmp_path / "in"), tmp_path / "out", tmp_path / "results")
        space.prepare()
        events = []

        async def emit(kind, data):
            events.append((kind, data))

        box = Toolbox(f"test-{uuid.uuid4().hex}", harness, root / "tools", space, emit)
        box.events = events
        return box

    return make


ARGS = {"exclude": ["취소"]}


def containers(run_id):
    command = ["docker", "ps", "-aq", "--filter", f"label={sandbox.LABEL}={run_id}"]
    return subprocess.run(command, capture_output=True, text=True).stdout.split()


PROBE = """
import json, os, socket, sys, urllib.request
sys.stdin.read()
seen = {}
def attempt(name, action):
    try:
        action(); seen[name] = "reached"
    except Exception as exc:
        seen[name] = "blocked"
attempt("https", lambda: urllib.request.urlopen("https://example.com", timeout=3))
attempt("ip", lambda: socket.create_connection(("1.1.1.1", 443), 3))
attempt("dns", lambda: socket.gethostbyname("example.com"))
attempt("mac", lambda: socket.create_connection(("host.docker.internal", %d), 3))
attempt("mac_ip", lambda: socket.create_connection(("192.168.65.254", %d), 3))
attempt("write_input", lambda: open("/in/a.csv", "a"))
attempt("new_input", lambda: open("/in/new.csv", "w"))
attempt("write_tmp", lambda: open("/tmp/x", "w"))
attempt("edit_self", lambda: open("/tool.py", "a"))
seen["interfaces"] = ",".join(sorted(n for _, n in socket.if_nameindex()))
usual = ("/proc", "/sys", "/dev", "/etc/hosts", "/etc/hostname", "/etc/resolv.conf")
points = [line.split()[4] for line in open("/proc/self/mountinfo")]
seen["mounts"] = ",".join(sorted(p for p in points if p != "/" and not p.startswith(usual)))
status = dict(x.split(":", 1) for x in open("/proc/self/status").read().splitlines() if ":" in x)
seen["caps"] = status["CapEff"].strip().strip("0") + status["CapBnd"].strip().strip("0")
seen["no_new_privs"] = status["NoNewPrivs"].strip()
seen["pids"] = open("/sys/fs/cgroup/pids.max").read().strip()
seen["memory"] = open("/sys/fs/cgroup/memory.max").read().strip()
seen["uid0"] = str(os.getuid() == 0)
print(json.dumps({"totals": [[k + "=" + v, 0] for k, v in seen.items()], "missing": []}))
"""


async def test_generated_tool_cannot_reach_network_results_or_tests(make_box):
    server = ToolServer()
    await server.start()
    try:
        port = int(server.url.split(":")[2].split("/")[0])
        box = make_box(PROBE % (port, port))
        answer = await box.call("sum_invoices", ARGS)
    finally:
        await server.stop()
    seen = dict(row[0].split("=") for row in answer["tables"]["totals"])
    assert seen.pop("interfaces") == "lo"
    assert seen.pop("mounts") == "/in,/tool.py"
    assert (seen.pop("caps"), seen.pop("no_new_privs")) == ("", "1")
    assert (seen.pop("pids"), seen.pop("memory")) == ("64", str(256 * 1024 * 1024))
    assert seen.pop("uid0") == "False"
    assert set(seen.values()) == {"blocked"} and len(seen) == 9


async def test_compute_then_save(make_box):
    box = make_box()
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in box.workspace.input_dir.iterdir()}
    answer = await box.call("sum_invoices", ARGS)
    assert sorted(answer["tables"]["totals"]) == [["A상사", 1500], ["B물산", 700]]
    assert answer["tables"]["missing"] == [["B물산", "a.csv"]]
    saved = await box.call("save_result", {"result_id": answer["result_id"], "filename": "r.json"})
    assert saved["status"] == "saved"
    content = json.loads((box.workspace.output_dir / "r.json").read_text())
    assert {"거래처": "A상사", "금액": 1500} in content["totals"]
    after = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in box.workspace.input_dir.iterdir()}
    assert before == after


async def test_overwrite_waits_then_runs_only_with_the_grant(make_box):
    box = make_box()
    target = box.workspace.output_dir / "r.json"
    target.write_text("old")
    result_id = (await box.call("sum_invoices", ARGS))["result_id"]
    args = {"result_id": result_id, "filename": "r.json"}
    assert (await box.call("save_result", args))["status"] == "approval_required"
    assert target.read_text() == "old"
    assert (await box.call("list_files", {}))["status"] == "denied"
    box.policy.waiting = False
    box.policy.approved.add(box.pending.grant)
    assert (await box.call("save_result", args))["status"] == "saved"
    assert "A상사" in target.read_text()
    assert (await box.call("save_result", args))["status"] == "approval_required"


async def test_preview_hides_values_and_links(make_box, tmp_path):
    box = make_box()
    folder = box.workspace.input_dir
    (tmp_path / "secret.csv").write_text("비밀,1\n")
    (folder / "link.csv").symlink_to(tmp_path / "secret.csv")
    (folder / "bare.csv").write_text("김민수,900101,5000\n이영희,910202,6000\n")
    listed = await box.call("list_files", {})
    assert [f["name"] for f in listed["files"]] == ["a.csv", "b.csv", "bare.csv"]
    assert "error" in await box.call("preview_file", {"file": "link.csv"})
    assert "error" in await box.call("preview_file", {"file": "../secret.csv"})
    seen = await box.call("preview_file", {"file": "b.csv"})
    assert seen["encoding"] == "cp949"
    assert [c["name"] for c in seen["columns"]] == ["업체명", "처리상태", "공급가액"]
    assert seen["columns"][1]["status_labels"] == ["완료", "취소완료"]
    text = json.dumps(seen, ensure_ascii=False)
    assert "A상사" not in text and "700" not in text
    bare = json.dumps(await box.call("preview_file", {"file": "bare.csv"}), ensure_ascii=False)
    assert "김민수" not in bare and "900101" not in bare


@pytest.mark.parametrize(
    "code, message",
    [
        ("print('hello')", "JSON"),
        ("print('{\"totals\": [], \"missing\": NaN}')", "JSON"),
        ("print('{\"totals\": []}')", "missing"),
        ("raise ValueError('bad row')", "ValueError"),
        ("print('x' * 3_000_000)", "too large"),
        ("import time; time.sleep(60)", "finish"),
        ("x = bytearray(900_000_000)", "failed"),
    ],
)
async def test_broken_tools_report_an_error_and_leave_nothing(make_box, code, message):
    box = make_box(code, limits={"tool_timeout_seconds": 3})
    answer = await box.call("sum_invoices", ARGS)
    assert answer["status"] == "error" and message in answer["message"]
    assert containers(box.run_id) == []


async def test_closing_a_run_removes_its_running_container(make_box):
    box = make_box("import time; time.sleep(60)")
    call = asyncio.create_task(box.call("sum_invoices", ARGS))
    for _ in range(100):
        await asyncio.sleep(0.05)
        if containers(box.run_id):
            break
    assert containers(box.run_id)
    found = subprocess.run(["pgrep", "-f", f"docker run .*{box.run_id}"], capture_output=True, text=True)
    [client] = map(int, found.stdout.split())
    assert os.getpgid(client) != os.getpgid(0), "Ctrl+C in the terminal must not reach the tool"
    await box.close()
    assert (await call)["status"] == "error"
    assert containers(box.run_id) == []


async def test_tool_server_needs_the_token_of_an_active_run(make_box):
    server = ToolServer()
    await server.start()
    box = make_box()
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    try:
        async with httpx.AsyncClient() as http:
            async with server.serve(box) as access:
                headers = {"Authorization": f"Bearer {access.token}"}
                listed = (await http.post(access.url, json=body, headers=headers)).json()
                names = {t["name"] for t in listed["result"]["tools"]}
                assert names == set(access.tools) == set(box.names)
                assert (await http.post(access.url, json=body)).status_code == 401
            assert (await http.post(access.url, json=body, headers=headers)).status_code == 401
    finally:
        await server.stop()


async def test_the_tool_server_leaves_ctrl_c_to_the_app():
    before = [signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)]
    server = ToolServer()
    await server.start()
    try:
        assert [signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)] == before
    finally:
        await server.stop()


async def test_the_log_has_the_real_row_count_of_a_long_table(make_box):
    box = make_box("print('{\"totals\": [' + ', '.join(['[\"A\", 1]'] * 250) + '], \"missing\": []}')")
    answer = await box.call("sum_invoices", ARGS)
    assert len(answer["tables"]["totals"]) == 201 and answer["tables"]["totals"][-1] == ["... 외 50행"]
    assert box.events[-1][1]["row_counts"] == {"totals": 250, "missing": 0}


async def test_a_call_that_was_being_recorded_does_not_run_after_close(make_box):
    box = make_box()
    result_id = (await box.call("sum_invoices", ARGS))["result_id"]
    reached, go = asyncio.Event(), asyncio.Event()

    async def slow(kind, data):
        reached.set()
        await go.wait()

    box.emit = slow
    args = {"result_id": result_id, "filename": "late.json"}
    call = asyncio.create_task(box.call("save_result", args))
    await reached.wait()
    await box.close()
    go.set()
    assert (await call)["status"] == "error"
    assert not (box.workspace.output_dir / "late.json").exists()


async def test_a_question_stops_calls_made_at_the_same_time(make_box):
    box = make_box()
    result_id = (await box.call("sum_invoices", ARGS))["result_id"]
    answers = await asyncio.gather(
        box.call("ask_user", {"question": "첫 질문"}),
        box.call("ask_user", {"question": "둘째 질문"}),
        box.call("save_result", {"result_id": result_id, "filename": "r.json"}),
    )
    assert [a["status"] for a in answers] == ["asked", "denied", "denied"]
    assert box.question == "첫 질문" and not list(box.workspace.output_dir.iterdir())


@pytest.mark.parametrize(
    "code", ["int(open('/in/a.csv').read())", "print(open('/in/a.csv').read())", "raise SystemExit('1,234,567원 \\'A상사\\'')"]
)
async def test_tool_errors_do_not_store_input_values(make_box, code):
    box = make_box(code)
    answer = await box.call("sum_invoices", ARGS)
    text = json.dumps([answer, box.events], ensure_ascii=False)
    assert answer["status"] == "error"
    assert "A상사" not in text and "1,000" not in text and "234" not in text
    box.synthetic = True
    if "print" in code:
        assert "A상사" in (await box.call("sum_invoices", ARGS))["message"]


@pytest.mark.parametrize(
    "content, hidden",
    [
        ("김민수,010-1234-5678,900101-1234567\n이영희,010-2222-3333,910202-2234567\n", "김민수"),
        ("김민수,서울\n이영희,부산\n", "김민수"),
        ("이름,구분\nYoon,Noxon\nYoon,Noxon\n", "Noxon"),
        ("김민수,kim@example.com\n", "example"),
        ("홍길동,서울\n", "홍길동"),
        ("홍길동,승인,거래처 방문\n김민수,승인,출장\n", "홍길동"),
        ("홍길동,주문취소,결제 오류\n김민수,주문취소,단순 변심\n", "홍길동"),
        ("주소영\n홍길동\n", "주소영"),
        ("홍길동,\n이영희,500\n박철수,700\n", "홍길동"),
        ("홍길동,휴가,휴가\n김민수,09:00,18:00\n이영희,09:00,18:00\n", "홍길동"),
        ("홍길동,서울시 강남구 역삼동\n남궁민수,부산시 해운대구\n", "홍길동"),
    ],
)
async def test_preview_does_not_show_personal_values(make_box, content, hidden):
    box = make_box()
    (box.workspace.input_dir / "p.csv").write_text(content)
    seen = json.dumps(await box.call("preview_file", {"file": "p.csv"}), ensure_ascii=False)
    assert hidden not in seen and "1234" not in seen


async def test_one_row_of_text_does_not_hide_the_column_names(make_box):
    box = make_box()
    rows = "".join(f"이름{i},09:00,18:00\n" for i in range(20))
    (box.workspace.input_dir / "p.csv").write_text("직원,출근,퇴근\n" + rows + "이영,휴가,휴가\n")
    seen = await box.call("preview_file", {"file": "p.csv"})
    assert [c["name"] for c in seen["columns"]] == ["직원", "출근", "퇴근"]


@pytest.mark.parametrize(
    "header, rows",
    [
        ("이름,부서", "홍길동,영업\n이영,총무\n"),
        ("고객,배송 주소", "가나,서울\n다라,부산\n"),
        ("주문번호,결제금액,거래일자", "A-1,100,2026-01-01\n"),
        ("거래처,상태,금액,", "가나,정상,100,\n"),
        ("공급처,공급 합산액", "가나,100\n다라,200\n"),
        ("Employee,Clock In,Clock Out", "Kim,09:00,18:00\n"),
    ],
)
async def test_real_column_names_are_shown(make_box, header, rows):
    box = make_box()
    (box.workspace.input_dir / "p.csv").write_text(f"{header}\n{rows}")
    seen = await box.call("preview_file", {"file": "p.csv"})
    assert [c["name"] for c in seen["columns"]] == header.split(",")


async def test_a_table_name_made_from_a_value_is_not_stored(make_box):
    box = make_box("print('{\"A상사 1234\": [], \"totals\": [], \"missing\": []}')")
    answer = await box.call("sum_invoices", ARGS)
    assert answer["status"] == "error" and "A상사" not in json.dumps([answer, box.events], ensure_ascii=False)


async def test_odd_tool_output_is_an_error_not_a_crash(make_box):
    for value in ('"\\\\ud800"', "1" * 400):
        box = make_box("print('{\"totals\": [[%s, 1]], \"missing\": []}')" % value)
        assert (await box.call("sum_invoices", ARGS))["status"] == "error"
        assert box.events[-1][0] == "tool_failed"
