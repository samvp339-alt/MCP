"""アラームの自動調査と、引き継ぎ・日報の集計のテスト（src/cnc/analysis.py）。"""

from datetime import datetime, timedelta, timezone

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from src.cnc.analysis import fmt_duration, investigate_alarms, make_shift_report
from src.cnc.collector import CncError, FakeCollector, HttpCollector
from src.cnc.models import Alarm, AlarmEvent, SpindleStats
from src.server import mcp
from src.tools import cnc

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 12, 10, 0, 0, tzinfo=JST)


def at(minutes_ago: float) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).isoformat(timespec="seconds")


def event(code: str, occurred: float, cleared: float | None, axis: str | None = None, message: str = "MSG") -> AlarmEvent:
    return AlarmEvent(
        type=code[:2], number=int(code[2:]), code=code, message=message, axis=axis,
        occurred_at=at(occurred), cleared_at=None if cleared is None else at(cleared), active=cleared is None,
    )


@pytest.fixture
def fake():
    collector = FakeCollector()
    collector.alarms = [Alarm(type="PS", number=10, code="PS0010", message="IMPROPER G-CODE")]
    collector.alarm_events = [
        event("PS0010", 10, None, message="IMPROPER G-CODE"),  # 発生中
        event("PS0010", 120, 110, message="IMPROPER G-CODE"),
        event("PS0010", 600, 590, message="IMPROPER G-CODE"),
        event("PS0010", 60 * 24 * 3, 60 * 24 * 3 - 5, message="IMPROPER G-CODE"),  # 3 日前
        event("SV0401", 60 * 24 * 30, 60 * 24 * 30 - 5),  # 調査期間（7 日）より前
    ]
    collector.spindles = [("S1", 0), ("S2", 0)]
    collector.spindle_stats = [
        SpindleStats(name="S1", samples=100, min_rpm=0, max_rpm=1500, avg_rpm=600.0,
                     first_at=at(480), last_at=at(0), running_samples=40, avg_running_rpm=1500.0),
    ]
    return collector


# ---------------------------------------------------------------------------
# 自動調査
# ---------------------------------------------------------------------------


def test_investigate_active_alarm_with_history(fake):
    result = investigate_alarms(fake, now=NOW)
    assert result.count == 1
    inv = result.investigations[0]
    assert inv.active is True
    assert inv.occurred_at == at(10)
    assert inv.duration_seconds == 600
    assert inv.count_24h == 3
    assert inv.count_7d == 4
    assert inv.previous_at == at(120)
    assert any("繰り返し発生" in f for f in inv.findings)
    assert any("解説が未登録" in f for f in inv.findings)
    assert result.spindle_summary.startswith("主軸はすべて停止しています。")
    assert "S1 1500 min^-1" in result.spindle_summary
    assert result.report.startswith("# アラーム調査: PS0010 IMPROPER G-CODE")
    assert "ダミーデータです" in result.report
    assert any("ダミーデータ" in n for n in result.notes)


def test_investigate_reads_related_signals(fake, reference_files):
    reference_files(
        alarms="code,title,cause,action,signals\nPS0010,不正な G コード,原因A,対処A,X8.4;*ESP;R100;未登録の信号\n",
        signals="address,bit,name,comment\nX8,4,*ESP,非常停止\n",
    )
    fake.pmc_memory = {"X": {8: 0b0001_0000}, "R": {100: 7}}
    inv = investigate_alarms(fake, now=NOW).investigations[0]
    assert inv.alarm.guide.signals == ["X8.4", "*ESP", "R100", "未登録の信号"]
    by_target = {s.target: s for s in inv.signals}
    assert (by_target["X8.4"].name, by_target["X8.4"].state) == ("*ESP", "ON")
    assert (by_target["*ESP"].label, by_target["*ESP"].state) == ("X0008.4", "ON")
    assert (by_target["R100"].value, by_target["R100"].state) == (7, None)
    assert by_target["未登録の信号"].error is not None
    assert "信号 X0008.4 *ESP: ON。" in inv.findings
    assert "- 対処: 対処A" in investigate_alarms(fake, now=NOW).report


