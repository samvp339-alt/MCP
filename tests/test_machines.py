"""複数の機械（CNC_MACHINES）のテスト: 設定の読み込み・機械の選択・一覧・報告文・通知。"""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from mcp.server.mcpserver.exceptions import ToolError

import src.cnc.collector as collector_module
from src.cnc.analysis import investigate_alarms, make_shift_report
from src.cnc.collector import CncError, FakeCollector, HttpCollector, create_collectors, parse_machines
from src.cnc.models import Alarm, AlarmEvent
from src.notifier import Notifier, machine_state_path, run_round
from src.server import machines_section, mcp
from src.tools import cnc

JST = timezone(timedelta(hours=9))
T0 = datetime(2026, 12, 12, 7, 0, 0, tzinfo=JST)
PS0010 = Alarm(type="PS", number=10, code="PS0010", message="IMPROPER G-CODE")


class BrokenCollector(FakeCollector):
    def read_alarms(self):
        raise CncError("CNC データ収集ツールに接続できません（2号機: http://127.0.0.1:8801）")


@pytest.fixture
def two_machines():
    machines = {"1号機": FakeCollector("1号機"), "2号機": FakeCollector("2号機")}
    machines["2号機"].alarms = []
    cnc.set_collectors(machines)
    yield machines
    cnc.set_collectors(None)


async def call(name: str, args: dict | None = None):
    return await mcp.call_tool(name, args or {})


# ---------------------------------------------------------------------------
# 設定（CNC_MACHINES）
# ---------------------------------------------------------------------------


def test_parse_machines():
    text = "1号機=http://127.0.0.1:8800, 2号機 = http://127.0.0.1:8801\n"
    assert parse_machines(text) == [("1号機", "http://127.0.0.1:8800"), ("2号機", "http://127.0.0.1:8801")]
    assert parse_machines("") == []


@pytest.mark.parametrize(
    "text, message",
    [
        ("http://127.0.0.1:8800", "書き方が不正"),
        ("1号機=", "書き方が不正"),
        ("1号機=http://a:8800,１号機=http://b:8801", "同じ機械名"),  # 全角・半角の違いは同じ名前
    ],
)
def test_parse_machines_errors(text, message):
    with pytest.raises(CncError, match=message):
        parse_machines(text)


def test_create_collectors(monkeypatch):
    monkeypatch.setattr(
        collector_module, "settings",
        replace(collector_module.settings, cnc_collector="http", cnc_machines="1号機=http://127.0.0.1:8800,2号機=http://127.0.0.1:8801"),
    )
    collectors = create_collectors()
    assert list(collectors) == ["1号機", "2号機"]
    assert isinstance(collectors["2号機"], HttpCollector)
    assert collectors["2号機"].base_url == "http://127.0.0.1:8801"
    assert collectors["2号機"].machine == "2号機"


def test_create_collectors_single_machine_has_no_name(monkeypatch):
    monkeypatch.setattr(collector_module, "settings", replace(collector_module.settings, cnc_collector="fake", cnc_machines=""))
    collectors = create_collectors()
    assert list(collectors) == [""]
    assert collectors[""].machine == ""


def test_error_message_names_the_machine():
    collector = HttpCollector("http://127.0.0.1:9", timeout=1, machine="2号機")
    with pytest.raises(CncError, match=r"2号機: http://127.0.0.1:9"):
        collector.read_alarms()


# ---------------------------------------------------------------------------
# 機械の選択
# ---------------------------------------------------------------------------


async def test_machine_is_required_when_several(two_machines):
    with pytest.raises(ToolError, match=r"2 台登録されています（1号機、2号機）.*cnc_list_machines"):
        await call("cnc_read_alarms")


async def test_machine_name_is_normalized(two_machines):
    result = await call("cnc_read_alarms", {"machine": "１号機"})  # 全角の数字
    assert not result.is_error, result.content[0].text
    assert result.structured_content["machine"] == "1号機"
    assert result.structured_content["count"] == 2

    result = await call("cnc_read_status", {"machine": "2号機"})
    assert result.structured_content["machine"] == "2号機"
    assert result.structured_content["alarm_count"] == 0


async def test_unknown_machine(two_machines):
    with pytest.raises(ToolError, match=r"「3号機」は登録されていません。登録されている機械: 1号機、2号機"):
        await call("cnc_read_status", {"machine": "3号機"})


async def test_single_machine_does_not_need_name():
    cnc.set_collector(FakeCollector())
    try:
        result = await call("cnc_read_status")
        assert not result.is_error
        assert result.structured_content["machine"] == ""
    finally:
        cnc.set_collector(None)


async def test_every_cnc_tool_accepts_machine(two_machines):
    for name, args in [
        ("cnc_read_status", {}),
        ("cnc_read_alarms", {}),
        ("cnc_read_spindle_speed", {}),
        ("cnc_read_pmc", {"address": "R0"}),
        ("cnc_read_alarm_history", {}),
        ("cnc_read_spindle_history", {}),
        ("cnc_investigate_alarms", {}),
        ("cnc_detect_trends", {}),
    ]:
        result = await call(name, {**args, "machine": "1号機"})
        assert not result.is_error, (name, result.content[0].text)
        assert result.structured_content["machine"] == "1号機", name


