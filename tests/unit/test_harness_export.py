"""What an exported harness holds, and what stops or delays the export."""

import io
import json
import time
import zipfile

import pytest

from backend.harness.errors import ServiceError
from backend.harness.export import check, prepare
from tests.unit.harness_fixtures import SUM_TOOL, sample

FAKE_KEY = "sk-" + "a1B2" * 8


def tool(code):
    return [sample().tools[0].model_dump() | {"code": code}]


def mine(content, **extra):
    return {
        "id": "u-1",
        "name": "내 예시",
        "author": "user",
        "request": "집계해 줘",
        "files": [{"name": "a.csv", "content": content}],
        "expected": {"totals": [["한빛상사", 7340000]], "missing": []},
        "confirmed_by_user": True,
    } | extra


REAL = "거래처,상태,금액\n한빛상사,정상,7340000\n나,정상,12\n"


def test_the_owners_examples_stay_here():
    made = prepare(sample(tests=[mine(REAL)]), "sum", 2, {"tests": [{"id": "u-1", "x": 1}]}, [])
    data = check(made, made.seen)
    archive = zipfile.ZipFile(io.BytesIO(data))
    names = archive.namelist()
    assert "sum/v2/harness.json" in names or any(n.startswith("sum/v2/") for n in names)
    whole = "".join(archive.read(n).decode() for n in names)
    assert "한빛상사" not in whole and "7340000" not in whole and "u-1" not in whole
    report = json.loads(archive.read("sum/v2.report.json"))
    assert report["tests"] == [] and report["examples_left_out"] == made.left_out == 1


@pytest.mark.parametrize(
    "code",
    [f"KEY = '{FAKE_KEY}'\n", "# -----BEGIN RSA PRIVATE KEY-----\n", "U = 'db://me:pw12@host/x'\n"],
)
def test_a_credential_blocks_the_export_and_is_not_shown(code):
    made = prepare(sample(tools=tool(code + SUM_TOOL)), "sum", 1, {}, [])
    assert [b["text"] for b in made.blocked] == [""] and made.view()["blocked"]
    with pytest.raises(ServiceError):
        check(made, made.seen)


def test_real_values_in_rules_or_tools_need_a_look(tmp_path):
    folder = tmp_path / "in"
    folder.mkdir()
    (folder / "b.csv").write_bytes("업체명,금액\n두리물산,5512340\n".encode("cp949"))
    harness = sample(rules=["한빛상사는 제외한다."], tools=tool("# 두리물산 5512340\n" + SUM_TOOL))
    made = prepare(harness.model_copy(update={"tests": []}), "sum", 1, {}, [str(folder)])
    assert {r["text"] for r in made.review} == {"두리물산", "5512340"}
    with pytest.raises(ServiceError):
        check(made, None)
    assert check(made, made.seen)
    again = prepare(sample(rules=["한빛상사는 제외한다."], tests=[mine(REAL)]), "sum", 1, {}, [])
    assert {r["text"] for r in again.review} == {"한빛상사"}
    with pytest.raises(ServiceError):
        check(again, made.seen)  # agreed to something else


def test_personal_patterns_and_unreadable_folders_need_a_look(tmp_path):
    text = "담당 010-1234-5678, a.b@corp.co.kr, /Users/someone/work"
    made = prepare(sample(summary=text), "sum", 1, {}, [str(tmp_path / "gone")])
    assert {r["kind"] for r in made.review} == {"전화번호", "이메일", "이 컴퓨터의 경로"}
    assert made.unchecked == [str(tmp_path / "gone")]
    clean = prepare(sample(), "sum", 1, {}, [])
    assert clean.review == clean.unchecked == clean.blocked == [] and check(clean, None)


def test_links_in_a_linked_folder_are_not_followed(tmp_path):
    folder = tmp_path / "in"
    folder.mkdir()
    (tmp_path / "secret.csv").write_text("이름\n홍길동전\n")
    (folder / "l.csv").symlink_to(tmp_path / "secret.csv")
    made = prepare(sample(summary="홍길동전 집계"), "sum", 1, {}, [str(folder)])
    assert made.review == []


