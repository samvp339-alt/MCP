"""CNC データ収集処理とのインターフェース。

MCP ツールはこの CncCollector プロトコルだけに依存する。

- HttpCollector: 別プロセスの CNC データ収集ツール（cnc_collector）をローカル HTTP で呼ぶ。
                 Fwlib32.dll（32bit）を使うため、収集ツールは 32bit Python で動かす
- FakeCollector: 収集ツールなしで MCP 側だけを動作確認するためのダミー

複数の機械を見るときは、機械ごとに収集ツールを 1 つ起動し（ポートと履歴 DB を分ける）、
CNC_MACHINES で機械名と URL を対応付ける（create_collectors）。
"""

import http.client
import json
import re
import socket
import threading
import unicodedata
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
    AxisPosition,
    Operation,
    PmcAddress,
    PmcDataType,
    SpindleLoad,
    SpindleSample,
    SpindleStats,
    StatusCode,
)

T = TypeVar("T")


class CncError(Exception):
    """CNC との通信・読み取りで起きた想定内のエラー。"""


class CncCollector(Protocol):
    """収集処理が実装すべきインターフェース。

    実装は同期（ブロッキング）でよい。複数のスレッドから同時に呼ばれてもよいようにする。
    失敗時は CncError を送出する。
    source は、そのスレッドで直近に読み取ったデータの取得元（fake / focas など）。
    machine は機械名（CNC_MACHINES で付けた名前。1 台だけで名前がなければ空）。
    """

    source: str
    machine: str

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

    def read_operation(self) -> Operation:
        """運転モード・運転状態・プログラム番号・送り・主軸負荷を返す。"""
        ...

    def read_positions(self) -> list[AxisPosition]:
        """各軸の位置（絶対・機械・相対・残移動量）を返す。"""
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

    def __init__(self, base_url: str, timeout: float, token: str | None = None, machine: str = "") -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.machine = machine
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._local = threading.local()
        # エラーメッセージに出す接続先（複数台のときは機械名も）
        self._where = f"{machine}: {self.base_url}" if machine else self.base_url

    @property
    def source(self) -> str:
        """このスレッドで直近に受け取った応答の取得元（focas / fake）。まだなければ http。"""
        return getattr(self._local, "source", "http")

    def _timeout_message(self) -> str:
        return (
            f"CNC データ収集ツールの応答がタイムアウトしました（{self.timeout} 秒）。"
            f"収集ツール（{self._where}）が起動しているか、CNC との通信状態を確認してください"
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
                f"CNC データ収集ツールに接続できません（{self._where}）。"
                f"収集ツール（python -m cnc_collector）を起動するようユーザーに依頼してください: {e.reason}"
            ) from e
        except TimeoutError as e:
            raise CncError(self._timeout_message()) from e
        except json.JSONDecodeError as e:
            raise CncError("CNC データ収集ツールの応答が JSON ではありません") from e
        except (OSError, http.client.HTTPException) as e:  # 応答の途中で切断された など
            raise CncError(f"CNC データ収集ツールとの通信が途中で切れました（{self._where}）: {e}") from e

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

    def read_operation(self) -> Operation:
        body = self._get("/operation")
        return self._parse("/operation", lambda: Operation(**body["operation"]))

    def read_positions(self) -> list[AxisPosition]:
        body = self._get("/positions")
        return self._parse("/positions", lambda: [AxisPosition(**a) for a in body["axes"]])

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

    def __init__(self, machine: str = "") -> None:
        self.machine = machine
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
        self.operation = Operation(
            mode=StatusCode(code=1, name="MEM", label="メモリ運転（自動運転）"),
            run=StatusCode(code=3, name="STRT", label="自動運転中"),
            motion=StatusCode(code=1, name="MTN", label="軸移動中"),
            emergency=StatusCode(code=0, name="----", label="非常停止ではない"),
            alarm=StatusCode(code=1, name="ALM", label="アラーム発生中"),
            program_number=1234,
            main_program_number=1000,
            feed_rate=1500,
            spindle_loads=[SpindleLoad(name="S1", load=35.0), SpindleLoad(name="S2", load=0.0)],
        )
        self.positions: list[AxisPosition] = [
            AxisPosition(name="X", absolute=120.5, machine=-230.0, relative=120.5, distance=0.0, unit="mm"),
            AxisPosition(name="Y", absolute=45.25, machine=-154.75, relative=45.25, distance=10.0, unit="mm"),
            AxisPosition(name="Z", absolute=-12.0, machine=-312.0, relative=-12.0, distance=0.0, unit="mm"),
        ]

    def read_alarms(self) -> list[Alarm]:
        return [a.model_copy() for a in self.alarms]

    def read_spindle_speeds(self) -> list[tuple[str, int]]:
        return list(self.spindles)

    def read_operation(self) -> Operation:
        return self.operation.model_copy(deep=True)

    def read_positions(self) -> list[AxisPosition]:
        return [p.model_copy() for p in self.positions]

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


def parse_machines(text: str) -> list[tuple[str, str]]:
    """CNC_MACHINES（「機械名=URL」をカンマか改行で区切ったもの）を [(機械名, URL)] にする。"""
    machines: list[tuple[str, str]] = []
    seen: set[str] = set()
    for part in re.split(r"[,\n]+", text):
        part = part.strip()
        if not part:
            continue
        name, sep, url = part.partition("=")
        name, url = name.strip(), url.strip()
        if not sep or not name or not url:
            raise CncError(f"CNC_MACHINES の書き方が不正です: {part!r}（例: 1号機=http://127.0.0.1:8800,2号機=http://127.0.0.1:8801）")
        key = normalize_machine(name)
        if key in seen:
            raise CncError(f"CNC_MACHINES に同じ機械名が 2 回あります: {name}")
        seen.add(key)
        machines.append((name, url))
    return machines


def normalize_machine(name: str) -> str:
    """機械名を比べるための形（全角・半角、大文字・小文字、空白の違いを無視する）。"""
    return unicodedata.normalize("NFKC", name).replace(" ", "").casefold()


def create_collectors() -> dict[str, CncCollector]:
    """設定（CNC_COLLECTOR / CNC_MACHINES）に応じた収集処理を、機械名 → 収集処理 で返す。

    CNC_MACHINES が空なら、COLLECTOR_URL の 1 台だけ（機械名は空）。
    """
    kind = settings.cnc_collector
    if kind not in ("http", "fake"):
        raise CncError(f"CNC_COLLECTOR の値が不正です: {kind!r}（http / fake）")
    machines = parse_machines(settings.cnc_machines) or [("", settings.collector_url)]
    if kind == "fake":
        return {name: FakeCollector(name) for name, _ in machines}
    return {
        name: HttpCollector(url, settings.collector_timeout, settings.collector_token, machine=name)
        for name, url in machines
    }


def create_collector() -> CncCollector:
    """1 台目の収集処理（1 台だけを扱う処理向け）。"""
    return next(iter(create_collectors().values()))
