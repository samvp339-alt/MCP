"""収集ツールのローカル HTTP API と、履歴の定期記録。

エンドポイント（すべて GET、応答は JSON）:
  /health                                   稼働確認
  /alarms                                   現在のアラーム
  /spindles                                 主軸の実回転数
  /pmc?type=R&start=100&data_type=byte&count=1
                                            PMC の値
  /operation                                運転モード・運転状態・プログラム番号・送り・主軸負荷
  /positions                                各軸の位置（絶対・機械・相対・残移動量）
  /history/alarms?since=<ISO8601>&limit=50  アラームの発生・解除の履歴
  /history/alarm_counts?since=<ISO8601>&until=<ISO8601>
                                            アラームのコードごとの発生回数（until は省略可。件数の上限なし）
  /history/spindles?since=<ISO8601>&until=<ISO8601>&name=S1&limit=120
                                            主軸回転数の統計とサンプル（until は省略可）

エラー応答: {"error": {"code": "...", "message": "..."}}
  400 入力エラー / 401 認証エラー / 404 不明なパス / 502 CNC 読み取りエラー /
  503 履歴が無効 / 500 想定外のエラー

認証: トークン（--token / COLLECTOR_TOKEN）を設定すると、すべての要求に
  Authorization: Bearer <トークン> が必要になる（/health も含む）。

FOCAS のハンドルをスレッド間で共有しないよう、HTTPServer はシングルスレッドで使う。
履歴の記録も serve_forever() のループ（service_actions）の中、つまり同じスレッドで行う。
"""

from __future__ import annotations

import hmac
import json
import logging
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

from cnc_collector.backends import PMC_ADDRESS_TYPES, PMC_DATA_TYPES, BackendError
from cnc_collector.history import HistoryStore, now_iso

logger = logging.getLogger(__name__)

PMC_MAX_COUNT = 100
PMC_MAX_ADDRESS = 65535  # pmc_rdpmcrng のアドレスは unsigned short
HISTORY_MAX_LIMIT = 1000
PURGE_INTERVAL_SEC = 3600
REQUEST_TIMEOUT_SEC = 5  # クライアントが要求を送り終えるまで待つ時間


class BadRequestError(Exception):
    pass


class HistoryDisabledError(Exception):
    pass


def _param(query: dict, name: str, default: str | None = None) -> str | None:
    values = query.get(name)
    return values[0] if values else default


def _int_param(query: dict, name: str, default: int | None = None) -> int:
    value = _param(query, name)
    if value is None:
        if default is None:
            raise BadRequestError(f"パラメータ {name} が必要です")
        return default
    try:
        return int(value)
    except ValueError:
        raise BadRequestError(f"パラメータ {name} は整数で指定してください: {value!r}") from None


def _limit_param(query: dict, default: int) -> int:
    limit = _int_param(query, "limit", default)
    if not 1 <= limit <= HISTORY_MAX_LIMIT:
        raise BadRequestError(f"limit は 1〜{HISTORY_MAX_LIMIT} で指定してください: {limit}")
    return limit


def _since_param(query: dict, name: str = "since", required: bool = True) -> str | None:
    since = _param(query, name)
    if not since:
        if not required:
            return None
        raise BadRequestError(f"パラメータ {name}（ISO 8601 の日時）が必要です")
    try:
        dt = datetime.fromisoformat(since)
    except ValueError:
        raise BadRequestError(f"{name} の形式が不正です: {since!r}（例: 2026-11-30T09:00:00+09:00）") from None
    # 保存している時刻表現（ローカル時刻・オフセット付き）にそろえる
    return dt.astimezone().isoformat(timespec="seconds")


