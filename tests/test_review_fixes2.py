"""レビュー指摘（直すべき 5〜8）の修正のテスト。

5. 監視の停止・再開の通知
6. 履歴の時刻を UTC で保存する（オフセットの違う時刻を正しく比べる・以前の DB を変換する）
7. アラームの回数を収集ツールが SQL で数える（件数の上限に左右されない）
8. 収集ツールと MCP（streamable-http）の Bearer トークン認証
"""

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from cnc_collector.api import make_server
from cnc_collector.backends import FakeBackend
from cnc_collector.history import HistoryStore
from src.cnc.collector import CncError, FakeCollector, HttpCollector
from src.cnc.models import AlarmEvent
from src.cnc.trends import detect_trends
from src.http_auth import BearerAuth, check_http_settings, protect
from src.notifier import Notifier

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 12, 10, 0, 0, tzinfo=JST)


def alarm_dict(code: str) -> dict:
    return {"type": code[:2], "number": int(code[2:]), "code": code, "message": f"MSG {code}", "axis": None}


# ---------------------------------------------------------------------------
# 5. 監視の停止・再開
# ---------------------------------------------------------------------------


class ListSink:
    def __init__(self):
        self.sent = []

    def send(self, kind, title, body, at):
        self.sent.append((kind, title, body))


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


def test_monitor_down_and_up():
    class Flaky(FakeCollector):
        down = False

        def read_alarms(self):
            if self.down:
                raise CncError("CNC データ収集ツールに接続できません")
            return super().read_alarms()

    collector = Flaky()
    collector.alarms = []
    sink, clock = ListSink(), Clock()
    n = Notifier(collector, [sink], clock=clock, down_after=300)
    n.tick()
    collector.down = True
    for _ in range(30):  # 最初に失敗してから 300 秒たつまでは知らせない
        clock.now += timedelta(seconds=10)
        n.tick()
    assert sink.sent == []
    clock.now += timedelta(seconds=10)
    n.tick()
    assert [k for k, _, _ in sink.sent] == ["monitor_down"]
    assert "12/12 10:00 から" in sink.sent[0][2]
    for _ in range(10):  # 何度も送らない
        clock.now += timedelta(seconds=10)
        n.tick()
    assert len(sink.sent) == 1

    collector.down = False
    clock.now += timedelta(seconds=10)
    n.tick()
    kind, title, body = sink.sent[1]
    assert kind == "monitor_up"
    assert "（6 分）" in body  # 10:00:10 〜 10:07:00


def test_short_outage_is_not_notified():
    class Flaky(FakeCollector):
        down = False

        def read_alarms(self):
            if self.down:
                raise CncError("x")
            return super().read_alarms()

    collector = Flaky()
    collector.alarms = []
    sink, clock = ListSink(), Clock()
    n = Notifier(collector, [sink], clock=clock, down_after=300)
    n.tick()
    collector.down = True
    clock.now += timedelta(seconds=60)
    n.tick()
    collector.down = False
    clock.now += timedelta(seconds=10)
    n.tick()
    assert sink.sent == []  # 停止を知らせていなければ、再開も知らせない


# ---------------------------------------------------------------------------
# 6. UTC で保存する
# ---------------------------------------------------------------------------


def test_history_stored_in_utc_and_returned_local(tmp_path):
    path = str(tmp_path / "h.db")
    store = HistoryStore(path)
    store.record_alarms([alarm_dict("PS0010")], "2026-12-12T10:00:00+09:00")
    store.record_spindles([{"name": "S1", "actual_rpm": 100}], "2026-12-12T10:00:00+09:00")
    raw = sqlite3.connect(path).execute("SELECT occurred_at FROM alarm_events").fetchone()[0]
    assert raw == "2026-12-12T01:00:00+00:00"
    e = store.alarm_events("2026-12-12T00:00:00+09:00", 10)[0]
    assert datetime.fromisoformat(e["occurred_at"]) == datetime(2026, 12, 12, 1, 0, tzinfo=timezone.utc)
    assert e["occurred_at"] == datetime(2026, 12, 12, 1, 0, tzinfo=timezone.utc).astimezone().isoformat()
    store.close()