# ---------------------------------------------------------------------------
# 一覧
# ---------------------------------------------------------------------------


async def test_list_machines(two_machines):
    two_machines["3号機"] = BrokenCollector("3号機")
    result = await call("cnc_list_machines")
    assert not result.is_error, result.content[0].text
    data = result.structured_content
    assert data["count"] == 3
    by_name = {m["machine"]: m for m in data["machines"]}
    assert by_name["1号機"]["alarm_count"] == 2
    assert by_name["1号機"]["alarms"][1] == "OT0506 POSITIVE OVERTRAVEL(SOFT 1)（軸 1）"
    assert by_name["2号機"]["alarm_count"] == 0
    assert by_name["3号機"]["reachable"] is False
    assert "2号機: http://127.0.0.1:8801" in by_name["3号機"]["error"]
    assert data["summary"].startswith("3 台中、アラームが出ているのは 1 台（1号機: 2 件）")
    assert "読めない機械が 1 台（3号機）" in data["summary"]
    assert any("ダミーデータ" in n for n in data["notes"])


# ---------------------------------------------------------------------------
# 報告文・案内
# ---------------------------------------------------------------------------


def test_reports_name_the_machine():
    collector = FakeCollector("1号機")
    collector.alarm_events = []
    inv = investigate_alarms(collector, now=T0)
    assert inv.machine == "1号機"
    assert inv.report.startswith("# アラーム調査 1号機: PS0010 IMPROPER G-CODE ほか 1 件")
    report = make_shift_report(collector, 8, now=T0)
    assert report.report.startswith("# 引き継ぎ・日報 1号機（")


def test_instructions_list_machines():
    section = machines_section(["1号機", "2号機"])
    assert "1号機、2号機" in section
    assert "cnc_list_machines" in section
    assert machines_section([]) == ""


async def test_quiz_counts_all_machines(two_machines, reference_files):
    reference_files(
        alarms="code,title,cause,action\nPS0010,a,原因A,対処A\nSV0401,b,原因B,対処B\nOT0506,c,原因C,対処C\n"
    )
    def events(*codes):
        at = (datetime.now(JST) - timedelta(days=1)).isoformat(timespec="seconds")
        return [
            AlarmEvent(type=c[:2], number=int(c[2:]), code=c, message=c, occurred_at=at, cleared_at=at, active=False)
            for c in codes
        ]

    # 1号機は PS0010 が 2 回、2号機は SV0401 が 2 回と PS0010 が 1 回 → 合計で PS0010 が最も多い
    two_machines["1号機"].alarm_events = events("PS0010", "PS0010")
    two_machines["2号機"].alarm_events = events("SV0401", "SV0401", "PS0010")
    result = await call("cnc_training_quiz", {"days": 30, "count": 1})
    assert not result.is_error, result.content[0].text
    assert result.structured_content["frequent_codes"] == ["PS0010", "SV0401"]

    # 機械を指定したら、その機械だけで数える
    result = await call("cnc_training_quiz", {"days": 30, "count": 1, "machine": "2号機"})
    assert result.structured_content["frequent_codes"] == ["SV0401", "PS0010"]


# ---------------------------------------------------------------------------
# 通知
# ---------------------------------------------------------------------------


class ListSink:
    def __init__(self):
        self.sent = []

    def send(self, kind, title, body, at):
        self.sent.append((kind, title))


class DownSink:
    """止まっている送り先（送るたびにタイムアウトする想定）。"""

    def __init__(self):
        self.calls = 0

    def send(self, kind, title, body, at):
        self.calls += 1
        raise TimeoutError("timed out")

    def __str__(self):
        return "webhook:down"


def _notifiers(sinks, failed_sinks=None):
    machines = []
    for name in ("1号機", "2号機"):
        c = FakeCollector(name)
        c.alarms = []
        c.alarm_events = []
        machines.append(c)
    shared = set() if failed_sinks is None else failed_sinks
    return machines, [Notifier(c, sinks, clock=lambda: T0, failed_sinks=shared) for c in machines]


def test_notifications_name_the_machine():
    sink = ListSink()
    machines, notifiers = _notifiers([sink])
    run_round(notifiers)
    machines[1].alarms = [PS0010]
    run_round(notifiers)
    assert len(sink.sent) == 1
    kind, title = sink.sent[0]
    assert kind == "2号機_alarm_PS0010"
    assert title == "[ダミー] アラーム発生 2号機: PS0010 IMPROPER G-CODE"


def test_down_sink_is_tried_once_per_round_across_machines():
    down = DownSink()
    machines, notifiers = _notifiers([down])
    run_round(notifiers)
    for c in machines:
        c.alarms = [PS0010]
    run_round(notifiers)
    assert down.calls == 1  # 2 台目の通知は送らずに再送待ちにする
    assert sum(len(n.pending) for n in notifiers) == 2


def test_machine_state_path():
    assert machine_state_path("data/notifier_state.json", "").name == "notifier_state.json"
    assert machine_state_path("data/notifier_state.json", "1号機 A/B").name == "notifier_state_1号機_A_B.json"
