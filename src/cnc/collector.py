"""CNC データ収集処理とのインターフェース。

MCP ツールはこの CncCollector プロトコルだけに依存する。

- HttpCollector: 別プロセスの CNC データ収集ツール（cnc_collector）をローカル HTTP で呼ぶ。
                 Fwlib32.dll（32bit）を使うため、収集ツールは 32bit Python で動かす
- FakeCollector: 収集ツールなしで MCP 側だけを動作確認するためのダミー
"""

import json
import socket
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen

from config.settings import settings
from src.cnc.models import (
    Alarm,
    PmcAddress,
    PmcDataType,
)


class CncError(Exception):
    """CNC との通信・読み取りで起きた想定内のエラー。"""


class CncCollector(Protocol):
    """収集処理が実装すべきインターフェース。

    実装は同期（ブロッキング）でよい。呼び出し側で排他制御とスレッド実行を行う。
    失敗時は CncError を送出する。
    source は直近に読み取ったデータの取得元（fake / focas など）。
    """

    source: str

    def read_alarms(self) -> list[Alarm]:
        """発生中のアラームを返す。"""
        ...

    def read_spindle_speeds(self) -> list[tuple[str, int]]:
        """主軸ごとの (主軸名, 実回転数[min^-1]) を返す。"""
        ...

    def read_pmc(self, start: PmcAddress, data_type: PmcDataType, count: int) -> list[int]:
        """start から count 個の値を返す。

        data_type が word / long の場合、アドレスは size バイトずつ進む。
        """
        ...


# ---------------------------------------------------------------------------
# HTTP（CNC データ収集ツール）
# ---------------------------------------------------------------------------


class HttpCollector:
    """CNC データ収集ツール（cnc_collector）のローカル HTTP API を呼ぶ。"""

    def __init__(self, base_url: str, timeout: float) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.source = "http"  # 応答を受け取ると収集ツール側の値（focas / fake）で上書きされる

    def _timeout_message(self) -> str:
        return (
            f"CNC データ収集ツールの応答がタイムアウトしました（{self.timeout} 秒）。"
            f"収集ツール（{self.base_url}）が起動しているか、CNC との通信状態を確認してください"
        )

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        if params:
            url += "?" + urlencode(params)
        try:
            with urlopen(url, timeout=self.timeout) as res:
                body = json.load(res)
        except HTTPError as e:
            raise CncError(self._error_message(e)) from e
        except URLError as e:
            if isinstance(e.reason, (TimeoutError, socket.timeout)):
                raise CncError(self._timeout_message()) from e
            raise CncError(
                f"CNC データ収集ツールに接続できません（{self.base_url}）。起動しているか確認してください: {e.reason}"
            ) from e
        except (TimeoutError, socket.timeout) as e:
            raise CncError(self._timeout_message()) from e
        except json.JSONDecodeError as e:
            raise CncError("CNC データ収集ツールの応答が JSON ではありません") from e

        self.source = str(body.get("source", "unknown"))
        return body

    @staticmethod
    def _error_message(e: HTTPError) -> str:
        try:
            err = json.load(e)["error"]
            return f"{err['code']}: {err['message']}"
        except Exception:
            return f"HTTP {e.code} {e.reason}"

    def read_alarms(self) -> list[Alarm]:
        body = self._get("/alarms")
        return [Alarm(**a) for a in body["alarms"]]

    def read_spindle_speeds(self) -> list[tuple[str, int]]:
        body = self._get("/spindles")
        return [(s["name"], int(s["actual_rpm"])) for s in body["spindles"]]

    def read_pmc(self, start: PmcAddress, data_type: PmcDataType, count: int) -> list[int]:
        params = {"type": start.type, "start": start.number, "data_type": data_type.value, "count": count}
        body = self._get("/pmc", params)
        return [int(v) for v in body["values"]]


# ---------------------------------------------------------------------------
# ダミー
# ---------------------------------------------------------------------------


class FakeCollector:
    """収集ツールに接続せずダミーデータを返す仮実装。"""

    source = "fake"

    def __init__(self) -> None:
        # テストや動作確認で書き換えられるように属性で持つ
        self.alarms: list[Alarm] = [
            Alarm(type="PS", number=10, code="PS0010", message="IMPROPER G-CODE"),
            Alarm(type="OT", number=506, code="OT0506", message="POSITIVE OVERTRAVEL(SOFT 1)", axis="1"),
        ]
        self.spindles: list[tuple[str, int]] = [("S1", 1200), ("S2", 0)]
        self.pmc_memory: dict[str, dict[int, int]] = {}

    def read_alarms(self) -> list[Alarm]:
        return list(self.alarms)

    def read_spindle_speeds(self) -> list[tuple[str, int]]:
        return list(self.spindles)

    def read_pmc(self, start: PmcAddress, data_type: PmcDataType, count: int) -> list[int]:
        size = data_type.size
        values = []
        for i in range(count):
            first = start.number + i * size
            raw = bytes(self._byte(start.type, first + j) for j in range(size))
            values.append(int.from_bytes(raw, "little"))  # FOCAS はリトルエンディアン
        return values

    def _byte(self, adr_type: str, number: int) -> int:
        """未設定のアドレスはアドレス番号から決まる値を返す（毎回同じ値になる）。"""
        return self.pmc_memory.get(adr_type, {}).get(number, number % 256)


def create_collector() -> CncCollector:
    """設定（CNC_COLLECTOR）に応じた収集処理を生成する。"""
    kind = settings.cnc_collector
    if kind == "http":
        return HttpCollector(settings.collector_url, settings.collector_timeout)
    if kind == "fake":
        return FakeCollector()
    raise CncError(f"CNC_COLLECTOR の値が不正です: {kind!r}（http / fake）")
