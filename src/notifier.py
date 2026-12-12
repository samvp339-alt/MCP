"""通知プロセス: アラーム発生時の自動調査と、引き継ぎ・日報の定時送信。

MCP サーバは質問されたときにしか動かないため、こちらを別に常駐させる。
CNC データ収集ツール（cnc_collector）を一定間隔で確認し、

- 新しいアラームが出たら、自動調査（src/cnc/analysis.py）の報告文を送る
- NOTIFY_REPORT_TIMES の時刻に、前回の時刻からの引き継ぎ・日報を送る
- NOTIFY_DOWN_AFTER 秒続けて収集ツール（または CNC）を読めなければ「監視停止」、読めるようになったら「監視再開」を送る
  （「通知が来ない＝異常なし」と誤解されないようにするため）

送り先はファイル（NOTIFY_DIR に Markdown で保存）と Webhook（Teams / Slack など）。
送信に失敗したら、次の確認のときに再送する（最大 SEND_MAX_ATTEMPTS 回）。それでも送れなければ
NOTIFY_DIR/failed に保存し、ログに ERROR を出す（通知が黙って消えないようにする）。
引き継ぎ・日報を最後に送った時刻は状態ファイル（NOTIFY_STATE_PATH）に残す。通知プロセスが
止まっていて定時を逃したときは、起動後に、前回送ってからの分をまとめて送る。
LLM は使わないので、工場の外にデータを出さずに使える（Webhook を設定しなければ外部へ送らない）。

例:
  uv run my-mcp-notifier                         # 常駐
  uv run my-mcp-notifier --report-now --hours 8  # 引き継ぎ・日報を 1 回作って終了（タスク スケジューラ向け）
  uv run my-mcp-notifier --investigate-now       # 発生中のアラームを 1 回調査して終了
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from typing import Protocol
from urllib.request import Request, urlopen

from config.settings import settings
from src.cnc.analysis import alarm_headline, investigate_alarms, make_shift_report, render_investigation
from src.cnc.collector import CncCollector, CncError, create_collectors, normalize_machine
from src.cnc.common import fmt_duration, fmt_time, iso, machine_of, now_local, on_machine
from src.cnc.models import Alarm
from src.utils.logger import get_logger

logger = get_logger("notifier")

SEND_MAX_ATTEMPTS = 5  # 送信を試す回数（初回を含む）。超えたら failed に保存する
SEND_RETRY_INTERVAL = 60  # 再送の間隔 [秒]（失敗が続くたびに伸ばす: 60, 120, 180 …）
SEND_MAX_PENDING = 100  # 再送待ちの上限（超えたら古いものから failed に保存する）
MAX_CATCHUP_HOURS = 24 * 7  # 定時を逃したときにまとめて集計する最大の時間
LATE_REPORT_MIN = 10  # 定時からこの分数以上遅れて送る日報は「遅れて送信」と表示する


# ---------------------------------------------------------------------------
# 送り先
# ---------------------------------------------------------------------------


class Sink(Protocol):
    def send(self, kind: str, title: str, body: str, at: datetime) -> None:
        """kind はファイル名などに使う種別（alarm_PS0010 / report）。失敗したら例外。"""
        ...


def safe_name(text: str) -> str:
    """ファイル名に使える形にする（文字・数字・_・- 以外を _ に。機械名の日本語は残す）。"""
    return re.sub(r"[^\w-]", "_", text)


class FileSink:
    """Markdown ファイルとして保存する（例: data/reports/20261212_101500_alarm_PS0010.md）。"""

    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory)

    def send(self, kind: str, title: str, body: str, at: datetime) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f"{at:%Y%m%d_%H%M%S}_{safe_name(kind)}.md"
        path.write_text(body + "\n", encoding="utf-8")
        logger.info("保存しました: %s", path)

    def __str__(self) -> str:
        return f"file:{self.directory}"


class WebhookSink:
    """Webhook に POST する。

    format=text  : {"text": 本文}（Slack の Incoming Webhook など）
    format=teams : Adaptive Card（Teams の「Webhook 要求を受信したとき」ワークフロー）
    """

    def __init__(self, url: str, fmt: str = "text", timeout: float = 10) -> None:
        if fmt not in ("text", "teams"):
            raise ValueError(f"NOTIFY_WEBHOOK_FORMAT の値が不正です: {fmt!r}（text / teams）")
        self.url = url
        self.fmt = fmt
        self.timeout = timeout

    def payload(self, title: str, body: str) -> dict:
        if self.fmt == "teams":
            card = {
                "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                "type": "AdaptiveCard",
                "version": "1.4",
                "body": [
                    {"type": "TextBlock", "text": title, "weight": "Bolder", "size": "Medium", "wrap": True},
                    {"type": "TextBlock", "text": _strip_title(body), "wrap": True},
                ],
            }
            return {
                "type": "message",
                "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "content": card}],
            }
        return {"text": body}

    def send(self, kind: str, title: str, body: str, at: datetime) -> None:
        data = json.dumps(self.payload(title, body), ensure_ascii=False).encode("utf-8")
        req = Request(self.url, data=data, headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
        with urlopen(req, timeout=self.timeout) as res:
            res.read()
        logger.info("Webhook に送りました: %s", kind)

    def __str__(self) -> str:
        return f"webhook:{self.fmt}"


def _strip_title(body: str) -> str:
    """本文の先頭の見出し行を除く（Teams ではタイトルを別に表示するため）。"""
    lines = body.splitlines()
    if lines and lines[0].startswith("# "):
        lines = lines[1:]
    return "\n".join(lines).strip()


def _alarm_title(alarms: list[Alarm], source: str, machine: str = "") -> str:
    """アラーム通知の件名（例: アラーム発生 1号機: PS0010 …。ダミーデータなら先頭に [ダミー]）。"""
    title = alarm_headline(f"アラーム発生{on_machine(machine)}", alarms)
    return "[ダミー] " + title if source == "fake" else title


def make_sinks() -> list[Sink]:
    sinks: list[Sink] = []
    if settings.notify_dir:
        sinks.append(FileSink(settings.notify_dir))
    if settings.notify_webhook_url:
        sinks.append(WebhookSink(settings.notify_webhook_url, settings.notify_webhook_format))
    return sinks


# ---------------------------------------------------------------------------
# 定時
# ---------------------------------------------------------------------------


def parse_report_times(text: str) -> list[dtime]:
    """"08:00,20:00" → [08:00, 20:00]（重複を除いて並べる）。"""
    times = set()
    for part in re.split(r"[,\s、]+", text.strip()):
        if not part:
            continue
        try:
            hour, minute = part.split(":")
            times.add(dtime(int(hour), int(minute)))
        except ValueError:
            raise ValueError(f"NOTIFY_REPORT_TIMES の時刻が不正です: {part!r}（例: 08:00,20:00）") from None
    return sorted(times)


def next_report_at(times: list[dtime], now: datetime) -> datetime | None:
    """now より後で最も近い定時。"""
    if not times:
        return None
    for days in (0, 1):
        day = (now + timedelta(days=days)).date()
        for t in times:
            at = datetime.combine(day, t, tzinfo=now.tzinfo)
            if at > now:
                return at
    return None


def previous_report_at(times: list[dtime], now: datetime) -> datetime | None:
    """now 以前で最も近い定時。"""
    if not times:
        return None
    for days in (0, 1):
        day = (now - timedelta(days=days)).date()
        for t in reversed(times):
            at = datetime.combine(day, t, tzinfo=now.tzinfo)
            if at <= now:
                return at
    return None


def report_hours(times: list[dtime], at: dtime) -> float:
    """定時 at の集計期間 = 前の定時からの時間（定時が 1 つなら 24 時間）。"""
    if len(times) <= 1:
        return 24.0
    minutes = [t.hour * 60 + t.minute for t in times]
    cur = at.hour * 60 + at.minute
    earlier = [m for m in minutes if m < cur]
    prev = max(earlier) if earlier else max(minutes) - 24 * 60
    return (cur - prev) / 60


# ---------------------------------------------------------------------------
# 通知
# ---------------------------------------------------------------------------


@dataclass
class PendingSend:
    """送れなかった通知（再送待ち）。"""

    sink: Sink
    kind: str
    title: str
    body: str
    at: datetime
    attempts: int  # これまでに試した回数
    next_try: datetime
    error: str


class Notifier:
    """tick() を一定間隔で呼ぶと、新しいアラームと定時を確認して送る。

    failed_dir: 再送しても送れなかった通知を保存するフォルダ（None なら保存せずログだけ）
    state_path: 引き継ぎ・日報を最後に送った時刻を残すファイル（None なら残さず、逃した定時も送らない）
    """

    def __init__(
        self,
        collector: CncCollector,
        sinks: list[Sink],
        report_times: list[dtime] | None = None,
        cooldown: float = 300,
        notify_existing: bool = False,
        clock: Callable[[], datetime] = now_local,
        down_after: float = 300,
        failed_dir: str | Path | None = None,
        state_path: str | Path | None = None,
        failed_sinks: set[int] | None = None,
    ) -> None:
        self.collector = collector
        self.machine = machine_of(collector)  # 件名・ファイル名に入れる機械名（1 台だけで名前がなければ空）
        self.sinks = sinks
        self.report_times = report_times or []
        self.cooldown = cooldown
        self.notify_existing = notify_existing
        self.clock = clock
        self._known: set[tuple[str, str]] | None = None  # 前回確認したときに発生していたアラーム
        self._last_sent: dict[tuple[str, str], datetime] = {}  # (コード, 軸) → 最後に通知した日時
        self._failing: str | None = None  # 収集ツールを読めない間のエラー（ログを 1 回だけ出す）
        self._unexpected: dict[str, str] = {}  # 確認ごとの想定外のエラー（ログを 1 回だけ出す）
        self.down_after = down_after
        self._down_since: datetime | None = None  # 読めなくなった時刻
        self._down_notified = False  # 監視停止を通知したか
        self.failed_dir = Path(failed_dir) if failed_dir else None
        self.pending: list[PendingSend] = []  # 再送待ち
        # この確認の中で送れなかった送り先（id）。複数の機械を見るときは run_round で共有する
        self._failed_sinks: set[int] = failed_sinks if failed_sinks is not None else set()
        self.state_path = Path(state_path) if state_path else None

        now = clock()
        self._next_report = next_report_at(self.report_times, now)
        self._missed_report = False  # 通知プロセスが止まっていて定時を逃した（起動時に検出）
        self._last_report_at = self._load_last_report()
        if self.state_path and self._last_report_at is None:
            self._save_last_report(now)  # 初回の起動。ここから先に逃した定時を検出できるようにする
        elif self._last_report_at is not None:
            missed = previous_report_at(self.report_times, now)
            if missed is not None and missed > self._last_report_at:
                logger.warning(
                    "%s の引き継ぎ・日報が送られていません（通知プロセスが止まっていた可能性があります）。"
                    "前回（%s）からの分をまとめて送ります",
                    missed.strftime("%m/%d %H:%M"), self._last_report_at.strftime("%m/%d %H:%M"),
                )
                self._next_report = missed
                self._missed_report = True

    # --- 送信 -----------------------------------------------------------------

    def send(self, kind: str, title: str, body: str, at: datetime) -> None:
        """すべての送り先に送る。失敗した送り先は再送待ちにする（例外は出さない）。

        kind（ファイル名に使う種別）には機械名を付ける（1号機_alarm_PS0010）。
        """
        if self.machine:
            kind = f"{self.machine}_{kind}"
        now = self.clock()
        for sink in self.sinks:
            if id(sink) in self._failed_sinks:
                # この確認の中で送れなかった送り先には送らず、次の確認で送る（タイムアウトを何度も待たない）
                logger.warning("%s が止まっているため、次の確認で送ります: %s", sink, title)
                self._queue(PendingSend(sink, kind, title, body, at, attempts=0, next_try=now, error="送り先が止まっている"))
                continue
            try:
                sink.send(kind, title, body, at)
            except Exception as e:  # noqa: BLE001 - 送り先の失敗でプロセスは止めない
                self._failed_sinks.add(id(sink))
                logger.warning("%s への送信に失敗しました（%d 秒後に再送します）: %s", sink, SEND_RETRY_INTERVAL, e)
                self._queue(PendingSend(
                    sink, kind, title, body, at, attempts=1,
                    next_try=now + timedelta(seconds=SEND_RETRY_INTERVAL), error=str(e),
                ))

    def _queue(self, item: PendingSend) -> None:
        if len(self.pending) >= SEND_MAX_PENDING:
            self._give_up(self.pending.pop(0), "再送待ちが多すぎるため")
        self.pending.append(item)

    def retry_pending(self, now: datetime | None = None) -> int:
        """再送の時刻が来た通知を送り直す。送れた件数を返す。

        送信は同期で、止まっている送り先では 1 件ごとにタイムアウトまで待つ。そのため、
        この確認の中で 1 回失敗した送り先には、残りを送らず次の確認に回す（1 回の確認で待つのは
        送り先ごとに最大 1 回のタイムアウト）。ほかの送り先の再送はそのまま続ける。
        """
        now = now or self.clock()
        sent = 0
        for item in list(self.pending):
            if now < item.next_try or id(item.sink) in self._failed_sinks:
                continue
            try:
                item.sink.send(item.kind, item.title, item.body, item.at)
            except Exception as e:  # noqa: BLE001
                self._failed_sinks.add(id(item.sink))
                item.attempts += 1
                item.error = str(e)
                if item.attempts >= SEND_MAX_ATTEMPTS:
                    self.pending.remove(item)
                    self._give_up(item, f"{item.attempts} 回試しても送れなかったため")
                else:
                    item.next_try = now + timedelta(seconds=SEND_RETRY_INTERVAL * item.attempts)
                continue
            self.pending.remove(item)
            sent += 1
            logger.info("%s に再送しました（%s、%d 回目）: %s", item.sink, item.kind, item.attempts + 1, item.title)
        return sent

    def flush_pending(self) -> bool:
        """終了の前に、再送待ちを failed に保存する。再送待ちがなければ True。

        止まっている送り先に送り直すと、件数 × タイムアウトだけ終了が遅れる（サービスの停止に
        間に合わない）ので、ここでは送信を試さない。
        """
        ok = not self.pending
        for item in self.pending:
            self._give_up(item, "終了するため")
        self.pending = []
        return ok

    def _give_up(self, item: PendingSend, reason: str) -> None:
        """再送をあきらめる。通知が消えないよう failed に保存し、ERROR を出す。"""
        saved = ""
        if self.failed_dir is not None:
            try:
                note = f"> 送信できなかった通知です（送り先: {item.sink}、理由: {reason}、最後のエラー: {item.error}）\n\n"
                FileSink(self.failed_dir).send(f"{item.kind}_{item.sink}", item.title, note + item.body, item.at)
                saved = f"。{self.failed_dir} に保存しました"
            except Exception:  # 保存の失敗で常駐を止めない（ログに残す）
                logger.exception("送れなかった通知を保存できませんでした: %s", item.title)
        logger.error("%s への送信をあきらめました（%s）: %s%s", item.sink, reason, item.title, saved)

    # --- 状態ファイル（引き継ぎ・日報を最後に送った時刻） ---------------------

    def _load_last_report(self) -> datetime | None:
        if self.state_path is None:
            return None
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return datetime.fromisoformat(data["last_report_at"])
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError) as e:
            logger.warning("状態ファイルを読めません（作り直します）: %s: %s", self.state_path, e)
            return None

    def _save_last_report(self, at: datetime) -> None:
        self._last_report_at = at
        if self.state_path is None:
            return
        # 一時ファイルに書いてから置き換える（書き込みの途中で落ちても、壊れたファイルを残さない）
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps({"last_report_at": iso(at)}))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.state_path)
        except OSError as e:
            logger.warning("状態ファイルに書けません: %s: %s", self.state_path, e)

    def _cnc_failed(self, what: str, e: CncError) -> None:
        if str(e) != self._failing:
            logger.warning("%s: 収集ツールから読めません: %s", what, e)
            self._failing = str(e)

    def _cnc_ok(self) -> None:
        if self._failing:
            logger.info("収集ツールから読めるようになりました")
            self._failing = None

    # --- アラーム -------------------------------------------------------------

    # --- 監視の停止・再開 -----------------------------------------------------

    def _track_down(self, now: datetime, error: CncError) -> None:
        if self._down_since is None:
            self._down_since = now
        if self._down_notified or self.down_after <= 0:
            return
        if now - self._down_since < timedelta(seconds=self.down_after):
            return
        title = f"[監視停止]{on_machine(self.machine)} CNC の状態を確認できません"
        body = "\n".join([
            f"# {title}",
            "",
            f"- {fmt_time(self._down_since)} から、収集ツールまたは CNC を読めていません。",
            "- この間、アラームの通知と日報の集計はできません。",
            f"- エラー: {error}",
            "",
            "収集ツールが起動しているか、CNC の電源・LAN ケーブル・通信設定を確認してください。",
        ])
        self.send("monitor_down", title, body, now)
        self._down_notified = True

    def _track_up(self, now: datetime) -> None:
        if self._down_notified and self._down_since is not None:
            seconds = int((now - self._down_since).total_seconds())
            title = f"[監視再開]{on_machine(self.machine)} CNC の状態を確認できるようになりました"
            body = "\n".join([
                f"# {title}",
                "",
                f"- 読めなかった時間: {fmt_time(self._down_since)} 〜 {fmt_time(now)}（{fmt_duration(seconds)}）",
                "- この間に出て消えたアラームは記録されていません。",
            ])
            self.send("monitor_up", title, body, now)
        self._down_since = None
        self._down_notified = False

    def _cooled_down(self, key: tuple[str, str], now: datetime) -> bool:
        """(コード, 軸) ごとに判定する（同じコードでも別の軸のアラームは抑えない）。"""
        last = self._last_sent.get(key)
        return last is None or now - last >= timedelta(seconds=self.cooldown)

    def check_alarms(self, now: datetime | None = None) -> bool:
        """新しいアラームがあれば調査して送る。送ったら True。"""
        now = now or self.clock()
        try:
            alarms = self.collector.read_alarms()
        except CncError as e:
            self._cnc_failed("アラームの確認", e)
            self._track_down(now, e)
            return False
        self._cnc_ok()
        self._track_up(now)

        keys = {a.key for a in alarms}
        if self._known is None:  # 起動直後
            self._known = set() if self.notify_existing else keys
            if keys and not self.notify_existing:
                logger.info("起動時に発生中のアラーム（通知しません）: %s", ", ".join(sorted(c for c, _ in keys)))
        new = keys - self._known
        self._known = keys
        new = {k for k in new if self._cooled_down(k, now)}
        if not new:
            return False

        try:
            result = investigate_alarms(self.collector, now=now)
        except CncError as e:
            self._cnc_failed("アラームの調査", e)
            self._known -= new  # 次の確認で調査し直す
            return False
        except Exception:
            # 調査が想定外のエラーで失敗しても、アラームが出たことだけは必ず知らせる
            logger.exception("アラームの調査に失敗しました。アラームだけを通知します")
            self._send_plain(alarms, new, now)
            return True
        result.investigations = [i for i in result.investigations if i.alarm.key in new]
        result.count = len(result.investigations)
        if not result.investigations:  # 調査までの間に解除された
            return False

        targets = [i.alarm for i in result.investigations]
        title = _alarm_title(targets, result.source, self.machine)
        self._send_alarm(targets, title, render_investigation(result, title=title), new, now)
        return True

    def _send_plain(self, alarms: list[Alarm], new: set[tuple[str, str]], now: datetime) -> None:
        """調査なしで、新しいアラームのコードとメッセージだけを送る。"""
        targets = [a for a in alarms if a.key in new]
        title = _alarm_title(targets, self.collector.source, self.machine)
        lines = [f"# {title}", ""]
        lines += [f"- {a.label}" for a in targets]
        lines += ["", "※ 自動調査に失敗したため、アラームだけを通知しています（通知プロセスのログを確認してください）。"]
        self._send_alarm(targets, title, "\n".join(lines), new, now)

    def _send_alarm(self, targets: list[Alarm], title: str, body: str, new: set[tuple[str, str]], now: datetime) -> None:
        """アラームの通知を送り、再通知を抑える時間の起点を記録する。"""
        self.send(f"alarm_{targets[0].code}", title, body, now)
        for key in new:
            self._last_sent[key] = now

    # --- 引き継ぎ・日報 -------------------------------------------------------

    def send_report(self, hours: float, now: datetime | None = None, late_note: str | None = None) -> bool:
        """引き継ぎ・日報を作って送る。late_note があれば「遅れて送信」と表示し、本文の先頭に理由を書く。"""
        now = now or self.clock()
        try:
            report = make_shift_report(self.collector, hours, now=now)
        except CncError as e:
            self._cnc_failed("引き継ぎ・日報の作成", e)
            return False
        self._cnc_ok()
        lines = report.report.splitlines()
        title = lines[0].removeprefix("# ")
        body = report.report
        if late_note:
            title = "[遅れて送信] " + title
            body = "\n".join([lines[0], "", f"> {late_note}", *lines[1:]])
        if report.source == "fake":
            title = "[ダミー] " + title
        self.send("report", title, body, now)
        return True

    def _late_note(self, now: datetime) -> str | None:
        """定時より遅れて送るときの説明（遅れていなければ None）。"""
        scheduled = self._next_report
        if scheduled is None:
            return None
        when = f"定時（{fmt_time(scheduled)}）の引き継ぎ・日報を、{fmt_time(now)} に遅れて送っています"
        if self._missed_report:
            since = f"前回の送信（{fmt_time(self._last_report_at)}）" if self._last_report_at else "前回の定時"
            return f"{when}（通知プロセスが止まっていたため）。期間は{since}からです。"
        if now - scheduled >= timedelta(minutes=LATE_REPORT_MIN):
            return f"{when}（定時に収集ツールから読めなかったため）。期間は遅れた分を含みます。"
        return None

    def check_report(self, now: datetime | None = None) -> bool:
        """定時を過ぎていれば引き継ぎ・日報を送る。失敗したら次の確認で再試行する。"""
        now = now or self.clock()
        if self._next_report is None or now < self._next_report:
            return False
        hours = report_hours(self.report_times, self._next_report.time())
        # 定時から遅れて送るときは、遅れた分も含める
        hours += (now - self._next_report).total_seconds() / 3600
        # 通知プロセスが止まっていて定時を逃したときは、前回送ってからの分をまとめる（上限あり）
        if self._last_report_at is not None:
            since_last = (now - self._last_report_at).total_seconds() / 3600
            hours = max(hours, min(since_last, MAX_CATCHUP_HOURS))
        if not self.send_report(hours, now, late_note=self._late_note(now)):
            return False
        self._missed_report = False
        self._save_last_report(now)
        self._next_report = next_report_at(self.report_times, now)
        return True

    def tick(self) -> None:
        """アラームと定時を確認する。想定外のエラーが出てもログに残して続ける（常駐を止めない）。"""
        run_round([self])

    def _run_check(self, name: str, check: Callable[[datetime], object], now: datetime) -> None:
        try:
            check(now)
        except Exception as e:  # 常駐プロセスはどんなエラーでも止めない
            key = f"{type(e).__name__}: {e}"
            if self._unexpected.get(name) != key:  # 同じエラーのトレースバックは 1 回だけ出す
                logger.exception("%s%s で想定外のエラーが起きました（次の確認で再試行します）", name, on_machine(self.machine))
                self._unexpected[name] = key
        else:
            if self._unexpected.pop(name, None):
                logger.info("%s%s が回復しました", name, on_machine(self.machine))


# アラームの確認を最初に行う（送り先が止まっていて再送に時間がかかっても、検知を遅らせない）
CHECKS = (("アラームの確認", "check_alarms"), ("引き継ぎ・日報", "check_report"), ("再送", "retry_pending"))


def run_round(notifiers: list[Notifier]) -> None:
    """すべての機械を 1 回確認する。

    確認の種類ごとに全機械を回す（すべての機械のアラームを確認してから、日報・再送に進む）。
    送れなかった送り先の記録（failed_sinks）を機械の間で共有すれば、止まっている送り先のタイムアウトを
    待つのは 1 回の確認につき送り先ごとに最大 1 回で済む。
    """
    nows = [n.clock() for n in notifiers]
    for n in notifiers:
        n._failed_sinks.clear()  # この確認の中で送れなかった送り先（再送で同じ送り先を何度も待たない）
    for name, attr in CHECKS:
        for n, now in zip(notifiers, nows, strict=True):
            n._run_check(name, getattr(n, attr), now)


def machine_state_path(base: str | Path, machine: str) -> Path:
    """機械ごとの状態ファイル（notifier_state.json → notifier_state_1号機.json。機械名がなければそのまま）。"""
    base = Path(base)
    if not machine:
        return base
    return base.with_name(f"{base.stem}_{safe_name(machine)}{base.suffix}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="my-mcp-notifier", description="アラームの自動調査と引き継ぎ・日報を通知する")
    p.add_argument("--report-now", action="store_true", help="引き継ぎ・日報を 1 回作って送り、終了する")
    p.add_argument("--hours", type=float, default=8, help="--report-now の集計時間（既定 8 時間）")
    p.add_argument("--investigate-now", action="store_true", help="発生中のアラームを 1 回調査して送り、終了する")
    p.add_argument("--notify-existing", action="store_true", help="起動時に発生中のアラームも通知する")
    p.add_argument("--machine", help="対象の機械名（CNC_MACHINES の名前）。省略するとすべての機械")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    sinks = make_sinks()
    if not sinks:
        logger.warning("送り先がありません（NOTIFY_DIR か NOTIFY_WEBHOOK_URL を設定してください）")
    try:
        collectors = create_collectors()
    except CncError as e:
        logger.error("%s", e)
        raise SystemExit(2) from e
    if args.machine:
        key = normalize_machine(args.machine)
        collectors = {n: c for n, c in collectors.items() if normalize_machine(n) == key}
        if not collectors:
            logger.error("機械「%s」は CNC_MACHINES に登録されていません", args.machine)
            raise SystemExit(2)
    report_times = parse_report_times(settings.notify_report_times)
    failed_dir = Path(settings.notify_dir) / "failed" if settings.notify_dir else None
    one_shot = args.report_now or args.investigate_now
    failed_sinks: set[int] = set()  # 送れなかった送り先の記録は、すべての機械で共有する

    def make_notifier(collector: CncCollector, state_path: Path | None) -> Notifier:
        return Notifier(
            collector, sinks, report_times, settings.notify_cooldown, args.notify_existing,
            down_after=settings.notify_down_after, failed_dir=failed_dir, state_path=state_path,
            failed_sinks=failed_sinks,
        )

    if one_shot:
        ok = True
        sent = True
        for collector in collectors.values():
            notifier = make_notifier(collector, None)  # 1 回だけの実行は、常駐の定時の記録に影響させない
            if args.report_now:
                ok = notifier.send_report(args.hours) and ok
            else:
                try:
                    result = investigate_alarms(collector)
                except CncError as e:
                    logger.error("調査できません%s: %s", on_machine(notifier.machine), e)
                    ok = False
                    continue
                kind = f"alarm_{result.investigations[0].alarm.code}" if result.investigations else "alarm_none"
                notifier.send(kind, result.report.splitlines()[0].removeprefix("# "), result.report, now_local())
            sent = notifier.flush_pending() and sent  # 送れなかったものは failed に保存して終了する
        raise SystemExit(0 if ok and sent else 1)

    state = settings.notify_state_path
    notifiers = [make_notifier(c, machine_state_path(state, name) if state else None) for name, c in collectors.items()]
    logger.info(
        "通知を開始します（機械: %s、確認間隔 %s 秒、送り先: %s、定時: %s）",
        "、".join(n or "(名前なし)" for n in collectors),
        settings.notify_poll_interval,
        ", ".join(map(str, sinks)) or "なし",
        ", ".join(t.strftime("%H:%M") for t in report_times) or "なし",
    )
    try:
        while True:
            run_round(notifiers)
            time.sleep(settings.notify_poll_interval)
    except KeyboardInterrupt:
        logger.info("停止します")
    finally:
        for notifier in notifiers:
            if notifier.pending:
                notifier.flush_pending()


if __name__ == "__main__":
    main()