class CollectorServer(HTTPServer):
    """バックエンドと履歴ストアを持つ HTTP サーバ。待ち時間に履歴を記録する。"""

    def __init__(
        self,
        address,
        backend,
        history: HistoryStore | None,
        record_interval: float,
        retention_days: int,
        token: str | None = None,
    ):
        super().__init__(address, CollectorHandler)
        self.token = token or None
        self.backend = backend
        self.history = history
        self.record_interval = record_interval
        self.retention_days = retention_days
        self._next_record = 0.0
        self._next_purge = 0.0
        self._last_record_error: str | None = None
        self._service_errors: dict[str, str] = {}  # 記録・削除の想定外のエラー（ログを 1 回だけ出す）

    def service_actions(self) -> None:
        """serve_forever() のループから呼ばれる（要求処理と同じスレッド）。

        ここで出た例外は serve_forever() を抜けて収集ツールが止まるので、すべて捕まえてログに残す
        （DB のロック・ディスク不足などで記録に失敗しても、現在値の API は使えるようにする）。
        """
        if self.history is None or self.record_interval <= 0:
            return
        now = time.monotonic()
        if now >= self._next_record:
            self._next_record = now + self.record_interval
            self._guarded("record", self.record_once)
        if self.retention_days > 0 and now >= self._next_purge:
            self._next_purge = now + PURGE_INTERVAL_SEC
            self._guarded("purge", lambda: self.history.purge(self.retention_days))

    def _guarded(self, name: str, fn) -> None:
        """fn を実行し、例外はログに残して続ける（同じエラーのトレースバックは 1 回だけ出す）。"""
        try:
            fn()
        except Exception as e:  # 常駐プロセスは止めない（記録・削除の失敗はログに残して続ける）
            key = f"{type(e).__name__}: {e}"
            if self._service_errors.get(name) != key:
                logger.exception("履歴の %s に失敗しました（次の間隔で再試行します）", name)
                self._service_errors[name] = key
        else:
            if self._service_errors.pop(name, None):
                logger.info("履歴の %s が回復しました", name)

    def record_once(self) -> None:
        """現在のアラームと主軸回転数を 1 回読み、履歴に記録する。"""
        if self.history is None:
            return
        at = now_iso()
        try:
            alarms = self.backend.read_alarms()
            spindles = self.backend.read_spindles()
        except BackendError as e:
            # CNC が止まっている間はずっと失敗するので、状態が変わったときだけログに出す
            if self._last_record_error is None:
                closed = self.history.mark_unreadable()
                logger.warning("履歴の記録に失敗しました（CNC から読めません）: %s", e)
                if closed:
                    logger.info("発生中のアラーム %d 件を、最後に読めた時刻で区切りました", closed)
            elif str(e) != self._last_record_error:
                logger.warning("履歴の記録に失敗しています: %s", e)
            self._last_record_error = str(e)
            return
        if self._last_record_error:
            logger.info("履歴の記録を再開しました")
            self._last_record_error = None
        self.history.record_alarms(alarms, at)
        self.history.record_spindles(spindles, at)


