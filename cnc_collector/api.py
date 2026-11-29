"""収集ツールのローカル HTTP API。

エンドポイント（すべて GET、応答は JSON）:
  /health                                   稼働確認
  /alarms                                   現在のアラーム
  /spindles                                 主軸の実回転数
  /pmc?type=R&start=100&data_type=byte&count=1
                                            PMC の値

エラー応答: {"error": {"code": "...", "message": "..."}}
  400 入力エラー / 404 不明なパス / 502 CNC 読み取りエラー / 500 想定外のエラー

FOCAS のハンドルをスレッド間で共有しないよう、HTTPServer はシングルスレッドで使う
（要求は 1 件ずつ順番に処理される）。
"""

from __future__ import annotations

import json
import logging
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

from cnc_collector.backends import PMC_ADDRESS_TYPES, PMC_DATA_TYPES, BackendError

logger = logging.getLogger(__name__)

PMC_MAX_COUNT = 100
PMC_MAX_ADDRESS = 65535  # pmc_rdpmcrng のアドレスは unsigned short


class BadRequest(Exception):
    pass


def _int_param(query: dict, name: str, default: int | None = None) -> int:
    values = query.get(name)
    if not values:
        if default is None:
            raise BadRequest(f"パラメータ {name} が必要です")
        return default
    try:
        return int(values[0])
    except ValueError:
        raise BadRequest(f"パラメータ {name} は整数で指定してください: {values[0]!r}") from None


class CollectorHandler(BaseHTTPRequestHandler):
    backend = None  # make_server で設定する

    def do_GET(self) -> None:  # noqa: N802 (http.server の命名規則)
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        routes = {
            "/health": self._health,
            "/alarms": self._alarms,
            "/spindles": self._spindles,
            "/pmc": self._pmc,
        }
        route = routes.get(url.path)
        if route is None:
            self._error(404, "NOT_FOUND", f"不明なパスです: {url.path}")
            return
        try:
            self._json(200, route(query))
        except BadRequest as e:
            self._error(400, "BAD_REQUEST", str(e))
        except BackendError as e:
            logger.warning("%s: %s", url.path, e)
            self._error(502, e.code, str(e))
        except Exception as e:  # 収集ツール自体は落とさない
            logger.exception("unexpected error on %s", url.path)
            self._error(500, "INTERNAL_ERROR", f"{type(e).__name__}: {e}")

    # --- エンドポイント ---------------------------------------------------------

    def _health(self, query: dict) -> dict:
        return {"status": "ok", "source": self.backend.source, "backend": self.backend.describe()}

    def _alarms(self, query: dict) -> dict:
        return {"source": self.backend.source, "alarms": self.backend.read_alarms()}

    def _spindles(self, query: dict) -> dict:
        return {"source": self.backend.source, "spindles": self.backend.read_spindles()}

    def _pmc(self, query: dict) -> dict:
        adr_type = (query.get("type") or [""])[0].upper()
        if adr_type not in PMC_ADDRESS_TYPES:
            raise BadRequest(f"type が不正です: {adr_type!r}（対応: {', '.join(PMC_ADDRESS_TYPES)}）")
        data_type = (query.get("data_type") or ["byte"])[0].lower()
        if data_type not in PMC_DATA_TYPES:
            raise BadRequest(f"data_type が不正です: {data_type!r}（byte / word / long）")
        start = _int_param(query, "start")
        count = _int_param(query, "count", 1)
        if not 1 <= count <= PMC_MAX_COUNT:
            raise BadRequest(f"count は 1〜{PMC_MAX_COUNT} で指定してください: {count}")
        _, size = PMC_DATA_TYPES[data_type]
        if start < 0 or start + count * size - 1 > PMC_MAX_ADDRESS:
            raise BadRequest(f"アドレス範囲が不正です（0〜{PMC_MAX_ADDRESS}）")

        values = self.backend.read_pmc(adr_type, start, data_type, count)
        return {"source": self.backend.source, "type": adr_type, "start": start, "data_type": data_type, "values": values}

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


def make_server(backend, host: str, port: int) -> HTTPServer:
    """backend を使う HTTP サーバを作る（port=0 なら空いているポートを使う）。"""
    handler = type("BoundCollectorHandler", (CollectorHandler,), {"backend": backend})
    return HTTPServer((host, port), handler)
