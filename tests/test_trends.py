"""繰り返しと傾向の検出のテスト（src/cnc/trends.py）。"""

from datetime import datetime, timedelta, timezone

import pytest

from src.cnc.analysis import make_shift_report
from src.cnc.collector import FakeCollector, HttpCollector
from src.cnc.models import AlarmEvent, SpindleStats
from src.cnc.trends import detect_trends
from src.server import mcp
from src.tools import cnc

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 12, 10, 0, 0, tzinfo=JST)


def event(code: str, hours_ago: float, message: str = "MSG") -> AlarmEvent:
    occurred = NOW - timedelta(hours=hours_ago)
    return AlarmEvent(
        type=code[:2], number=int(code[2:]), code=code, message=message,
        occurred_at=occurred.isoformat(timespec="seconds"),
        cleared_at=(occurred + timedelta(minutes=1)).isoformat(timespec="seconds"), active=False,
    )


def stats(
    name: str, samples: int, running: int, avg_running: float | None, max_rpm: int, first_hours_ago: float = 24 * 8
) -> SpindleStats:
    return SpindleStats(
        name=name, samples=samples, min_rpm=0, max_rpm=max_rpm, avg_rpm=0.0,
        first_at=(NOW - timedelta(hours=first_hours_ago)).isoformat(), last_at=NOW.isoformat(),
        running_samples=running, avg_running_rpm=avg_running,
    )


@pytest.fixture
def fake():
    collector = FakeCollector()
    collector.alarms = []
    collector.alarm_events = (
        [event("SV0401", h) for h in (1, 2, 3, 5, 8, 12)]  # 直近 24 時間に 6 回、基準期間は 7 日で 7 回（1 日 1 回）
        + [event("SV0401", 25 + 24 * d) for d in range(7)]
        + [event("PS0010", h) for h in (1, 4)]  # 新規
        + [event("OT0506", h) for h in (2, 6, 20)]  # 繰り返し（基準期間も 1 日 3 回）
        + [event("OT0506", 25 + 8 * i) for i in range(21)]
        + [event("EX1000", 25 + 12 * i) for i in range(14)]  # 1 日 2 回出ていたが直近は 0 回 → 減少
        + [event("SP9999", 24 * 30)]  # 基準期間より前
    )
    collector.spindle_stats = [stats("S1", 8640, 2592, 800.0, 1600), stats("S2", 10, 0, None, 0)]
    collector.baseline_spindle_stats = [stats("S1", 60480, 36288, 1200.0, 1400), stats("S2", 60480, 0, None, 0)]
    return collector


def test_alarm_trends(fake):
    r = detect_trends(fake, 24, 7, now=NOW)
    by_code = {t.code: t for t in r.alarms}
    assert [t.code for t in r.alarms] == ["SV0401", "PS0010", "OT0506", "EX1000"]
    assert (by_code["SV0401"].kind, by_code["SV0401"].recent_count, by_code["SV0401"].baseline_avg) == ("増加", 6, 1.0)
    assert by_code["PS0010"].kind == "新規"
    assert (by_code["OT0506"].kind, by_code["OT0506"].baseline_avg) == ("繰り返し", 3.0)
    assert (by_code["EX1000"].kind, by_code["EX1000"].recent_count) == ("減少", 0)
    assert "SP9999" not in by_code
    assert "SV0401 MSG: 直近 24 時間で 6 回（過去 7 日間の平均 1.0 回の 6.0 倍）。増えています。" in r.findings


def test_spindle_trends(fake):
    r = detect_trends(fake, 24, 7, now=NOW)
    s1 = r.spindles[0]
    assert (s1.recent_running_ratio, s1.baseline_running_ratio) == (0.3, 0.6)
    assert s1.changes == [
        "S1 の回転中の割合が、過去 7 日間の 60% から 30% に下がっています。",
        "S1 の回転中の平均回転数が、過去 7 日間の 1200 から 800 min^-1（-33%）に変わっています。",
        "S1 の最大回転数 1600 min^-1 は、過去 7 日間の最大 1400 min^-1 を超えています。",
    ]
    assert [s.name for s in r.spindles] == ["S1"]  # S2 は記録が少ない
    assert any("S2 は記録が少ない" in n for n in r.notes)


def test_no_trends(fake):
    fake.alarm_events = []
    fake.baseline_spindle_stats = list(fake.spindle_stats)
    r = detect_trends(fake, 24, 7, now=NOW)
    assert r.findings == ["直近 24 時間に、過去 7 日間と比べて目立つ変化はありません。"]
    assert r.report.startswith("# 傾向（12/11 10:00 〜 12/12 10:00、過去 7 日間と比較）")


def test_short_history_note(fake):
    fake.baseline_spindle_stats = [stats("S1", 60480, 36288, 1200.0, 1400, first_hours_ago=30)]
    r = detect_trends(fake, 24, 7, now=NOW)
    assert any("基準期間（7 日間）の平均は少なめ" in n for n in r.notes)


def test_without_baseline_only_repeats(fake):
    """記録を始めたばかりで基準期間の記録がなければ、「新規」「減少」とは言わない。"""
    fake.baseline_spindle_stats = []
    r = detect_trends(fake, 24, 7, now=NOW)
    assert {t.kind for t in r.alarms} == {"繰り返し"}
    assert {t.code for t in r.alarms} == {"SV0401", "OT0506"}
    assert "SV0401 MSG: 直近 24 時間で 6 回出ています（繰り返し発生）。" in r.findings
    assert any("過去との比較はしていません" in n for n in r.notes)


def test_shift_report_includes_trends(fake):
    r = make_shift_report(fake, 24, now=NOW)
    assert any(t.startswith("SV0401 MSG:") for t in r.trends)
    assert "## 傾向（過去 7 日間と比べて）" in r.report


def test_spindle_until_through_collector(collector_with_history):
    """収集ツールの until 指定で、基準期間の記録だけを集計できる。"""
    base_url, backend, server = collector_with_history
    store = server.history
    store.record_spindles([{"name": "S1", "actual_rpm": 100}], "2026-12-01T10:00:00+09:00")
    store.record_spindles([{"name": "S1", "actual_rpm": 500}], "2026-12-12T09:00:00+09:00")
    c = HttpCollector(base_url, timeout=5)
    base, _ = c.read_spindle_history("2026-11-30T00:00:00+09:00", None, 1, until="2026-12-11T10:00:00+09:00")
    assert (base[0].samples, base[0].max_rpm) == (1, 100)
    recent, _ = c.read_spindle_history("2026-12-11T10:00:00+09:00", None, 1)
    assert (recent[0].samples, recent[0].max_rpm) == (1, 500)


async def test_detect_trends_tool(fake):
    cnc.set_collector(fake)
    try:
        result = await mcp.call_tool("cnc_detect_trends", {"hours": 24})
        assert not result.is_error
        assert result.structured_content["findings"]
    finally:
        cnc.set_collector(None)
