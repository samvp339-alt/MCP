"""収集ツールの履歴（SQLite・HTTP API）と、MCP → HTTP の履歴ツールのテスト。"""

import json
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import urlopen

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from cnc_collector.backends import BackendError
from cnc_collector.history import HistoryStore
from src.cnc.collector import HttpCollector
from src.server import mcp
from src.tools import cnc

T1 = "2026-11-30T09:00:00+09:00"
T2 = "2026-11-30T09:00:10+09:00"
T3 = "2026-11-30T09:00:20+09:00"
SINCE = "2026-11-30T00:00:00+09:00"


def alarm(code: str, axis=None) -> dict:
    return {"type": code[:2], "number": int(code[2:]), "code": code, "message": f"MSG {code}", "axis": axis}


def get(url: str) -> tuple[int, dict]:
    try:
        with urlopen(url, timeout=5) as res:
            return res.status, json.load(res)
    except HTTPError as e:
        return e.code, json.load(e)


# ---------------------------------------------------------------------------
# HistoryStore
# ---------------------------------------------------------------------------


@pytest.fixture
def store():
    s = HistoryStore(":memory:")
    yield s
    s.close()


def test_alarm_occurrence_and_clear(store):
    store.record_alarms([alarm("PS0010")], T1)
    store.record_alarms([alarm("PS0010"), alarm("OT0506", "1")], T2)  # PS0010 は継続、OT0506 が発生
    store.record_alarms([alarm("OT0506", "1")], T3)  # PS0010 が解除
    events = {e["code"]: e for e in store.alarm_events(SINCE, 10)}
    assert len(events) == 2  # 継続中は 1 行のまま
    assert events["PS0010"]["occurred_at"] == T1
    assert events["PS0010"]["cleared_at"] == T3
    assert events["OT0506"]["cleared_at"] is None


def test_same_code_different_axis_is_separate(store):
    store.record_alarms([alarm("OT0506", "1"), alarm("OT0506", "2")], T1)
    assert len(store.alarm_events(SINCE, 10)) == 2


def test_active_alarm_returned_even_if_older_than_since(store):
    store.record_alarms([alarm("SV0401")], "2026-11-01T00:00:00+09:00")
    events = store.alarm_events(SINCE, 10)
    assert [e["code"] for e in events] == ["SV0401"]


def test_spindle_stats_and_samples(store):
    store.record_spindles([{"name": "S1", "actual_rpm": 0}, {"name": "S2", "actual_rpm": 100}], T1)
    store.record_spindles([{"name": "S1", "actual_rpm": 1200}, {"name": "S2", "actual_rpm": 100}], T2)
    store.record_spindles([{"name": "S1", "actual_rpm": 900}, {"name": "S2", "actual_rpm": 100}], T3)
    result = store.spindle_history(SINCE, "S1", limit=2)
    assert result["stats"] == [
        {"name": "S1", "samples": 3, "min_rpm": 0, "max_rpm": 1200, "avg_rpm": 700.0, "first_at": T1, "last_at": T3,
         "running_samples": 2, "avg_running_rpm": 1050.0}
    ]
    # 最近の 2 件を古い順で返す
    assert [s["actual_rpm"] for s in result["samples"]] == [1200, 900]


def test_purge_keeps_active_alarms(store):
    old = "2020-01-01T00:00:00+09:00"
    store.record_alarms([alarm("PS0010"), alarm("SV0401")], old)
    store.record_alarms([alarm("SV0401")], "2020-01-02T00:00:00+09:00")  # PS0010 は解除済み
    store.record_spindles([{"name": "S1", "actual_rpm": 1}], old)
    store.purge(retention_days=30)
    assert [e["code"] for e in store.alarm_events("2000-01-01T00:00:00+09:00", 10)] == ["SV0401"]
    assert store.spindle_history("2000-01-01T00:00:00+09:00", None, 10)["stats"] == []


# ---------------------------------------------------------------------------
# 定期記録と HTTP API
# ---------------------------------------------------------------------------


def test_record_once_and_history_api(collector_with_history):
    url, backend, server = collector_with_history
    server.record_once()
    backend.alarms = []  # 両方解除
    server.record_once()

    status, body = get(f"{url}/history/alarms?since={quote(SINCE)}")
    assert status == 200
    assert {e["code"] for e in body["events"]} == {"PS0010", "OT0506"}
    assert all(e["cleared_at"] for e in body["events"])

    status, body = get(f"{url}/history/spindles?since={quote(SINCE)}&name=S1")
    assert status == 200
    assert body["stats"][0]["samples"] == 2


