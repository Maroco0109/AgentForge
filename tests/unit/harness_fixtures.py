"""Shared harness samples for unit and integration tests."""

from backend.harness.bundle import Harness

SUM_TOOL = '''
import csv, io, json, os, sys
args = json.load(sys.stdin)
total, missing = {}, []
for name in sorted(os.listdir("/in")):
    raw = open("/in/" + name, "rb").read()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp949")
    for party, state, amount in list(csv.reader(io.StringIO(text)))[1:]:
        if any(word in state for word in args["exclude"]):
            continue
        if not amount.strip():
            missing.append([party, name])
        else:
            total[party] = total.get(party, 0) + int(amount.replace(",", ""))
print(json.dumps({"totals": [[k, v] for k, v in total.items()], "missing": missing}))
'''


def sample(**changes) -> Harness:
    data = {
        "name": "invoice-sum",
        "title": "거래명세서 집계",
        "summary": "거래명세서 CSV를 거래처별로 합산한다.",
        "model": "claude-opus-5-6",
        "instructions": "입력 폴더의 모든 CSV를 sum_invoices로 집계하고 저장한다.",
        "rules": ["취소 건은 제외한다."],
        "outputs": [
            {
                "name": "totals",
                "columns": [{"name": "거래처", "type": "text"}, {"name": "금액", "type": "integer"}],
            },
            {
                "name": "missing",
                "columns": [{"name": "거래처", "type": "text"}, {"name": "파일", "type": "text"}],
            },
        ],
        "tools": [
            {
                "name": "sum_invoices",
                "description": "모든 CSV를 거래처별로 합산한다. exclude에는 제외할 상태 단어를 넣는다.",
                "parameters": {
                    "type": "object",
                    "properties": {"exclude": {"type": "array", "items": {"type": "string"}}},
                    "required": ["exclude"],
                },
                "code": SUM_TOOL,
            }
        ],
    }
    return Harness.model_validate(data | changes)


CSV_A = "거래처,상태,금액\nA상사,정상,\"1,000\"\nA상사,취소,200\nB물산,정상,\n"
CSV_B = "업체명,처리상태,공급가액\nA상사,완료,500\nB물산,완료,700\nB물산,취소완료,\n"


def write_inputs(folder):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "a.csv").write_bytes(CSV_A.encode())
    (folder / "b.csv").write_bytes(CSV_B.encode("cp949"))
    return folder
