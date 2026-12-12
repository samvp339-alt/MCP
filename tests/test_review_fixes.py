"""レビュー指摘（必ず直す 1〜3）の修正のテスト。

1. 通知プロセスが想定外のエラーで止まらない
2. CNC を読めない間の時間をアラームの発生時間に入れない（区切りと続き）
3. CNC に接続できない間、収集ツールが接続待ちでふさがらない
"""

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import src.notifier as notifier_module
from cnc_collector.backends import RECONNECT_BACKOFF_MAX, BackendError, FocasBackend
from cnc_collector.focas import EW_SOCKET, FocasError
from cnc_collector.history import HistoryStore
from src.cnc.analysis import investigate_alarms, make_shift_report
from src.cnc.collector import FakeCollector
from src.cnc.models import Alarm, AlarmEvent
from src.notifier import Notifier

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 12, 10, 0, 0, tzinfo=JST)


def ts(minutes_ago: float) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).isoformat(timespec="seconds")


def alarm_dict(code: str, axis=None) -> dict:
    return {"type": code[:2], "number": int(code[2:]), "code": code, "message": f"MSG {code}", "axis": axis}


# ---------------------------------------------------------------------------
# 1. 通知プロセス
# ---------------------------------------------------------------------------


class ListSink:
    def __init__(self):
        self.sent = []

    def send(self, kind, title, body, at):
        self.sent.append((kind, title, body))


def test_tick_survives_unexpected_error(caplog):
    class Broken(FakeCollector):
        broken = True

        def read_alarms(self):
            if self.broken:
                raise KeyError("alarms")  # 収集ツールの応答の形が想定と違う など
            return super().read_alarms()

    collector = Broken()
    collector.alarms = []
    sink = ListSink()
    n = Notifier(collector, [sink], clock=lambda: NOW)
    n.tick()
    n.tick()
    assert sum("想定外のエラー" in r.message for r in caplog.records) == 1  # 同じエラーは 1 回だけ
    collector.broken = False
    n.tick()  # 回復（起動直後扱い）
    collector.alarms = [Alarm(type="PS", number=10, code="PS0010", message="IMPROPER G-CODE")]
    n.tick()
    assert len(sink.sent) == 1


def test_alarm_is_notified_even_if_investigation_fails(monkeypatch):
    def boom(*a, **kw):
        raise ValueError("bad data")

    monkeypatch.setattr(notifier_module, "investigate_alarms", boom)
    collector = FakeCollector()
    collector.alarms = []
    sink = ListSink()
    n = Notifier(collector, [sink], clock=lambda: NOW)
    n.tick()
    collector.alarms = [Alarm(type="SV", number=401, code="SV0401", message="V READY OFF", axis="1")]
    n.tick()
    kind, title, body = sink.sent[0]
    assert kind == "alarm_SV0401"
    assert "- SV0401 V READY OFF（軸 1）" in body
    assert "自動調査に失敗した" in body
    n.tick()
    assert len(sink.sent) == 1  # 続いているだけなので再通知しない


def test_report_error_does_not_block_alarm_check(monkeypatch):
    def boom(*a, **kw):
        raise ValueError("bad data")

    monkeypatch.setattr(notifier_module, "make_shift_report", boom)
    collector = FakeCollector()
    collector.alarms = []
    sink = ListSink()
    clock = {"now": NOW.replace(hour=7, minute=59)}
    from datetime import time

    n = Notifier(collector, [sink], report_times=[time(8)], clock=lambda: clock["now"])
    clock["now"] = NOW.replace(hour=8, minute=1)
    collector.alarms = [Alarm(type="PS", number=10, code="PS0010", message="X")]
    n.tick()  # 起動直後（通知しない）
    collector.alarms.append(Alarm(type="OT", number=506, code="OT0506", message="Y"))
    n.tick()
    assert [k for k, _, _ in sink.sent] == ["alarm_OT0506"]


# ---------------------------------------------------------------------------
# 2. 読めない間の区切りと続き（収集ツールの履歴）
# ---------------------------------------------------------------------------


def test_mark_unreadable_and_continue():
    store = HistoryStore(":memory:")
    store.record_alarms([alarm_dict("PS0010")], ts(60))
    store.record_alarms([alarm_dict("PS0010")], ts(50))  # 最後に読めた時刻
    assert store.mark_unreadable() == 1
    store.record_alarms([alarm_dict("PS0010")], ts(20))  # 読めるようになっても出ている
    events = store.alarm_events(ts(120), 10)
    assert [(e["occurred_at"], e["cleared_at"], e["interrupted"], e["continued"]) for e in events] == [
        (ts(20), None, False, True),
        (ts(60), ts(50), True, False),
    ]
    # 続きのあとに解除され、また出たら、それは新しい発生
    store.record_alarms([], ts(10))
    store.record_alarms([alarm_dict("PS0010")], ts(5))
    assert store.alarm_events(ts(120), 10)[0]["continued"] is False