def test_record_once_survives_cnc_error(collector_with_history):
    url, backend, server = collector_with_history

    def broken():
        raise BackendError("cnc_rdalmmsg2 failed: EW_SOCKET (-16)", "EW_SOCKET")

    backend.read_alarms = broken
    server.record_once()  # 例外にならない
    server.record_once()
    assert get(f"{url}/health")[0] == 200


def test_health_reports_history(collector_with_history):
    url, _, _ = collector_with_history
    _, body = get(f"{url}/health")
    assert body["history"]["enabled"] is True


@pytest.mark.parametrize("query", ["", "since=yesterday", f"since={quote(SINCE)}&limit=0"])
def test_history_bad_request(collector_with_history, query):
    url, _, _ = collector_with_history
    status, body = get(f"{url}/history/alarms?{query}")
    assert status == 400


def test_history_disabled_returns_503(collector_service):
    url, _ = collector_service
    status, body = get(f"{url}/history/alarms?since={quote(SINCE)}")
    assert status == 503
    assert body["error"]["code"] == "HISTORY_DISABLED"


# ---------------------------------------------------------------------------
# MCP → HTTP → 収集ツール（履歴）
# ---------------------------------------------------------------------------


@pytest.fixture
def via_http_history(collector_with_history):
    url, backend, server = collector_with_history
    cnc.set_collector(HttpCollector(url, timeout=5))
    yield backend, server
    cnc.set_collector(None)


async def test_alarm_history_via_http(via_http_history):
    backend, server = via_http_history
    server.record_once()
    data = (await mcp.call_tool("cnc_read_alarm_history", {"hours": 1})).structured_content
    assert data["count"] == 2
    assert all(e["active"] for e in data["events"])


async def test_spindle_history_via_http(via_http_history):
    backend, server = via_http_history
    server.record_once()
    data = (await mcp.call_tool("cnc_read_spindle_history", {"minutes": 5})).structured_content
    assert {s["name"] for s in data["stats"]} == {"S1", "S2"}


async def test_history_disabled_error_has_hint(collector_service):
    url, _ = collector_service
    cnc.set_collector(HttpCollector(url, timeout=5))
    try:
        with pytest.raises(ToolError, match=r"HISTORY_DISABLED.*--db を指定して起動"):
            await mcp.call_tool("cnc_read_alarm_history", {})
    finally:
        cnc.set_collector(None)


async def test_cnc_error_has_next_step_hint(collector_service):
    url, backend = collector_service

    def broken():
        raise BackendError("cnc_allclibhndl3 failed: EW_SOCKET (-16)", "EW_SOCKET")

    backend.read_alarms = broken
    cnc.set_collector(HttpCollector(url, timeout=5))
    try:
        with pytest.raises(ToolError, match="FOCAS 通信（ポート 8193）が有効か確認"):
            await mcp.call_tool("cnc_read_alarms", {})
    finally:
        cnc.set_collector(None)


# ---------------------------------------------------------------------------
# 収集ツールが止まらないこと
# ---------------------------------------------------------------------------


def test_service_actions_survive_db_error(caplog):
    """DB のロック・ディスク不足などで記録や削除に失敗しても、serve_forever() を抜けない。"""
    import sqlite3

    from cnc_collector.api import make_server
    from cnc_collector.backends import FakeBackend

    history = HistoryStore(":memory:")
    server = make_server(FakeBackend(), "127.0.0.1", 0, history, record_interval=0.001, retention_days=1)
    try:
        def locked(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        history.record_spindles = locked
        history.purge = locked
        server.service_actions()  # 例外にならない
        server._next_record = 0.0
        server.service_actions()
        # 同じエラーのトレースバックは 1 回だけ（record と purge で 1 回ずつ）
        assert sum("に失敗しました" in r.getMessage() for r in caplog.records) == 2
    finally:
        server.server_close()
        history.close()


def test_idle_connection_does_not_block_collector(monkeypatch):
    """要求を送ってこない接続があっても、タイムアウトで切って次の要求に応答する。"""
    import socket
    import threading

    from cnc_collector.api import CollectorHandler, make_server
    from cnc_collector.backends import FakeBackend

    assert CollectorHandler.timeout is not None and 0 < CollectorHandler.timeout <= 10  # 既定でタイムアウトがある
    monkeypatch.setattr(CollectorHandler, "timeout", 0.5)  # テストを速くするため短くする
    server = make_server(FakeBackend(), "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    idle = socket.create_connection(("127.0.0.1", server.server_port))  # 何も送らない
    try:
        status, body = get(f"http://127.0.0.1:{server.server_port}/health")
        assert status == 200
        assert body["status"] == "ok"
    finally:
        idle.close()
        server.shutdown()
        server.server_close()
