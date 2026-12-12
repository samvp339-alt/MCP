"""通知プロセスのテスト（src/notifier.py）。"""

import json
import threading
from datetime import datetime, time, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from src.cnc.collector import CncError, FakeCollector
from src.cnc.models import Alarm
from src.notifier import FileSink, Notifier, WebhookSink, next_report_at, parse_report_times, report_hours

JST = timezone(timedelta(hours=9))
T0 = datetime(2026, 12, 12, 7, 0, 0, tzinfo=JST)

PS0010 = Alarm(type="PS", number=10, code="PS0010", message="IMPROPER G-CODE")
SV0401 = Alarm(type="SV", number=401, code="SV0401", message="IMPROPER V_READY OFF", axis="1")


class ListSink:
    def __init__(self):
        self.sent = []

    def send(self, kind, title, body, at):
        self.sent.append((kind, title, body))


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now += timedelta(**kw)


@pytest.fixture
def fake():
    collector = FakeCollector()
    collector.alarms = []
    collector.alarm_events = []
    return collector


def make(fake, **kw):
    sink = ListSink()
    clock = Clock(T0)
    notifier = Notifier(fake, [sink], clock=clock, **kw)
    return notifier, sink, clock


def test_notifies_new_alarm_once(fake):
    notifier, sink, clock = make(fake, cooldown=300)
    notifier.tick()
    assert sink.sent == []

    fake.alarms = [PS0010]
    clock.advance(seconds=10)
    notifier.tick()
    assert len(sink.sent) == 1
    kind, title, body = sink.sent[0]
    assert kind == "alarm_PS0010"
    assert title == "[ダミー] アラーム発生: PS0010 IMPROPER G-CODE"
    assert body.startswith("# [ダミー] アラーム発生")

    clock.advance(seconds=10)
    notifier.tick()  # 続いているだけ
    assert len(sink.sent) == 1


def test_cooldown_for_flapping_alarm(fake):
    notifier, sink, clock = make(fake, cooldown=300)
    notifier.tick()
    for _ in range(3):  # 出たり消えたりする
        fake.alarms = [PS0010]
        clock.advance(seconds=10)
        notifier.tick()
        fake.alarms = []
        clock.advance(seconds=10)
        notifier.tick()
    assert len(sink.sent) == 1

    clock.advance(seconds=300)
    fake.alarms = [PS0010]
    notifier.tick()
    assert len(sink.sent) == 2


def test_only_new_alarms_in_notification(fake):
    fake.alarms = [PS0010]
    notifier, sink, clock = make(fake)
    notifier.tick()  # 起動時に出ていたものは通知しない
    assert sink.sent == []
    fake.alarms = [PS0010, SV0401]
    notifier.tick()
    kind, title, body = sink.sent[0]
    assert kind == "alarm_SV0401"
    assert "PS0010" not in body


def test_notify_existing(fake):
    fake.alarms = [PS0010, SV0401]
    notifier, sink, _ = make(fake, notify_existing=True)
    notifier.tick()
    assert sink.sent[0][1].endswith("ほか 1 件")


def test_collector_down_then_recovers(fake):
    class Flaky(FakeCollector):
        down = True

        def read_alarms(self):
            if self.down:
                raise CncError("接続できません")
            return super().read_alarms()

    collector = Flaky()
    collector.alarms = []
    notifier, sink, _ = make(collector)
    notifier.tick()
    notifier.tick()
    collector.down = False
    notifier.tick()
    collector.alarms = [PS0010]
    notifier.tick()
    assert len(sink.sent) == 1


def test_sink_failure_does_not_stop(fake):
    class Broken:
        def send(self, *a):
            raise OSError("書けません")

    sink = ListSink()
    notifier = Notifier(fake, [Broken(), sink], clock=Clock(T0))
    notifier.tick()
    fake.alarms = [PS0010]
    notifier.tick()
    assert len(sink.sent) == 1


# ---------------------------------------------------------------------------
# 定時の引き継ぎ・日報
# ---------------------------------------------------------------------------