def test_investigate_past_alarm_by_code(fake):
    fake.alarms = []
    result = investigate_alarms(fake, "ps 0010", now=NOW)
    inv = result.investigations[0]
    assert inv.active is False
    assert inv.occurred_at == at(10)  # 履歴上は最新（FakeCollector なので発生中のまま）
    assert any("今は発生していません" in n for n in result.notes)


def test_investigate_without_alarms(fake):
    fake.alarms = []
    result = investigate_alarms(fake, now=NOW)
    assert result.count == 0
    assert "現在アラームは発生していません。" in result.notes
    assert investigate_alarms(fake, "OT0506", now=NOW).notes[-1].startswith("OT0506 は発生しておらず")


def test_investigate_without_history(fake):
    class NoHistory(FakeCollector):
        def read_alarm_history(self, since, limit):
            raise CncError("HISTORY_DISABLED: 履歴の記録が無効です")

        def read_spindle_history(self, since, spindle, limit, until=None):
            raise CncError("HISTORY_DISABLED: 履歴の記録が無効です")

    collector = NoHistory()
    inv = investigate_alarms(collector, now=NOW).investigations[0]
    assert inv.count_24h is None and inv.occurred_at is None
    result = investigate_alarms(collector, now=NOW)
    assert any("履歴を読めないため" in n for n in result.notes)


def test_investigate_alarm_not_yet_in_history(fake):
    fake.alarm_events = []  # 収集ツールがまだ記録していない
    inv = investigate_alarms(fake, now=NOW).investigations[0]
    assert (inv.count_24h, inv.count_7d) == (1, 1)
    assert "直近 7 日間では初めての発生です。" in inv.findings


# ---------------------------------------------------------------------------
# 引き継ぎ・日報
# ---------------------------------------------------------------------------


def test_shift_report_aggregates_period(fake):
    fake.alarm_events = [
        event("PS0010", 10, None, message="IMPROPER G-CODE"),  # 発生中（10 分）
        event("PS0010", 120, 110, message="IMPROPER G-CODE"),  # 10 分
        event("PS0010", 300, 290, message="IMPROPER G-CODE"),  # 10 分
        event("SV0401", 115, 100),  # PS0010 と 5 分重なる（15 分）
        event("OT0506", 500, 470, axis="1"),  # 期間（8 時間 = 480 分）の前から続いていた → 20 分だけ数える
        event("OT0506", 900, 890, axis="1"),  # 期間外
    ]
    r = make_shift_report(fake, 8, now=NOW)
    assert r.period_start == at(480)
    by_code = {a.code: a for a in r.alarms}
    assert [a.code for a in r.alarms] == ["PS0010", "SV0401", "OT0506"]
    assert (by_code["PS0010"].count, by_code["PS0010"].total_seconds, by_code["PS0010"].active) == (3, 1800, True)
    assert (by_code["OT0506"].count, by_code["OT0506"].total_seconds) == (0, 600)
    assert r.alarm_occurrences == 4
    # 10 + (120〜100 の 20 分。PS と SV の重なり) + 10 + 10（OT）= 50 分
    assert r.alarm_seconds == 50 * 60
    assert r.highlights[0] == "発生中のアラーム: PS0010 IMPROPER G-CODE（12/12 09:50 から 10 分）。"
    assert "PS0010 IMPROPER G-CODE が 3 回発生しています（繰り返し発生）。" in r.highlights
    assert "S1 は記録の 40% で回転していました（最大 1500 min^-1）。" in r.highlights
    assert r.spindles[0].running_ratio == 0.4
    assert "| PS0010 | IMPROPER G-CODE | 3 | 30 分 | 12/12 09:50（発生中） |" in r.report