def test_restart_closes_open_alarms(tmp_path):
    path = str(tmp_path / "h.db")
    store = HistoryStore(path)
    store.record_alarms([alarm_dict("SV0401", "1")], ts(60))
    store.record_alarms([alarm_dict("SV0401", "1")], ts(55))
    store.close()  # 収集ツールが止まる（アラームは発生中のまま）

    store = HistoryStore(path)  # 再起動
    e = store.alarm_events(ts(120), 10)[0]
    assert (e["cleared_at"], e["interrupted"]) == (ts(55), True)
    store.record_alarms([alarm_dict("SV0401", "1")], ts(1))
    assert store.alarm_events(ts(120), 10)[0]["continued"] is True
    store.close()


def test_migrates_old_database(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE alarm_events (id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL, type TEXT NOT NULL,"
        " number INTEGER NOT NULL, message TEXT NOT NULL, axis TEXT, occurred_at TEXT NOT NULL, cleared_at TEXT);"
        f"INSERT INTO alarm_events (code, type, number, message, occurred_at) VALUES ('PS0010','PS',10,'M','{ts(30)}');"
    )
    conn.commit()
    conn.close()
    store = HistoryStore(str(path))
    e = store.alarm_events(ts(60), 10)[0]
    # 最後に読めた時刻が分からないので、発生時刻で区切る（発生時間 0）
    assert (e["cleared_at"], e["interrupted"], e["continued"]) == (ts(30), True, False)
    store.close()


def test_record_once_marks_unreadable_once(collector_with_history, monkeypatch):
    base_url, backend, server = collector_with_history
    server.record_once()  # PS0010 / OT0506 が発生中
    calls = []
    original = server.history.mark_unreadable
    monkeypatch.setattr(server.history, "mark_unreadable", lambda: calls.append(1) or original())

    def fail():
        raise BackendError("EW_SOCKET", "EW_SOCKET")

    monkeypatch.setattr(backend, "read_alarms", fail)
    server.record_once()
    server.record_once()
    assert calls == [1]  # 読めなくなったときに 1 回だけ
    assert all(e["cleared_at"] for e in server.history.alarm_events("2000-01-01T00:00:00+09:00", 10))


# ---------------------------------------------------------------------------
# 2. 読めない間の区切りと続き（集計・調査）
# ---------------------------------------------------------------------------


def ev(code, occurred, cleared, interrupted=False, continued=False) -> AlarmEvent:
    return AlarmEvent(
        type=code[:2], number=int(code[2:]), code=code, message="MSG",
        occurred_at=ts(occurred), cleared_at=None if cleared is None else ts(cleared),
        active=cleared is None, interrupted=interrupted, continued=continued,
    )


@pytest.fixture
def gap_collector():
    """PS0010 が 60 分前に出て、50〜20 分前は CNC を読めず、読めるようになっても出ている。"""
    c = FakeCollector()
    c.alarms = [Alarm(type="PS", number=10, code="PS0010", message="MSG")]
    c.alarm_events = [ev("PS0010", 20, None, continued=True), ev("PS0010", 60, 50, interrupted=True)]
    return c


def test_shift_report_excludes_unreadable_time(gap_collector):
    r = make_shift_report(gap_collector, 8, now=NOW)
    ps = r.alarms[0]
    assert (ps.count, ps.total_seconds) == (1, 30 * 60)  # 発生は 1 回、時間は 10 分 + 20 分
    assert r.alarm_seconds == 30 * 60
    assert r.highlights[0] == "発生中のアラーム: PS0010 MSG（12/12 09:00 から 30 分）。"
    assert any("CNC を読めなかった時間があります" in n for n in r.notes)


def test_investigation_follows_chain(gap_collector):
    inv = investigate_alarms(gap_collector, now=NOW).investigations[0]
    assert inv.occurred_at == ts(60)
    assert inv.duration_seconds == 30 * 60
    assert (inv.count_24h, inv.count_7d, inv.previous_at) == (1, 1, None)
    assert any("CNC を読めなかった時間があります" in f for f in inv.findings)


# ---------------------------------------------------------------------------
# 3. 接続できない間の再接続の待ち
# ---------------------------------------------------------------------------


class FakeLib:
    def __init__(self):
        self.connects = 0
        self.up = False
        self.fail_handle_once = False

    def connect(self, host, port, timeout):
        self.connects += 1
        if not self.up:
            raise FocasError("cnc_allclibhndl3", EW_SOCKET)
        return 1

    def read_pmc_range(self, handle, adr_type, data_type, start, size, count):
        if self.fail_handle_once:
            self.fail_handle_once = False
            raise FocasError("pmc_rdpmcrng", EW_SOCKET)
        return bytes([7]) * (size * count)

    def disconnect(self, handle):
        pass


@pytest.fixture
def backend():
    lib = FakeLib()
    b = FocasBackend("unused.dll", "192.0.2.1", 8193, 10, lib=lib)
    clock = {"t": 1000.0}
    b._clock = lambda: clock["t"]
    return b, lib, clock


def test_connect_failure_is_not_retried_and_backs_off(backend):
    b, lib, clock = backend
    with pytest.raises(BackendError) as e:
        b.read_pmc("R", 0, "byte", 1)
    assert lib.connects == 1  # 接続の失敗はその場で再試行しない（待ち時間が倍にならない）
    assert e.value.code == "EW_SOCKET"

    with pytest.raises(BackendError, match="再接続を待っています") as e:
        b.read_pmc("R", 0, "byte", 1)
    assert lib.connects == 1  # 待ち時間中は接続を試さない（すぐ返す）
    assert e.value.code == "EW_SOCKET"  # MCP 側の「次にすること」の案内が出るように

    waits = []
    for _ in range(6):
        clock["t"] = b._retry_at
        before = clock["t"]
        with pytest.raises(BackendError):
            b.read_pmc("R", 0, "byte", 1)
        waits.append(b._retry_at - before)
    assert waits == [10, 20, 30, 30, 30, 30]  # 倍々で、上限は RECONNECT_BACKOFF_MAX
    assert RECONNECT_BACKOFF_MAX == 30

    lib.up = True
    clock["t"] = b._retry_at
    assert b.read_pmc("R", 0, "byte", 1) == [7]
    assert b._backoff == 0  # 接続できたら待ち時間を戻す


def test_lost_handle_reconnects_once(backend):
    b, lib, clock = backend
    lib.up = True
    assert b.read_pmc("R", 0, "byte", 1) == [7]
    lib.fail_handle_once = True  # 使用中のハンドルで通信エラー
    assert b.read_pmc("R", 0, "byte", 1) == [7]
    assert lib.connects == 2


def test_slow_communication_error_is_not_retried(backend):
    """タイムアウトまで待ってからの通信エラーでは、その場で再接続しない（CNC_TIMEOUT の 2 倍かからない）。"""
    b, lib, clock = backend
    lib.up = True
    assert b.read_pmc("R", 0, "byte", 1) == [7]

    def slow_fail(*args):
        clock["t"] += 10  # CNC_TIMEOUT 待ってから失敗
        raise FocasError("pmc_rdpmcrng", EW_SOCKET)

    lib.read_pmc_range = slow_fail
    with pytest.raises(BackendError) as e:
        b.read_pmc("R", 0, "byte", 1)
    assert e.value.code == "EW_SOCKET"
    assert lib.connects == 1  # 再接続していない
    assert b._handle is None  # 次の要求で接続し直す

    del lib.read_pmc_range  # 元に戻す（クラスのメソッド）
    assert b.read_pmc("R", 0, "byte", 1) == [7]
    assert lib.connects == 2


@pytest.mark.parametrize("slow", [False, True])
def test_handle_is_freed_after_communication_error(backend, slow):
    """通信エラーになったハンドルは cnc_freelibhndl で解放してから捨てる（DLL 側にハンドルを残さない）。"""
    b, lib, clock = backend
    lib.up = True
    assert b.read_pmc("R", 0, "byte", 1) == [7]
    freed = []
    lib.disconnect = freed.append

    if slow:
        def fail(*args):
            clock["t"] += 10
            raise FocasError("pmc_rdpmcrng", EW_SOCKET)

        lib.read_pmc_range = fail
        with pytest.raises(BackendError):
            b.read_pmc("R", 0, "byte", 1)
    else:
        lib.fail_handle_once = True
        assert b.read_pmc("R", 0, "byte", 1) == [7]  # 解放して再接続し、読み直す
    assert freed == [1]


def test_free_failure_does_not_hide_read_error(backend):
    b, lib, clock = backend
    lib.up = True
    b.read_pmc("R", 0, "byte", 1)

    def broken_free(handle):
        raise OSError("access violation")

    def fail(*args):
        clock["t"] += 10
        raise FocasError("pmc_rdpmcrng", EW_SOCKET)

    lib.disconnect = broken_free
    lib.read_pmc_range = fail
    with pytest.raises(BackendError) as e:
        b.read_pmc("R", 0, "byte", 1)
    assert e.value.code == "EW_SOCKET"  # 解放の失敗ではなく、読み取りのエラーを返す
    assert b._handle is None