def test_parse_report_times():
    assert parse_report_times("20:00, 08:00,08:00") == [time(8), time(20)]
    assert parse_report_times("") == []
    with pytest.raises(ValueError):
        parse_report_times("8時")


def test_report_hours_and_next():
    times = [time(8), time(17), time(20)]
    assert report_hours(times, time(8)) == 12
    assert report_hours(times, time(17)) == 9
    assert report_hours(times, time(20)) == 3
    assert report_hours([time(8)], time(8)) == 24
    assert next_report_at(times, T0) == T0.replace(hour=8)
    assert next_report_at(times, T0.replace(hour=21)) == (T0 + timedelta(days=1)).replace(hour=8)
    assert next_report_at([], T0) is None


def test_scheduled_report(fake):
    notifier, sink, clock = make(fake, report_times=[time(8), time(20)])
    notifier.tick()
    assert sink.sent == []
    clock.now = T0.replace(hour=8, minute=0, second=30)
    notifier.tick()
    assert len(sink.sent) == 1
    kind, title, body = sink.sent[0]
    assert kind == "report"
    assert title == "[ダミー] 引き継ぎ・日報（12/11 20:00 〜 12/12 08:00）"
    clock.advance(seconds=10)
    notifier.tick()
    assert len(sink.sent) == 1  # 次は 20:00


def test_scheduled_report_retries_after_failure(fake):
    class NoHistory(FakeCollector):
        fail = True

        def read_alarm_history(self, since, limit):
            if self.fail:
                raise CncError("HISTORY_DISABLED")
            return super().read_alarm_history(since, limit)

    collector = NoHistory()
    collector.alarms = []
    notifier, sink, clock = make(collector, report_times=[time(8)])
    clock.now = T0.replace(hour=8, minute=1)
    notifier.tick()
    assert sink.sent == []
    collector.fail = False
    clock.advance(minutes=1)
    notifier.tick()
    assert len(sink.sent) == 1


# ---------------------------------------------------------------------------
# 送り先
# ---------------------------------------------------------------------------


def test_file_sink(tmp_path):
    FileSink(tmp_path / "reports").send("alarm_PS0010", "t", "# 本文", T0)
    files = list((tmp_path / "reports").iterdir())
    assert [f.name for f in files] == ["20261212_070000_alarm_PS0010.md"]
    assert files[0].read_text(encoding="utf-8") == "# 本文\n"


@pytest.fixture
def webhook_server():
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers["Content-Length"])
            received.append(json.loads(self.rfile.read(length)))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/hook", received
    server.shutdown()
    server.server_close()


def test_webhook_text(webhook_server):
    url, received = webhook_server
    WebhookSink(url, "text").send("report", "タイトル", "# タイトル\n本文", T0)
    assert received == [{"text": "# タイトル\n本文"}]


def test_webhook_teams(webhook_server):
    url, received = webhook_server
    WebhookSink(url, "teams").send("report", "タイトル", "# タイトル\n本文", T0)
    card = received[0]["attachments"][0]["content"]
    assert card["type"] == "AdaptiveCard"
    assert [b["text"] for b in card["body"]] == ["タイトル", "本文"]


def test_webhook_format_validation():
    with pytest.raises(ValueError):
        WebhookSink("http://example.invalid", "discord")


# ---------------------------------------------------------------------------
# 送信の失敗（再送・保存）
# ---------------------------------------------------------------------------


class FlakySink:
    """fail 回だけ失敗してから送れる送り先。"""

    def __init__(self, fail):
        self.fail = fail
        self.sent = []

    def send(self, kind, title, body, at):
        if self.fail > 0:
            self.fail -= 1
            raise OSError("Webhook に届きません")
        self.sent.append((kind, title, body))

    def __str__(self):
        return "webhook:test"