def in_folder(tmp_path, text):
    (tmp_path / "a.csv").write_text(text)
    return [str(tmp_path.resolve())]


@pytest.mark.parametrize("pad", range(50, 80, 3))
def test_a_value_is_found_however_the_file_writes_it(tmp_path, pad):
    # YAML breaks long lines and doubles the quote.
    name = "O'Brien Trading Company Limited"
    rule = "x" * pad + f": {name} is left out of every total"
    folders = in_folder(tmp_path, f"거래처,금액\n{name},1\n")
    made = prepare(sample(rules=[rule]), "sum", 1, {}, folders)
    assert name in {r["text"] for r in made.review}


@pytest.mark.parametrize(
    "text",
    [
        "한빛상사,정상,7340000\n",  # no header
        "한빛상사,정상,7340000\n가나,정상,1\n",
        '거래처,메모\n가나,"닫지 않은 따옴표\n한빛상사,x\n' + "다,yyyy\n" * 20,
        '거래처,메모\n가나다,"' + "x" * 140000 + '"\n한빛상사,x\n',
        "보고서\n거래처,금액\n한빛상사,1\n",
        "한빛상사 7340000 정상\n",
        '[{"거래처": "한빛상사", "금액": 7340000}]\n',
        '{"a": "\\ud55c\\ube5b\\uc0c1\\uc0ac"}\n{"a": "x"}\n',
        "메모\n거래처: 한빛상사, 금액: 100\n",
    ],
)
def test_odd_files_hide_no_value(tmp_path, text):
    made = prepare(sample(rules=["한빛상사는 뺀다."]), "sum", 1, {}, in_folder(tmp_path, text))
    assert "한빛상사" in {r["text"] for r in made.review}


def test_a_number_is_found_without_its_commas(tmp_path):
    folders = in_folder(tmp_path, '거래처,금액\n가나,"7,340,000"\n')
    made = prepare(sample(rules=["7340000원은 뺀다."]), "sum", 1, {}, folders)
    assert [r["text"] for r in made.review] == ["7340000"]


def test_common_words_are_named_and_need_a_look(tmp_path):
    made = prepare(
        sample(rules=["공급가액이 없으면 묻는다."]),
        "sum",
        1,
        {},
        in_folder(tmp_path, "공급가액,비고란\n1,x\n"),
    )
    assert (made.review, made.view()["words"]) == ([], ["공급가액"])
    with pytest.raises(ServiceError):
        check(made, None)
    assert check(made, made.seen)


def test_a_folder_with_too_many_values_is_reported_not_fatal(tmp_path):
    rows = "".join(f"거래처{i:06d},{i}\n" for i in range(60000))
    folders = in_folder(tmp_path, "거래처,금액\n" + rows)
    assert prepare(sample(), "sum", 1, {}, folders).unchecked == folders


def test_keys_and_passwords_next_to_korean_text():
    made = prepare(sample(rules=[f"키는{FAKE_KEY}이다"]), "sum", 1, {}, [])
    assert made.blocked
    for text in (
        "비밀번호: hunter2222",
        "password=hunter2222",
        "암호는 hunter2222",
        "token: 'abcdefgh'",
        "비밀번호는 'hunter2222'",
        "비밀번호: abcdefgh",
        "password is hunter2222",
        "pw: hunter2222",
    ):
        made = prepare(sample(rules=[text]), "sum", 1, {}, [])
        assert "비밀번호로 보이는 값" in {r["kind"] for r in made.review}, text


def test_names_of_two_letters_and_a_first_row_of_names_are_shown(tmp_path):
    folders = in_folder(tmp_path, "두리물산,담당\n삼성,김민\n")
    made = prepare(sample(rules=["삼성과 두리물산은 뺀다. 김민은 묻는다."]), "sum", 1, {}, folders)
    assert set(made.words) >= {"삼성", "김민", "두리물산"}