class CollectorHandler(BaseHTTPRequestHandler):
    server: CollectorServer

    # シングルスレッドなので、要求を送ってこない接続が 1 本あるだけで全体が止まる。
    # ソケットの読み書きにタイムアウトを付け、その接続を切って次に進む。
    timeout = REQUEST_TIMEOUT_SEC

    def do_GET(self) -> None:  # 名前は http.server の決まり
        url = urlsplit(self.path)
        if not self._authorized():
            self._error(401, "UNAUTHORIZED", "認証トークンが正しくありません")
            return
        query = parse_qs(url.query)
        routes = {
            "/health": self._health,
            "/alarms": self._alarms,
            "/spindles": self._spindles,
            "/pmc": self._pmc,
            "/operation": self._operation,
            "/positions": self._positions,
            "/history/alarms": self._history_alarms,
            "/history/alarm_counts": self._history_alarm_counts,
            "/history/spindles": self._history_spindles,
        }
        route = routes.get(url.path)
        if route is None:
            self._error(404, "NOT_FOUND", f"不明なパスです: {url.path}")
            return
        try:
            self._json(200, route(query))
        except BadRequestError as e:
            self._error(400, "BAD_REQUEST", str(e))
        except HistoryDisabledError as e:
            self._error(503, "HISTORY_DISABLED", str(e))
        except BackendError as e:
            logger.warning("%s: %s", url.path, e)
            self._error(502, e.code, str(e))
        except Exception as e:  # 収集ツール自体は落とさない
            logger.exception("unexpected error on %s", url.path)
            self._error(500, "INTERNAL_ERROR", f"{type(e).__name__}: {e}")

    def _authorized(self) -> bool:
        token = self.server.token
        if token is None:
            return True
        given = (self.headers.get("Authorization") or "").encode("utf-8")
        return hmac.compare_digest(given, f"Bearer {token}".encode())

    @property
    def backend(self):
        return self.server.backend

    def _require_history(self) -> HistoryStore:
        if self.server.history is None:
            raise HistoryDisabledError("履歴の記録が無効です。収集ツールを --db を指定して起動してください")
        return self.server.history

    # --- エンドポイント ---------------------------------------------------------

    def _health(self, query: dict) -> dict:
        history = self.server.history
        return {
            "status": "ok",
            "source": self.backend.source,
            "backend": self.backend.describe(),
            "history": {
                "enabled": history is not None,
                "db": history.path if history else None,
                "record_interval_sec": self.server.record_interval,
            },
        }

    def _alarms(self, query: dict) -> dict:
        return {"source": self.backend.source, "alarms": self.backend.read_alarms()}

    def _spindles(self, query: dict) -> dict:
        return {"source": self.backend.source, "spindles": self.backend.read_spindles()}

    def _operation(self, query: dict) -> dict:
        return {"source": self.backend.source, "operation": self.backend.read_operation()}

    def _positions(self, query: dict) -> dict:
        return {"source": self.backend.source, "axes": self.backend.read_positions()}

    def _pmc(self, query: dict) -> dict:
        adr_type = (_param(query, "type") or "").upper()
        if adr_type not in PMC_ADDRESS_TYPES:
            raise BadRequestError(f"type が不正です: {adr_type!r}（対応: {', '.join(PMC_ADDRESS_TYPES)}）")
        data_type = (_param(query, "data_type") or "byte").lower()
        if data_type not in PMC_DATA_TYPES:
            raise BadRequestError(f"data_type が不正です: {data_type!r}（byte / word / long）")
        start = _int_param(query, "start")
        count = _int_param(query, "count", 1)
        if not 1 <= count <= PMC_MAX_COUNT:
            raise BadRequestError(f"count は 1〜{PMC_MAX_COUNT} で指定してください: {count}")
        _, size = PMC_DATA_TYPES[data_type]
        if start < 0 or start + count * size - 1 > PMC_MAX_ADDRESS:
            raise BadRequestError(f"アドレス範囲が不正です（0〜{PMC_MAX_ADDRESS}）")

        values = self.backend.read_pmc(adr_type, start, data_type, count)
        return {"source": self.backend.source, "type": adr_type, "start": start, "data_type": data_type, "values": values}

    def _history_alarms(self, query: dict) -> dict:
        history = self._require_history()
        since = _since_param(query)
        limit = _limit_param(query, 50)
        return {"source": self.backend.source, "since": since, "events": history.alarm_events(since, limit)}

    def _history_alarm_counts(self, query: dict) -> dict:
        history = self._require_history()
        since = _since_param(query)
        until = _since_param(query, "until", required=False)
        return {"source": self.backend.source, "since": since, "counts": history.alarm_counts(since, until)}

    def _history_spindles(self, query: dict) -> dict:
        history = self._require_history()
        since = _since_param(query)
        limit = _limit_param(query, 120)
        name = _param(query, "name") or None
        until = _since_param(query, "until", required=False)
        return {"source": self.backend.source, "since": since, **history.spindle_history(since, name, limit, until)}

    # --- 応答 -----------------------------------------------------------------

    def _json(self, status: int, body: dict) -> None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _error(self, status: int, code: str, message: str) -> None:
        self._json(status, {"error": {"code": code, "message": message}})

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        logger.info("%s %s", self.address_string(), format % args)


def make_server(
    backend,
    host: str,
    port: int,
    history: HistoryStore | None = None,
    record_interval: float = 0,
    retention_days: int = 0,
    token: str | None = None,
) -> CollectorServer:
    """backend を使う HTTP サーバを作る（port=0 なら空いているポートを使う）。

    history を渡すと履歴 API が有効になり、record_interval 秒ごとに記録する（0 なら記録しない）。
    token を渡すと、すべての要求に Authorization: Bearer <token> が必要になる。
    """
    return CollectorServer((host, port), backend, history, record_interval, retention_days, token)