def test_failed_send_is_retried(fake):
    from src.notifier import SEND_RETRY_INTERVAL

    sink = FlakySink(fail=2)
    clock = Clock(T0)
    notifier = Notifier(fake, [sink], clock=clock)
    notifier.tick()
    fake.alarms = [PS0010]
    notifier.tick()  # 1 回目は失敗
    assert sink.sent == [] and len(notifier.pending) == 1

    clock.advance(seconds=SEND_RETRY_INTERVAL - 1)
    notifier.tick()  # まだ再送の時刻ではない
    assert sink.fail == 1
    clock.advance(seconds=1)
    notifier.tick()  # 2 回目も失敗。次は間隔を伸ばす
    assert sink.sent == [] and notifier.pending[0].attempts == 2
    clock.advance(seconds=SEND_RETRY_INTERVAL * 2)
    notifier.tick()  # 3 回目で送れる
    assert len(sink.sent) == 1
    assert sink.sent[0][0] == "alarm_PS0010"
    assert notifier.pending == []


def test_give_up_saves_to_failed_dir(fake, tmp_path, caplog):
    from src.notifier import SEND_MAX_ATTEMPTS, SEND_RETRY_INTERVAL

    sink = FlakySink(fail=100)
    clock = Clock(T0)
    notifier = Notifier(fake, [sink], clock=clock, failed_dir=tmp_path / "failed")
    notifier.tick()
    fake.alarms = [PS0010]
    notifier.tick()
    for _ in range(SEND_MAX_ATTEMPTS):
        clock.advance(seconds=SEND_RETRY_INTERVAL * SEND_MAX_ATTEMPTS)
        notifier.tick()
    assert notifier.pending == []
    files = list((tmp_path / "failed").iterdir())
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    assert "送信できなかった通知です" in text and "PS0010" in text
    assert any(r.levelname == "ERROR" and "あきらめました" in r.getMessage() for r in caplog.records)


def test_flush_pending_saves_unsent(fake, tmp_path):
    notifier = Notifier(fake, [FlakySink(fail=100)], clock=Clock(T0), failed_dir=tmp_path / "failed")
    notifier.send("report", "日報", "# 日報", T0)
    assert notifier.flush_pending() is False
    assert len(list((tmp_path / "failed").iterdir())) == 1
    assert notifier.pending == []


# ---------------------------------------------------------------------------
# 再通知を抑える時間は (コード, 軸) ごと
# ---------------------------------------------------------------------------


def test_cooldown_is_per_axis(fake):
    sv_axis2 = SV0401.model_copy(update={"axis": "2"})
    notifier, sink, clock = make(fake, cooldown=300)
    notifier.tick()
    fake.alarms = [SV0401]
    notifier.tick()
    fake.alarms = []
    notifier.tick()
    fake.alarms = [sv_axis2]  # 同じコードで別の軸。5 分以内でも通知する
    clock.advance(seconds=30)
    notifier.tick()
    assert len(sink.sent) == 2
    assert "軸 2" in sink.sent[1][2]

    fake.alarms = []
    notifier.tick()
    fake.alarms = [SV0401]  # 同じ軸の出たり消えたりは抑える
    clock.advance(seconds=30)
    notifier.tick()
    assert len(sink.sent) == 2


# ---------------------------------------------------------------------------
# 定時を逃したときの日報
# ---------------------------------------------------------------------------


def test_missed_report_is_sent_after_restart(fake, tmp_path):
    from src.notifier import previous_report_at

    state = tmp_path / "state.json"
    times = [time(8), time(20)]
    clock = Clock(T0.replace(hour=19))  # 12/12 19:00 に初めて起動
    sink = ListSink()
    Notifier(fake, [sink], report_times=times, clock=clock, state_path=state)
    assert json.loads(state.read_text(encoding="utf-8"))["last_report_at"] == "2026-12-12T19:00:00+09:00"

    # 停止していて、12/12 20:00 と 12/13 08:00 を逃し、12/13 09:00 に起動
    clock.now = (T0 + timedelta(days=1)).replace(hour=9)
    assert previous_report_at(times, clock.now) == clock.now.replace(hour=8)
    notifier = Notifier(fake, [sink], report_times=times, clock=clock, state_path=state)
    notifier.tick()
    assert len(sink.sent) == 1
    _, title, _ = sink.sent[0]
    assert "12/12 19:00 〜 12/13 09:00" in title  # 前回からの分をまとめる
    saved = json.loads(state.read_text(encoding="utf-8"))["last_report_at"]
    assert saved == "2026-12-13T09:00:00+09:00"

    notifier.tick()
    assert len(sink.sent) == 1  # 次は 20:00


