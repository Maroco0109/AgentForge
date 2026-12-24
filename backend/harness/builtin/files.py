"""Runs inside the container: list the input folder or show the shape of one file."""

import csv
import io
import json
import os
import re
import stat
import sys

MAX_FILES = 200
MAX_BYTES = 20_000_000


def regular_files():
    for name in sorted(os.listdir("/in")):
        info = os.lstat(f"/in/{name}")
        if not name.startswith(".") and stat.S_ISREG(info.st_mode):
            yield name, info.st_size


def decode(data):
    for encoding in ("utf-8-sig", "cp949"):
        try:
            return data.decode(encoding), "utf-8" if encoding == "utf-8-sig" else encoding
        except UnicodeDecodeError:
            pass
    return None, None


def mask(value):
    """Keep the format, hide the content: letters become x or 가, digits become 0."""
    value = re.sub(r"[0-9]", "0", value)
    value = re.sub(r"[A-Za-z]", "x", value)
    return re.sub(r"[^\x00-\x7f]", "가", value)[:40]


def kind(value):
    text = value.strip()
    if not text:
        return "empty"
    if re.fullmatch(r"[-+]?[\d,]+(\.\d+)?\s*(원|%)?", text):
        return "number"
    if re.fullmatch(r"\d{1,2}:\d{2}(:\d{2})?", text):
        return "time"
    if re.fullmatch(r"\d{2,4}[-./]\d{1,2}[-./]\d{1,2}.*", text):
        return "date"
    return "text"


STATUS = re.compile(
    r"(취소|완료|정상|승인|반려|반품|환불|보류|대기|미결|확정|진행|처리|접수|거래|주문|결제|입금|미납|납부"
    r"|됨|건|중|\s)+"
    r"|cancel(l?ed)?|void|refund(ed)?|done|ok|paid|unpaid|pending|completed?|normal|active|open|closed"
    r"|yes|no|true|false|[ynox]",
    re.IGNORECASE,
)


def labels(values):
    """Real values are shown only when they consist of common status words."""
    distinct = {v.strip() for v in values if v.strip()}
    return sorted(v for v in distinct if len(v) <= 12 and STATUS.fullmatch(v))[:12]


HEADER = re.compile(
    r"^(거래처|업체|회사|고객|상호|품목|품명|상품|제품|직원|사원|이름|성명|담당|부서|직급|직책|소속|팀명|상태|구분|유형|종류"
    r"|분류|비고|메모|내용|적요|금액|합계|단가|수량|가격|비용|세액|공급가|부가세|날짜|일자|일시|기간|출근|퇴근"
    r"|시각|시간|지역|전화|연락처|이메일|번호|코드|순번|사번|아이디|계정|프로젝트)"
    r"|(번호|코드|금액|시각|시간|일자|날짜|일시|상태|구분|이름|수량|단가|여부|합계|주소|업체명|거래처명)$"
    r"|^(no|id|name|date|time|status|state|type|amount|total|price|qty|quantity|count|vendor|client"
    r"|customer|company|item|product|employee|staff|department|dept|team|note|memo|remark|code"
    r"|number|start|end|in|out|clock|check|address|city|phone|email|currency|tax|category|description)"
    r"(?![a-z])|(name|date|time|status|amount)$",
    re.IGNORECASE,
)


def looks_like_header(first, body):
    """Names are shown only with evidence, because in a file without a header they are data."""
    filled = [cell.strip() for cell in first if cell.strip()]
    for cell in filled:
        digits = re.sub(r"[-\s]", "", cell)
        if kind(cell) != "text" or "@" in cell or re.search(r"\d{7}", digits) or len(cell) > 40:
            return False
    known = sum(bool(HEADER.search(re.sub(r"[\s_()\[\]./-]", "", cell))) for cell in filled)
    if filled and known >= min(2, len(filled)):
        return True
    if len(filled) < len(first) or len(set(filled)) < len(filled):
        return False
    numeric = False
    for i, cell in enumerate(first):
        values = [row[i].strip() for row in body if i < len(row) and row[i].strip()]
        if cell.strip() in values:
            return False  # a name does not come back as a value
        plain = sum(kind(v) in ("number", "time", "date") for v in values)
        numeric = numeric or plain * 2 > len(values)
    return numeric  # text above a column of numbers, times or dates


def preview(name):
    if name not in {n for n, _ in regular_files()}:
        return {"error": "file not found in the input folder"}
    if os.path.getsize(f"/in/{name}") > MAX_BYTES:
        return {"error": "file is too large to preview"}
    with open(f"/in/{name}", "rb") as handle:
        text, encoding = decode(handle.read())
    if text is None:
        return {"error": "not a UTF-8 or CP949 text file"}
    if not name.lower().endswith((".csv", ".tsv")):
        lines = text.splitlines()
        return {"encoding": encoding, "lines": len(lines), "masked": [mask(x) for x in lines[:5]]}
    try:
        delimiter = csv.Sniffer().sniff(text[:4096], ",;\t|").delimiter
    except csv.Error:
        delimiter = "\t" if name.lower().endswith(".tsv") else ","
    rows = [r for r in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter) if r]
    if not rows:
        return {"encoding": encoding, "rows": 0, "columns": []}
    header, body = rows[0], rows[1:]
    has_header = looks_like_header(header, body)
    if not has_header:
        header, body = [f"column {i + 1}" for i in range(len(rows[0]))], rows
    columns = []
    for i, title in enumerate(header):
        values = [r[i] if i < len(r) else "" for r in body]
        kinds = [kind(v) for v in values]
        column = {"name": title, "kinds": {k: kinds.count(k) for k in sorted(set(kinds))}}
        column["masked"] = sorted({mask(v) for v in values if v.strip()})[:4]
        if found := labels(values):
            column["status_labels"] = found
        columns.append(column)
    shape = {"encoding": encoding, "delimiter": delimiter, "has_header": has_header}
    return shape | {"rows": len(body), "columns": columns}


request = json.load(sys.stdin)
if request["action"] == "list":
    found = [{"name": n, "bytes": s} for n, s in regular_files()]
    answer = {"files": found[:MAX_FILES], "total": len(found)}
else:
    answer = preview(request["file"])
print(json.dumps(answer, ensure_ascii=False))
