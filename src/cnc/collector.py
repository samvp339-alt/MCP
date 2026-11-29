"""CNC データ収集処理とのインターフェース。

MCP ツールはこの CncCollector プロトコルだけに依存する。
現在は FakeCollector（ダミーデータ）のみ実装済み。
FOCAS 経由で CNC GUIDE / 実機から読む FocasCollector は今後実装する。
"""

from typing import Protocol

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
    """

    source: str

    def read_alarms(self) -> list[Alarm]:
        """発生中のアラームを返す（cnc_rdalmmsg2 相当）。"""
        ...

    def read_spindle_speeds(self) -> list[tuple[str, int]]:
        """主軸ごとの (主軸名, 実回転数[min^-1]) を返す（cnc_acts2 相当）。"""
        ...

    def read_pmc(self, start: PmcAddress, data_type: PmcDataType, count: int) -> list[int]:
        """start から count 個の値を返す（pmc_rdpmcrng 相当）。

        data_type が word / long の場合、アドレスは size バイトずつ進む。
        """
        ...


class FakeCollector:
    """CNC に接続せずダミーデータを返す仮実装。"""

    source = "fake"

    def __init__(self) -> None:
        # テストや動作確認で書き換えられるように属性で持つ
        self.alarms: list[Alarm] = [
            Alarm(type="PS", number=10, code="PS0010", message="IMPROPER G-CODE"),
            Alarm(type="OT", number=506, code="OT0506", message="POSITIVE OVERTRAVEL(SOFT 1)", axis="X"),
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
    if kind == "fake":
        return FakeCollector()
    if kind == "focas":
        raise CncError("FOCAS 収集処理はまだ実装されていません。CNC_COLLECTOR=fake を使ってください。")
    raise CncError(f"CNC_COLLECTOR の値が不正です: {kind!r}（fake / focas）")