def test_no_catch_up_without_missed_report(fake, tmp_path):
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"last_report_at": T0.replace(hour=8).isoformat()}), encoding="utf-8")
    clock = Clock(T0.replace(hour=9))
    sink = ListSink()
    notifier = Notifier(fake, [sink], report_times=[time(8), time(20)], clock=clock, state_path=state)
    notifier.tick()
    assert sink.sent == []


def test_previous_report_at():
    from src.notifier import previous_report_at

    times = [time(8), time(20)]
    assert previous_report_at(times, T0) == (T0 - timedelta(days=1)).replace(hour=20)
    assert previous_report_at(times, T0.replace(hour=8)) == T0.replace(hour=8)
    assert previous_report_at([], T0) is None


# ---------------------------------------------------------------------------
# 送り先が止まっていても、確認が遅れない
# ---------------------------------------------------------------------------


class CountingSink:
    """down の間は失敗する送り先。試した回数と種別を記録する。"""

    def __init__(self, name, down=True):
        self.name = name
        self.down = down
        self.tried = []
        self.sent = []

    def send(self, kind, title, body, at):
        self.tried.append(kind)
        if self.down:
            raise OSError("タイムアウト（10 秒）")
        self.sent.append(kind)

    def __str__(self):
        return self.name


def test_retry_tries_a_down_sink_only_once_per_tick(fake):
    """再送待ちが溜まっていても、止まっている送り先には 1 回の確認で 1 回しか送らない（タイムアウトを何度も待たない）。"""
    from src.notifier import SEND_RETRY_INTERVAL

    sink = CountingSink("webhook:down")
    clock = Clock(T0)
    notifier = Notifier(fake, [sink], clock=clock)
    for i in range(20):
        notifier.send(f"alarm_X{i:04d}", "t", "b", T0)
    assert len(notifier.pending) == 20
    sink.tried.clear()

    clock.advance(seconds=SEND_RETRY_INTERVAL)
    notifier.tick()
    assert len(sink.tried) == 1
    notifier.tick()  # 次の確認でも 1 回だけ
    assert len(sink.tried) == 2
    assert len(notifier.pending) == 20  # あきらめずに順に再送を続ける


def test_alarm_is_checked_before_retries(fake):
    """新しいアラームの送信を、溜まった再送より先に行う。同じ確認の中で失敗した送り先には再送しない。"""
    from src.notifier import SEND_RETRY_INTERVAL

    sink = CountingSink("webhook:down")
    clock = Clock(T0)
    notifier = Notifier(fake, [sink], clock=clock)
    notifier.tick()
    for i in range(5):
        notifier.send(f"report{i}", "t", "b", T0)
    sink.tried.clear()

    clock.advance(seconds=SEND_RETRY_INTERVAL)
    fake.alarms = [PS0010]
    notifier.tick()
    assert sink.tried == ["alarm_PS0010"]  # アラームが最初。失敗したので再送はこの確認では試さない


def test_other_sinks_keep_retrying_while_one_is_down(fake):
    """止まっている送り先があっても、回復したほかの送り先の再送は続ける。"""
    from src.notifier import SEND_RETRY_INTERVAL

    down, recovered = CountingSink("webhook:down"), CountingSink("file:recovered")
    clock = Clock(T0)
    notifier = Notifier(fake, [down, recovered], clock=clock)
    for i in range(3):
        notifier.send(f"report{i}", "t", "b", T0)
    assert len(notifier.pending) == 6

    recovered.down = False
    down.tried.clear()
    clock.advance(seconds=SEND_RETRY_INTERVAL)
    notifier.tick()
    assert recovered.sent == ["report0", "report1", "report2"]
    assert len(down.tried) == 1
    assert len(notifier.pending) == 3


