"""状態まとめ・結果の補足・アラーム解説・PMC 信号名・履歴ツールのテスト（MCP 側、FakeCollector）。"""

import os
import time

import pytest

from src.cnc.collector import FakeCollector
from src.server import mcp
from src.tools import cnc


@pytest.fixture
def fake():
    collector = FakeCollector()
    cnc.set_collector(collector)
    yield collector
    cnc.set_collector(None)


async def call(name: str, args: dict | None = None) -> dict:
    result = await mcp.call_tool(name, args or {})
    assert not result.is_error, result.content[0].text
    return result.structured_content


# ---------------------------------------------------------------------------
# 状態まとめ・notes
# ---------------------------------------------------------------------------


async def test_status_summary(fake):
    data = await call("cnc_read_status")
    assert data["alarm_count"] == 2
    # 運転状態 → アラーム → 主軸 の順
    assert data["summary"].startswith("自動運転中（MEM）、O1234 を実行中、送り 1500 mm/min、主軸負荷 S1 35%、S2 0%。")
    assert "アラームが 2 件発生しています（PS0010 IMPROPER G-CODE、" in data["summary"]
    assert data["operation"]["run"]["name"] == "STRT"
    assert "S1 1200 min^-1（回転中）" in data["summary"]
    assert "S2 0 min^-1（停止）" in data["summary"]


async def test_status_without_alarms(fake):
    fake.alarms = []
    data = await call("cnc_read_status")
    assert "。アラームは発生していません。" in data["summary"]
    assert "現在アラームは発生していません。" in data["notes"]


async def test_fake_source_note_on_every_cnc_tool(fake):
    for name, args in [
        ("cnc_read_status", {}),
        ("cnc_read_alarms", {}),
        ("cnc_read_spindle_speed", {}),
        ("cnc_read_pmc", {"address": "R0"}),
        ("cnc_read_alarm_history", {}),
        ("cnc_read_spindle_history", {}),
    ]:
        data = await call(name, args)
        assert data["source"] == "fake"
        assert any("ダミーデータ" in n for n in data["notes"]), name


# ---------------------------------------------------------------------------
# アラーム解説
# ---------------------------------------------------------------------------


async def test_alarm_guide_attached(fake, reference_files):
    reference_files(alarms="code,title,cause,action\nPS0010,不正な G コード,原因A,対処A\n")
    data = await call("cnc_read_alarms")
    assert data["alarms"][0]["guide"] == {
        "title": "不正な G コード", "cause": "原因A", "action": "対処A",
        "signals": [], "steps": [], "caution": "", "escalate": "",
    }
    assert data["alarms"][1]["guide"] is None
    assert any("推測で断定しない" in n for n in data["notes"])  # 解説のないアラームがある


async def test_alarm_guide_read_from_shift_jis(fake, reference_files):
    # Excel の「CSV（コンマ区切り）」は Shift_JIS で保存される
    reference_files(alarms="code,title,cause,action\nPS0010,不正な G コード,原因,対処\n", encoding="cp932")
    data = await call("cnc_read_alarms")
    assert data["alarms"][0]["guide"]["title"] == "不正な G コード"


async def test_alarm_guide_reloaded_when_file_changes(fake, reference_files):
    alarm_path, _ = reference_files(alarms="code,title,cause,action\nPS0010,古い,a,b\n")
    assert (await call("cnc_read_alarms"))["alarms"][0]["guide"]["title"] == "古い"
    alarm_path.write_text("code,title,cause,action\nPS0010,新しい,a,b\n", encoding="utf-8")
    future = time.time() + 5
    os.utime(alarm_path, (future, future))  # 更新時刻を確実に変える
    assert (await call("cnc_read_alarms"))["alarms"][0]["guide"]["title"] == "新しい"


# ---------------------------------------------------------------------------
# PMC 信号名
# ---------------------------------------------------------------------------

SIGNALS = """address,bit,name,comment
X8,4,*ESP,非常停止
X8.5,,SKIP,スキップ信号
R100,,生産個数,カウンタ
R101,0,HIGH_BYTE_FLAG,上位バイトのビット
X9,9,BAD,ビット範囲外
Q1,0,BAD,未対応の種別
"""


async def test_pmc_signals_with_state(fake, reference_files):
    reference_files(signals=SIGNALS)
    fake.pmc_memory = {"X": {8: 0b0010_0000}}  # ビット 5 だけ ON
    data = await call("cnc_read_pmc", {"address": "X8"})
    signals = data["values"][0]["signals"]
    assert [(s["name"], s["bit"], s["state"]) for s in signals] == [("*ESP", 4, "OFF"), ("SKIP", 5, "ON")]


async def test_pmc_signals_across_word_bytes(fake, reference_files):
    reference_files(signals=SIGNALS)
    fake.pmc_memory = {"R": {100: 0x00, 101: 0x01}}  # R101.0 = 値のビット 8
    data = await call("cnc_read_pmc", {"address": "R100", "data_type": "word"})
    signals = {s["name"]: s for s in data["values"][0]["signals"]}
    assert signals["生産個数"]["state"] is None  # アドレス全体の名前
    assert signals["HIGH_BYTE_FLAG"]["state"] == "ON"


async def test_invalid_signal_rows_are_skipped(fake, reference_files):
    reference_files(signals=SIGNALS)
    data = await call("cnc_find_pmc_signal", {"keyword": "BAD"})
    assert data["count"] == 0


async def test_find_pmc_signal(reference_files):
    reference_files(signals=SIGNALS)
    data = await call("cnc_find_pmc_signal", {"keyword": "非常停止"})
    assert data["signals"] == [
        {"address": "X0008", "bit": 4, "name": "*ESP", "comment": "非常停止", "state": None}
    ]
    # アドレスでも、大文字小文字を区別せずに探せる
    assert (await call("cnc_find_pmc_signal", {"keyword": "x0008.5"}))["signals"][0]["name"] == "SKIP"
    assert (await call("cnc_find_pmc_signal", {"keyword": "*esp"}))["count"] == 1


async def test_find_pmc_signal_not_found_note(reference_files):
    reference_files(signals=SIGNALS)
    data = await call("cnc_find_pmc_signal", {"keyword": "クーラント"})
    assert data["count"] == 0
    assert "ユーザーに確認" in data["notes"][0]


# ---------------------------------------------------------------------------
# 履歴（FakeCollector）
# ---------------------------------------------------------------------------


async def test_alarm_history(fake, reference_files):
    reference_files(alarms="code,title,cause,action\nSV0401,V レディ OFF,原因,対処\n")
    data = await call("cnc_read_alarm_history", {"hours": 48})
    assert data["count"] == 1
    event = data["events"][0]
    assert event["code"] == "SV0401"
    assert event["active"] is False
    assert event["guide"]["title"] == "V レディ OFF"


async def test_alarm_history_empty_note(fake):
    fake.alarm_events = []
    data = await call("cnc_read_alarm_history", {"hours": 3})
    assert "直近 3 時間にアラームの記録はありません。" in data["notes"]


async def test_spindle_history(fake):
    data = await call("cnc_read_spindle_history", {"minutes": 30, "spindle": "S1", "limit": 2})
    assert data["stats"][0]["max_rpm"] == 1200
    assert len(data["samples"]) == 2
    assert any("最近の 2 件だけ" in n for n in data["notes"])


async def test_spindle_history_empty_note(fake):
    data = await call("cnc_read_spindle_history", {"spindle": "S9"})
    assert data["stats"] == []
    assert any("記録がありません" in n for n in data["notes"])