def test_the_same_values_in_two_folders_count_once(tmp_path):
    rows = "거래처,금액\n" + "".join(f"거래처{i:06d},{i}\n" for i in range(26000))
    folders = []
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
        folders += in_folder(tmp_path / name, rows)
    assert prepare(sample(), "sum", 1, {}, folders).unchecked == []


@pytest.mark.parametrize("pad", range(40, 80, 2))
def test_a_skill_description_with_dashes_can_be_exported(pad):
    text = "가: " + "x" * pad + " --- more words that continue the description of this skill"
    prepare(sample(skills=[{"name": "alpha", "description": text, "body": "b"}]), "sum", 1, {}, [])


def test_large_folders_and_long_strings_are_checked_quickly(tmp_path):
    rows = "거래처,금액\n" + "".join(f"상호{i:06d}주식회사,{i}\n" for i in range(49000))
    body = "규칙을 설명하는 문장이다. " * 1200
    skills = [{"name": f"s{i}", "description": "d", "body": body[:19000]} for i in range(20)]
    tools = tool("X = '" + "a" * 50000 + "'\n" + SUM_TOOL)
    began = time.monotonic()
    made = prepare(sample(skills=skills, tools=tools), "sum", 1, {}, in_folder(tmp_path, rows))
    assert made.unchecked == [] and time.monotonic() - began < 10


def test_times_are_not_taken_for_names(tmp_path):
    folders = in_folder(tmp_path, "이름표,시작\n가나다,09:30\n라마바,12:10\n")
    assert prepare(sample(rules=["09:00부터 12:00까지만 센다."]), "sum", 1, {}, folders).words == []


@pytest.mark.parametrize(
    "number",
    ["2012345678", "1987654321", "200512349876", "2001-12-345678", "2012300", "20261224093000"],
)
def test_a_long_number_that_starts_like_a_year_is_not_a_date(tmp_path, number):
    folders = in_folder(tmp_path, f"거래처,계좌\n가나,{number}\n")
    made = prepare(sample(rules=[f"{number} 계좌는 뺀다."]), "sum", 1, {}, folders)
    assert [r["text"] for r in made.review] == [number]


@pytest.mark.parametrize(
    "date",
    [
        "2026-12-24",
        "2026.12.24.",
        "2026/1/2",
        "20261224",
        "202612",
        "2026년 12월 24일",
        "2026년 12월",
    ]
    + ["2026-12-24 09:30", "20261224 09:30", "2026-12-24T09:30:15"],
)
def test_dates_are_not_taken_for_private_values(tmp_path, date):
    folders = in_folder(tmp_path, f"거래처,날짜\n가나,{date}\n")
    assert prepare(sample(rules=[f"{date} 이후만 센다."]), "sum", 1, {}, folders).review == []


def test_the_owner_is_shown_everything_that_seen_stands_for(tmp_path):
    names = [f"거래처이름{n:03d}" for n in range(60)]
    long = "password=" + "x1" * 60
    folders = in_folder(tmp_path, "거래처\n" + "\n".join(names) + "\n")
    code = "# " + " ".join(names) + f"\n# {long}\n" + SUM_TOOL
    view = prepare(sample(tools=tool(code)), "sum", 1, {}, folders).view()
    assert {*names, long} <= {r["text"] for r in view["review"]}


def test_a_file_that_is_not_text_does_not_hide_the_others(tmp_path):
    (tmp_path / "b.xlsx").write_bytes(b"PK\x03\x04\xff\xfe\x00\x81")
    (tmp_path / "c.csv").write_bytes(b"a" * (2 * 1024 * 1024 + 1))
    folders = in_folder(tmp_path, "거래처,금액\n한빛상사,1\n")
    made = prepare(sample(rules=["한빛상사는 뺀다."]), "sum", 1, {}, folders)
    assert "한빛상사" in {r["text"] for r in made.review}
    assert made.unchecked == [f"{folders[0]}/b.xlsx", f"{folders[0]}/c.csv"]
    with pytest.raises(ServiceError):
        check(made, None)
