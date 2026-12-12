"""新人の教育（アラームの説明・クイズ）のテスト（src/cnc/training.py）。"""

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from src.cnc.collector import CncError, FakeCollector
from src.cnc.models import AlarmGuide
from src.cnc.training import explain_alarm, make_quiz, normalize_code
from src.server import mcp
from src.tools import cnc

GUIDES_CSV = (
    "code,title,cause,action,signals,steps,caution,escalate\n"
    "PS0010,不正な G コード,原因A,対処A,,プログラムを開く;該当ブロックを確認する,機械を動かさない,直せなければ班長に連絡\n"
    "SV0401,V レディ OFF,原因B,対処B,,,,\n"
    "OT0506,ソフトリミット超過,原因C,対処C,,,,\n"
)
TYPES_CSV = "type,name,description\nPS,プログラム・操作のアラーム,プログラムの誤りや操作の誤りで出る\n"


def test_normalize_code():
    assert normalize_code("ps 10") == ("PS0010", "PS")
    assert normalize_code("SV0401") == ("SV0401", "SV")
    assert normalize_code("あいう") == ("あいう", "")


def test_explain_alarm(reference_files):
    reference_files(alarms=GUIDES_CSV, types=TYPES_CSV)
    r = explain_alarm("ps10")
    assert r.found is True
    assert r.code == "PS0010"
    assert r.explanation.type_info.name == "プログラム・操作のアラーム"
    assert r.explanation.guide.steps == ["プログラムを開く", "該当ブロックを確認する"]
    assert "PS: プログラム・操作のアラーム。プログラムの誤りや操作の誤りで出る。" in r.text
    assert "1. プログラムを開く\n2. 該当ブロックを確認する" in r.text
    assert "## 安全上の注意\n機械を動かさない" in r.text
    assert "## 自分で対応せず連絡するとき\n直せなければ班長に連絡" in r.text
    assert r.notes == []


def test_explain_alarm_missing_fields(reference_files):
    reference_files(alarms=GUIDES_CSV, types=TYPES_CSV)
    r = explain_alarm("SV0401")
    assert "SV 系のアラームです（種別の説明は未登録です）。" in r.text
    assert "判断に迷ったら、作業を止めて先輩や保全担当に連絡してください。" in r.text
    assert any("caution" in n for n in r.notes)


def test_explain_unknown_alarm(reference_files):
    reference_files(alarms=GUIDES_CSV, types=TYPES_CSV)
    r = explain_alarm("PS9999")
    assert r.found is False
    assert "解説はまだ登録されていません" in r.text
    assert any("推測で断定しない" in n for n in r.notes)


def guides() -> dict[str, AlarmGuide]:
    return {
        f"PS{i:04d}": AlarmGuide(title=f"内容{i}", cause=f"原因{i}", action=f"対処{i}") for i in range(1, 7)
    }


def test_quiz_prefers_frequent_and_has_correct_answers():
    g = guides()
    questions, notes = make_quiz(g, ["PS0005", "PS0003", "XX0001"], 4, seed=1)
    assert [q.code for q in questions[:2]] == ["PS0005", "PS0003"]
    assert len(questions) == 4 and notes == []
    for i, q in enumerate(questions):
        assert 2 <= len(q.choices) <= 4 and len(set(q.choices)) == len(q.choices)
        field = "cause" if i % 2 == 0 else "action"  # 原因と対処を交互に問う
        assert q.choices[q.answer - 1] == getattr(g[q.code], field)
    assert questions[0].question == "PS0005（内容5）の主な原因はどれ？"
    assert questions[1].question == "PS0003（内容3）が出たときの対処はどれ？"


def test_quiz_is_reproducible_with_seed():
    a, _ = make_quiz(guides(), [], 3, seed=42)
    b, _ = make_quiz(guides(), [], 3, seed=42)
    assert a == b


def test_quiz_needs_two_guides():
    questions, notes = make_quiz({"PS0001": AlarmGuide(title="t", cause="c", action="a")}, [], 3)
    assert questions == []
    assert "2 件以上必要" in notes[0]


async def test_quiz_tool_uses_history(reference_files):
    reference_files(alarms=GUIDES_CSV)
    fake = FakeCollector()  # 履歴に SV0401 がある
    cnc.set_collector(fake)
    try:
        result = await mcp.call_tool("cnc_training_quiz", {"count": 2, "seed": 1})
        data = result.structured_content
        assert data["frequent_codes"] == ["SV0401"]
        assert data["questions"][0]["code"] == "SV0401"
        assert any("ダミーデータ" in n for n in data["notes"])
    finally:
        cnc.set_collector(None)


async def test_quiz_tool_without_collector(reference_files):
    reference_files(alarms=GUIDES_CSV)

    class Down(FakeCollector):
        def read_alarm_counts(self, since, until=None):
            raise CncError("接続できません")

    cnc.set_collector(Down())
    try:
        data = (await mcp.call_tool("cnc_training_quiz", {"count": 3})).structured_content
        assert data["count"] == 3
        assert data["source"] is None
        assert any("履歴を読めないため" in n for n in data["notes"])
    finally:
        cnc.set_collector(None)


async def test_explain_tool(reference_files):
    reference_files(alarms=GUIDES_CSV, types=TYPES_CSV)
    data = (await mcp.call_tool("cnc_explain_alarm", {"alarm_code": "PS0010"})).structured_content
    assert data["found"] is True
    assert data["text"].startswith("# PS0010 のアラーム（新人向けの説明）")


async def test_explain_tool_rejects_empty():
    with pytest.raises(ToolError):
        await mcp.call_tool("cnc_explain_alarm", {"alarm_code": ""})