def test_compares_times_with_different_offsets():
    """オフセットの違う時刻（夏時間の前後・タイムゾーン変更など）でも、時刻の順に比べられる。"""
    store = HistoryStore(":memory:")
    store.record_alarms([alarm_dict("PS0010")], "2026-12-12T09:00:00+09:00")  # = 00:00 UTC
    store.record_alarms([], "2026-12-12T00:30:00+00:00")
    store.record_alarms([alarm_dict("OT0506")], "2026-12-11T20:00:00-05:00")  # = 01:00 UTC
    # 文字列のままだと "2026-12-11T20..." < "2026-12-12T00..." となり、OT0506 が落ちてしまう
    codes = [e["code"] for e in store.alarm_events("2026-12-12T00:45:00+00:00", 10)]
    assert codes == ["OT0506"]
    counts = store.alarm_counts("2026-12-12T09:00:00+09:00")
    assert {c["code"]: c["count"] for c in counts} == {"PS0010": 1, "OT0506": 1}


def test_migrates_local_time_database(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE alarm_events (id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL, type TEXT NOT NULL,"
        " number INTEGER NOT NULL, message TEXT NOT NULL, axis TEXT, occurred_at TEXT NOT NULL, cleared_at TEXT);"
        "CREATE TABLE spindle_samples (recorded_at TEXT NOT NULL, name TEXT NOT NULL, actual_rpm INTEGER NOT NULL);"
        "INSERT INTO alarm_events (code, type, number, message, occurred_at, cleared_at)"
        " VALUES ('PS0010','PS',10,'M','2026-12-12T10:00:00+09:00','2026-12-12T10:05:00+09:00');"
        "INSERT INTO spindle_samples VALUES ('2026-12-12T10:00:00+09:00','S1',100);"
    )
    conn.commit()
    conn.close()
    store = HistoryStore(str(path))
    raw = sqlite3.connect(path).execute("SELECT occurred_at, cleared_at FROM alarm_events").fetchone()
    assert raw == ("2026-12-12T01:00:00+00:00", "2026-12-12T01:05:00+00:00")
    raw = sqlite3.connect(path).execute("SELECT recorded_at FROM spindle_samples").fetchone()[0]
    assert raw == "2026-12-12T01:00:00+00:00"
    store.close()
    HistoryStore(str(path)).close()  # 2 回目は変換しない
    raw = sqlite3.connect(path).execute("SELECT occurred_at FROM alarm_events").fetchone()[0]
    assert raw == "2026-12-12T01:00:00+00:00"


# ---------------------------------------------------------------------------
# 7. 回数は SQL で数える
# ---------------------------------------------------------------------------


def test_alarm_counts_are_not_limited():
    store = HistoryStore(":memory:")
    base = datetime(2026, 12, 12, 0, 0, tzinfo=JST)
    for i in range(1500):  # 履歴 API の上限（1000 件）より多い
        at = (base + timedelta(seconds=20 * i)).isoformat()
        store.record_alarms([alarm_dict("PS0010")], at)
        store.record_alarms([], (base + timedelta(seconds=20 * i + 10)).isoformat())
    counts = store.alarm_counts(base.isoformat())
    assert counts == [{"code": "PS0010", "message": "MSG PS0010", "count": 1500}]
    until = (base + timedelta(seconds=20 * 100)).isoformat()
    assert store.alarm_counts(base.isoformat(), until)[0]["count"] == 100


def test_alarm_counts_skip_continued():
    store = HistoryStore(":memory:")
    store.record_alarms([alarm_dict("SV0401")], "2026-12-12T09:00:00+09:00")
    store.mark_unreadable()
    store.record_alarms([alarm_dict("SV0401")], "2026-12-12T09:30:00+09:00")
    assert store.alarm_counts("2026-12-12T00:00:00+09:00")[0]["count"] == 1


def test_trends_use_counts_through_collector(collector_with_history):
    base_url, backend, server = collector_with_history
    store = server.history
    start = datetime.now().astimezone() - timedelta(hours=2)
    for i in range(1200):
        at = start + timedelta(seconds=5 * i)
        store.record_alarms([alarm_dict("PS0010")], at.isoformat())
        store.record_alarms([], (at + timedelta(seconds=2)).isoformat())
    r = detect_trends(HttpCollector(base_url, timeout=5), 24, 7)
    assert r.alarms[0].recent_count == 1200


def test_fake_collector_counts():
    c = FakeCollector()
    c.alarm_events = [
        AlarmEvent(type="PS", number=10, code="PS0010", message="M", occurred_at="2026-12-12T09:00:00+09:00",
                   cleared_at="2026-12-12T09:01:00+09:00", active=False),
        AlarmEvent(type="PS", number=10, code="PS0010", message="M", occurred_at="2026-12-12T09:30:00+09:00",
                   active=True, continued=True),
    ]
    assert [(x.code, x.count) for x in c.read_alarm_counts("2026-12-12T00:00:00+09:00")] == [("PS0010", 1)]


# ---------------------------------------------------------------------------
# 8. 認証
# ---------------------------------------------------------------------------


@pytest.fixture
def secured_collector():
    import threading

    server = make_server(FakeBackend(), "127.0.0.1", 0, token="s3cret")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def test_collector_requires_token(secured_collector):
    with pytest.raises(HTTPError) as e:
        urlopen(f"{secured_collector}/alarms", timeout=5)
    assert e.value.code == 401
    assert json.load(e.value)["error"]["code"] == "UNAUTHORIZED"

    req = Request(f"{secured_collector}/alarms", headers={"Authorization": "Bearer wrong"})
    with pytest.raises(HTTPError) as e:
        urlopen(req, timeout=5)
    assert e.value.code == 401

    assert HttpCollector(secured_collector, 5, token="s3cret").read_alarms()
    with pytest.raises(CncError, match="COLLECTOR_TOKEN"):
        HttpCollector(secured_collector, 5).read_alarms()


def test_collector_refuses_remote_host_without_token(monkeypatch):
    from cnc_collector.__main__ import main

    with pytest.raises(SystemExit) as e:
        main(["--backend", "fake", "--host", "0.0.0.0", "--port", "0", "--db", ""])
    assert e.value.code == 2


def test_check_http_settings():
    check_http_settings("127.0.0.1", None)
    check_http_settings("0.0.0.0", "token")
    with pytest.raises(ValueError, match="MCP_AUTH_TOKEN"):
        check_http_settings("0.0.0.0", None)


async def _call(app, headers: list[tuple[bytes, bytes]]):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await app({"type": "http", "method": "POST", "path": "/mcp", "headers": headers}, receive, send)
    return sent


async def test_bearer_auth_middleware():
    calls = []

    async def inner(scope, receive, send):
        calls.append(scope["type"])
        if scope["type"] != "http":
            return
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    app = BearerAuth(inner, "s3cret")
    sent = await _call(app, [])
    assert sent[0]["status"] == 401 and calls == []
    sent = await _call(app, [(b"authorization", b"Bearer nope")])
    assert sent[0]["status"] == 401
    sent = await _call(app, [(b"authorization", b"Bearer s3cret")])
    assert sent[0]["status"] == 200 and calls == ["http"]

    await app({"type": "lifespan"}, None, None)  # lifespan はそのまま通す
    assert calls[-1] == "lifespan"
    assert protect(inner, None) is inner


def test_create_http_app_requires_token_for_remote(monkeypatch):
    import dataclasses

    import src.server as server_module

    remote = dataclasses.replace(server_module.settings, mcp_http_host="0.0.0.0", mcp_auth_token=None)
    monkeypatch.setattr(server_module, "settings", remote)
    with pytest.raises(ValueError):
        server_module.create_http_app()
    monkeypatch.setattr(server_module, "settings", dataclasses.replace(remote, mcp_auth_token="t"))
    assert isinstance(server_module.create_http_app(), BearerAuth)
