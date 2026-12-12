"""CNC データ収集処理とのインターフェース。

MCP ツールはこの CncCollector プロトコルだけに依存する。

- HttpCollector: 別プロセスの CNC データ収集ツール（cnc_collector）をローカル HTTP で呼ぶ。
                 Fwlib32.dll（32bit）を使うため、収集ツールは 32bit Python で動かす
- FakeCollector: 収集ツールなしで MCP 側だけを動作確認するためのダミー
"""

import http.client
import json
import socket
import threading
from collections.abc import Callable
from datetime import datetime
from typing import Any, Protocol, TypeVar
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from config.settings import settings
from src.cnc.models import (
    Alarm,
    AlarmCount,
    AlarmEvent,
    PmcAddress,
    PmcDataType,
    SpindleSample,
    SpindleStats,
)

T = TypeVar("T")


class CncError(Exception):
    """CNC との通信・読み取りで起きた想定内のエラー。"""


class CncCollector(Protocol):
    """収集処理が実装すべきインターフェース。

    実装は同期（ブロッキング）でよい。複数のスレッドから同時に呼ばれてもよいようにする。
    失敗時は CncError を送出する。
    source は、そのスレッドで直近に読み取ったデータの取得元（fake / focas など）。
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

    def read_alarm_history(self, since: str, limit: int) -> list[AlarmEvent]:
        """since（ISO 8601）以降のアラームの発生・解除を新しい順に返す。"""
        ...

    def read_alarm_counts(self, since: str, until: str | None = None) -> list[AlarmCount]:
        """since 以降（until があればその前まで）のアラームのコードごとの発生回数（件数の上限なし）。"""
        ...

    def read_spindle_history(
        self, since: str, spindle: str | None, limit: int, until: str | None = None
    ) -> tuple[list[SpindleStats], list[SpindleSample]]:
        """since 以降（until があればその前まで）の主軸回転数の統計と、最近の記録（古い順）を返す。"""
        ...


# ---------------------------------------------------------------------------
# HTTP（CNC データ収集ツール）
# ---------------------------------------------------------------------------

# 収集ツールが返すエラーコードごとの「次にすること」
ERROR_HINTS = {
    "EW_SOCKET": "CNC GUIDE（または実機）が起動しているか、FOCAS 通信（ポート 8193）が有効か確認するようユーザーに伝えてください。",
    "EW_HANDLE": "CNC との接続が切れました。CNC GUIDE（または実機）が起動しているか確認するようユーザーに伝えてください。",
    "EW_NUMBER": "指定したアドレスや番号がこの CNC の範囲外です。PMC の場合はアドレスを確認してください。",
    "EW_ATTRIB": "指定した種別はこの CNC では使えません。",
    "EW_NOOPT": "この機能に必要なオプションが CNC にありません。",
    "EW_BUSY": "CNC が処理中です。少し待ってから再度試してください。",
    "HISTORY_DISABLED": "履歴は記録されていません。収集ツールを --db を指定して起動する必要があります。",
    "UNAUTHORIZED": "MCP サーバの COLLECTOR_TOKEN が、収集ツールのトークンと一致しているか確認してください。",
    "NOT_FOUND": "収集ツールの版が古い可能性があります。MCP サーバと同じ版の収集ツールを起動してください。",
}


class HttpCollector:
    """CNC データ収集ツール（cnc_collector）のローカル HTTP API を呼ぶ。

    複数のスレッドから同時に呼んでよい（MCP のツールはワーカースレッドで並行に動く）。
    source（取得元）はスレッドごとに持つので、ほかのスレッドの応答で書き換わらない。
    """

    def __init__(self, base_url: str, timeout: float, token: str | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._local = threading.local()

    @property
    def source(self) -> str:
        """このスレッドで直近に受け取った応答の取得元（focas / fake）。まだなければ http。"""
        return getattr(self._local, "source", "http")

    def _timeout_message(self) -> str:
        return (
            f"CNC データ収集ツールの応答がタイムアウトしました（{self.timeout} 秒）。"
            f"収集ツール（{self.base_url}）が起動しているか、CNC との通信状態を確認してください"
        )

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        if params:
            url += "?" + urlencode({k: v for k, v in params.items() if v is not None})
        try:
            with urlopen(Request(url, headers=self._headers), timeout=self.timeout) as res:
                body = json.load(res)
        except HTTPError as e:
            raise CncError(self._error_message(e)) from e
        except URLError as e:
            if isinstance(e.reason, (TimeoutError, socket.timeout)):
                raise CncError(self._timeout_message()) from e
            raise CncError(
                f"CNC データ収集ツールに接続できません（{self.base_url}）。"
                f"収集ツール（python -m cnc_collector）を起動するようユーザーに依頼してください: {e.reason}"
            ) from e
        except TimeoutError as e:
            raise CncError(self._timeout_message()) from e
        except json.JSONDecodeError as e:
            raise CncError("CNC データ収集ツールの応答が JSON ではありません") from e
        except (OSError, http.client.HTTPException) as e:  # 応答の途中で切断された など
            raise CncError(f"CNC データ収集ツールとの通信が途中で切れました（{self.base_url}）: {e}") from e

        if not isinstance(body, dict):
            raise CncError("CNC データ収集ツールの応答の形式が想定と違います。" + ERROR_HINTS["NOT_FOUND"])
        self._local.source = str(body.get("source", "unknown"))
        return body

    @staticmethod
    def _parse(path: str, convert: Callable[[], T]) -> T:
        """応答を変換する。項目が足りない・型が違う（収集ツールの版が違う）ときは CncError。"""
        try:
            return convert()
        except (KeyError, TypeError, ValueError) as e:  # pydantic の ValidationError は ValueError
            raise CncError(
                f"CNC データ収集ツールの応答（{path}）の形式が想定と違います（{type(e).__name__}: {e}）。"
                + ERROR_HINTS["NOT_FOUND"]
            ) from e

    @staticmethod
    def _error_message(e: HTTPError) -> str:
        try:
            err = json.load(e)["error"]
        except Exception:  # noqa: BLE001 - エラー応答の本文が読めなくても、HTTP の状態だけは返す
            return f"HTTP {e.code} {e.reason}"
        message = f"{err['code']}: {err['message']}"
        hint = ERROR_HINTS.get(err["code"])
        return f"{message}。{hint}" if hint else message

    def read_alarms(self) -> list[Alarm]:
        body = self._get("/alarms")
        return self._parse("/alarms", lambda: [Alarm(**a) for a in body["alarms"]])

    def read_spindle_speeds(self) -> list[tuple[str, int]]:
        body = self._get("/spindles")
        return self._parse("/spindles", lambda: [(str(s["name"]), int(s["actual_rpm"])) for s in body["spindles"]])

    def read_pmc(self, start: PmcAddress, data_type: PmcDataType, count: int) -> list[int]:
        params = {"type": start.type, "start": start.number, "data_type": data_type.value, "count": count}
        body = self._get("/pmc", params)
        return self._parse("/pmc", lambda: [int(v) for v in body["values"]])

    def read_alarm_history(self, since: str, limit: int) -> list[AlarmEvent]:
        body = self._get("/history/alarms", {"since": since, "limit": limit})
        return self._parse(
            "/history/alarms", lambda: [AlarmEvent(**e, active=e.get("cleared_at") is None) for e in body["events"]]
        )

    def read_alarm_counts(self, since: str, until: str | None = None) -> list[AlarmCount]:
        body = self._get("/history/alarm_counts", {"since": since, "until": until})
        return self._parse("/history/alarm_counts", lambda: [AlarmCount(**c) for c in body["counts"]])

    def read_spindle_history(
        self, since: str, spindle: str | None, limit: int, until: str | None = None
    ) -> tuple[list[SpindleStats], list[SpindleSample]]:
        body = self._get("/history/spindles", {"since": since, "until": until, "name": spindle, "limit": limit})
        return self._parse(
            "/history/spindles",
            lambda: ([SpindleStats(**s) for s in body["stats"]], [SpindleSample(**s) for s in body["samples"]]),
        )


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
        self.alarm_events: list[AlarmEvent] = [
            AlarmEvent(
                type="SV", number=401, code="SV0401", message="IMPROPER V_READY OFF",
                axis="1", occurred_at="2026-11-30T08:12:00+09:00", cleared_at="2026-11-30T08:20:10+09:00", active=False,
            ),
        ]
        self.spindle_stats: list[SpindleStats] = [
            SpindleStats(name="S1", samples=3, min_rpm=0, max_rpm=1200, avg_rpm=800.0,
                         first_at="2026-11-30T09:00:00+09:00", last_at="2026-11-30T09:00:20+09:00",
                         running_samples=2, avg_running_rpm=1200.0),
        ]
        self.baseline_spindle_stats: list[SpindleStats] | None = None  # 傾向の比較の基準（テスト用）
        self.spindle_samples: list[SpindleSample] = [
            SpindleSample(recorded_at="2026-11-30T09:00:00+09:00", name="S1", actual_rpm=0),
            SpindleSample(recorded_at="2026-11-30T09:00:10+09:00", name="S1", actual_rpm=1200),
            SpindleSample(recorded_at="2026-11-30T09:00:20+09:00", name="S1", actual_rpm=1200),
        ]

    def read_alarms(self) -> list[Alarm]:
        return [a.model_copy() for a in self.alarms]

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

    def read_alarm_history(self, since: str, limit: int) -> list[AlarmEvent]:
        return [e.model_copy() for e in self.alarm_events][:limit]

    def read_alarm_counts(self, since: str, until: str | None = None) -> list[AlarmCount]:
        start = datetime.fromisoformat(since)
        end = datetime.fromisoformat(until) if until else None
        counts: dict[str, AlarmCount] = {}
        for e in self.alarm_events:
            occurred = datetime.fromisoformat(e.occurred_at)
            if e.continued or occurred < start or (end is not None and occurred >= end):
                continue
            item = counts.setdefault(e.code, AlarmCount(code=e.code, message=e.message, count=0))
            item.count += 1
        return sorted(counts.values(), key=lambda c: (-c.count, c.code))

    def read_spindle_history(
        self, since: str, spindle: str | None, limit: int, until: str | None = None
    ) -> tuple[list[SpindleStats], list[SpindleSample]]:
        # 期間（since / until）は見ない。baseline_spindle_stats があれば until 指定時（比較の基準）に返す
        if until is not None and self.baseline_spindle_stats is not None:
            return [s for s in self.baseline_spindle_stats if spindle in (None, s.name)], []
        stats = [s for s in self.spindle_stats if spindle in (None, s.name)]
        samples = [s for s in self.spindle_samples if spindle in (None, s.name)][-limit:]
        return stats, samples


def create_collector() -> CncCollector:
    """設定（CNC_COLLECTOR）に応じた収集処理を生成する。"""
    kind = settings.cnc_collector
    if kind == "http":
        return HttpCollector(settings.collector_url, settings.collector_timeout, settings.collector_token)
    if kind == "fake":
        return FakeCollector()
    raise CncError(f"CNC_COLLECTOR の値が不正です: {kind!r}（http / fake）")