def test_shift_report_without_events(fake):
    fake.alarms = []
    fake.alarm_events = []
    fake.spindle_stats = []
    r = make_shift_report(fake, 24, now=NOW)
    assert r.highlights == [
        "期間中のアラームはありませんでした。",
        "期間中の主軸回転数の記録がありません（収集ツールが止まっていた可能性があります）。",
    ]


def test_fmt_duration():
    assert [fmt_duration(s) for s in (5, 60, 3599, 3600, 3720)] == ["5 秒", "1 分", "59 分", "1 時間 0 分", "1 時間 2 分"]


def test_shift_report_through_collector(collector_with_history):
    """収集ツール（HTTP + SQLite）の実データで集計できる。"""
    base_url, backend, server = collector_with_history
    server.record_once()
    server.record_once()
    r = make_shift_report(HttpCollector(base_url, timeout=5), 1)
    assert r.source == "fake"
    assert r.spindles and r.spindles[0].running_ratio is not None
    assert r.active_alarms


# ---------------------------------------------------------------------------
# MCP ツール
# ---------------------------------------------------------------------------


@pytest.fixture
def tool_fake(fake):
    cnc.set_collector(fake)
    yield fake
    cnc.set_collector(None)


async def test_tools_return_structured_results(tool_fake):
    result = await mcp.call_tool("cnc_investigate_alarms", {})
    assert not result.is_error
    assert result.structured_content["investigations"][0]["alarm"]["code"] == "PS0010"

    result = await mcp.call_tool("cnc_shift_report", {"hours": 24})
    assert not result.is_error
    assert result.structured_content["report"].startswith("# 引き継ぎ・日報")


async def test_shift_report_tool_reports_missing_history(tool_fake):
    class NoHistory(FakeCollector):
        def read_alarm_history(self, since, limit):
            raise CncError("HISTORY_DISABLED: 履歴の記録が無効です")

    cnc.set_collector(NoHistory())
    with pytest.raises(ToolError, match="HISTORY_DISABLED"):
        await mcp.call_tool("cnc_shift_report", {})


# ---------------------------------------------------------------------------
# コードの表記ゆれ・発生回数
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("code", ["PS10", "ps 10", "PS0010", " ps0010 "])
def test_investigate_normalizes_alarm_code(fake, code):
    """「PS10」でも、発生中の PS0010 を調べる（発生していないと誤って答えない）。"""
    result = investigate_alarms(fake, code, now=NOW)
    assert result.count == 1
    assert result.investigations[0].alarm.code == "PS0010"


def test_investigate_normalizes_past_alarm_code(fake):
    result = investigate_alarms(fake, "sv401", now=NOW)  # 調査期間（7 日）より前なので見つからない
    assert result.count == 0
    assert "SV0401 は発生しておらず" in result.notes[-1]


def test_investigate_counts_are_not_limited_by_history_limit(fake):
    """履歴 API が件数の上限で古い記録を返さなくても、回数は収集ツールの集計（SQL）を使う。"""

    class Truncated(FakeCollector):
        def read_alarm_history(self, since, limit):
            return super().read_alarm_history(since, limit)[:1]  # 最新の 1 件だけ

    collector = Truncated()
    collector.alarms, collector.alarm_events = fake.alarms, fake.alarm_events
    inv = investigate_alarms(collector, now=NOW).investigations[0]
    assert inv.count_24h == 3
    assert inv.count_7d == 4
    assert inv.occurred_at == at(10)


def test_investigate_warns_when_counts_fall_back_to_truncated_history(fake, monkeypatch):
    from src.cnc import analysis

    class NoCounts(FakeCollector):
        def read_alarm_counts(self, since, until=None):
            raise CncError("NOT_FOUND: 不明なパスです")

    monkeypatch.setattr(analysis, "HISTORY_LIMIT", 2)
    collector = NoCounts()
    collector.alarms, collector.alarm_events = fake.alarms, fake.alarm_events
    result = investigate_alarms(collector, now=NOW)
    assert any("実際より少ない" in n for n in result.notes)
    assert result.investigations[0].count_7d is not None  # 履歴から数えた回数は出す