def test_flush_pending_does_not_send(fake, tmp_path):
    """終了の前は送り直さず保存だけする（止まっている送り先のタイムアウトで終了が遅れない）。"""
    sink = CountingSink("webhook:down")
    notifier = Notifier(fake, [sink], clock=Clock(T0), failed_dir=tmp_path / "failed")
    for i in range(3):
        notifier.send(f"report{i}", "t", "b", T0)
    sink.tried.clear()
    assert notifier.flush_pending() is False
    assert sink.tried == []
    assert len(list((tmp_path / "failed").iterdir())) == 3


# ---------------------------------------------------------------------------
# 状態ファイルの書き込み・遅れて送った日報の表示
# ---------------------------------------------------------------------------


def test_state_file_is_not_corrupted_when_write_fails(fake, tmp_path, monkeypatch):
    """置き換えの前に失敗しても、前の状態ファイルはそのまま残る（壊れた JSON を残さない）。"""
    import os

    state = tmp_path / "state.json"
    state.write_text(json.dumps({"last_report_at": T0.isoformat()}), encoding="utf-8")
    notifier = Notifier(fake, [ListSink()], report_times=[time(8)], clock=Clock(T0), state_path=state)

    def crash(src, dst):
        raise OSError("ディスクがいっぱいです")

    monkeypatch.setattr(os, "replace", crash)
    notifier._save_last_report(T0 + timedelta(hours=1))
    assert json.loads(state.read_text(encoding="utf-8")) == {"last_report_at": T0.isoformat()}

    monkeypatch.undo()
    notifier._save_last_report(T0 + timedelta(hours=1))
    saved = json.loads(state.read_text(encoding="utf-8"))["last_report_at"]
    assert saved == "2026-12-12T08:00:00+09:00"


def test_missed_report_is_marked_late(fake, tmp_path):
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"last_report_at": (T0 - timedelta(days=1)).replace(hour=20).isoformat()}), encoding="utf-8")
    clock = Clock(T0.replace(hour=9))  # 08:00 の定時を逃して 09:00 に起動
    sink = ListSink()
    notifier = Notifier(fake, [sink], report_times=[time(8), time(20)], clock=clock, state_path=state)
    notifier.tick()
    _, title, body = sink.sent[0]
    assert title.startswith("[ダミー] [遅れて送信] 引き継ぎ・日報")
    lines = body.splitlines()
    assert lines[0].startswith("# 引き継ぎ・日報")
    assert lines[2] == (
        "> 定時（12/12 08:00）の引き継ぎ・日報を、12/12 09:00 に遅れて送っています（通知プロセスが止まっていたため）。"
        "期間は前回の送信（12/11 20:00）からです。"
    )

    clock.now = T0.replace(hour=20)
    notifier.tick()
    assert "[遅れて送信]" not in sink.sent[1][1]  # 次の定時は通常どおり


def test_report_delayed_by_collector_is_marked_late(fake):
    """収集ツールを読めずに定時から 10 分以上遅れたときも、遅れて送ったことを示す。"""

    class Down(FakeCollector):
        down = True

        def read_alarm_history(self, since, limit):
            if self.down:
                raise CncError("EW_SOCKET")
            return super().read_alarm_history(since, limit)

    collector = Down()
    collector.alarms = []
    notifier, sink, clock = make(collector, report_times=[time(8)])
    clock.now = T0.replace(hour=8)
    notifier.tick()
    assert sink.sent == []
    collector.down = False
    clock.advance(minutes=15)
    notifier.tick()
    _, title, body = sink.sent[0]
    assert title.startswith("[ダミー] [遅れて送信]")
    assert "定時に収集ツールから読めなかったため" in body


def test_report_slightly_late_is_not_marked(fake):
    notifier, sink, clock = make(fake, report_times=[time(8)])
    clock.now = T0.replace(hour=8, minute=9)
    notifier.tick()
    assert "[遅れて送信]" not in sink.sent[0][1]
