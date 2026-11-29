"""データ取得の実装（バックエンド）。

- FocasBackend: FOCAS2 で CNC GUIDE / 実機から読む
- FakeBackend : CNC なしで動作確認するためのダミー

どちらも同じメソッドを持ち、HTTP 層（api.py）はこれだけを呼ぶ。
戻り値は JSON にそのまま変換できる dict / list にする。
"""

from __future__ import annotations

import logging

from cnc_collector.focas import RECONNECT_CODES, FocasError, Fwlib

logger = logging.getLogger(__name__)

# PMC アドレス種別 → FOCAS の adr_type
PMC_ADDRESS_TYPES = {
    "G": 0,  # PMC → CNC
    "F": 1,  # CNC → PMC
    "Y": 2,
    "X": 3,
    "A": 4,
    "R": 5,
    "T": 6,
    "K": 7,
    "C": 8,
    "D": 9,
    "E": 12,
}

# 読み取り単位 → (FOCAS の data_type, バイト数)
PMC_DATA_TYPES = {"byte": (0, 1), "word": (1, 2), "long": (2, 4)}

# アラーム種別番号 → 表示名（30i / 0i-F 系。機種により異なるので要確認）
ALARM_TYPES = {
    0: "SW",
    1: "PW",
    2: "IO",
    3: "PS",
    4: "OT",
    5: "OH",
    6: "SV",
    7: "SR",
    8: "MC",
    9: "SP",
    10: "DS",
    11: "IE",
    12: "BG",
    13: "SN",
    15: "EX",
    19: "PC",
}


class BackendError(Exception):
    """CNC からの読み取りに失敗した。code は FOCAS のエラー名など。"""

    def __init__(self, message: str, code: str = "ERROR") -> None:
        super().__init__(message)
        self.code = code


def _alarm(type_no: int, number: int, message: str, axis: int) -> dict:
    type_name = ALARM_TYPES.get(type_no, f"T{type_no}")
    return {
        "type": type_name,
        "number": number,
        "code": f"{type_name}{number:04d}",
        "message": message,
        "axis": str(axis) if axis > 0 else None,  # 軸番号（軸名への変換は今後）
    }


class FakeBackend:
    """CNC に接続せずダミーデータを返す。"""

    source = "fake"

    def __init__(self) -> None:
        self.alarms = [
            _alarm(3, 10, "IMPROPER G-CODE", 0),
            _alarm(4, 506, "POSITIVE OVERTRAVEL(SOFT 1)", 1),
        ]
        self.spindles = [{"name": "S1", "actual_rpm": 1200}, {"name": "S2", "actual_rpm": 0}]
        self.pmc_memory: dict[str, dict[int, int]] = {}

    def describe(self) -> str:
        return "fake"

    def read_alarms(self) -> list[dict]:
        return list(self.alarms)

    def read_spindles(self) -> list[dict]:
        return list(self.spindles)

    def read_pmc(self, adr_type: str, start: int, data_type: str, count: int) -> list[int]:
        _, size = PMC_DATA_TYPES[data_type]
        mem = self.pmc_memory.get(adr_type, {})
        values = []
        for i in range(count):
            first = start + i * size
            raw = bytes(mem.get(first + j, (first + j) % 256) for j in range(size))
            values.append(int.from_bytes(raw, "little"))
        return values

    def close(self) -> None:
        pass


class FocasBackend:
    """FOCAS2 で CNC から読む。

    接続ハンドルは使い回し、通信エラー時は 1 回だけ再接続して再試行する。
    FOCAS のハンドルはスレッドをまたいで使わないこと（api.py はシングルスレッドで動かす）。
    """

    source = "focas"

    def __init__(self, dll_path: str, cnc_host: str, cnc_port: int, timeout: int) -> None:
        self._lib = Fwlib(dll_path)
        self._host = cnc_host
        self._port = cnc_port
        self._timeout = timeout
        self._handle: int | None = None

    def describe(self) -> str:
        return f"focas {self._host}:{self._port}"

    def _connect(self) -> int:
        if self._handle is None:
            logger.info("connecting to CNC %s:%s", self._host, self._port)
            self._handle = self._lib.connect(self._host, self._port, self._timeout)
        return self._handle

    def close(self) -> None:
        if self._handle is not None:
            self._lib.disconnect(self._handle)
            self._handle = None
            logger.info("disconnected from CNC")

    def _call(self, fn):
        """fn(handle) を実行する。通信エラーなら再接続して 1 回だけ再試行する。"""
        for attempt in (1, 2):
            try:
                return fn(self._connect())
            except FocasError as e:
                if e.code in RECONNECT_CODES and attempt == 1:
                    logger.warning("%s; reconnecting", e)
                    self._handle = None  # 無効なハンドルなので解放はしない
                    continue
                raise BackendError(str(e), e.name) from e
        raise AssertionError("unreachable")

    def read_alarms(self) -> list[dict]:
        msgs = self._call(lambda h: self._lib.read_alarm_messages(h))
        alarms = []
        for m in msgs:
            text = m.alm_msg[: max(m.msg_len, 0)].decode("cp932", "replace").strip()
            alarms.append(_alarm(m.type, m.alm_no, text, m.axis))
        return alarms

    def read_spindles(self) -> list[dict]:
        def read(h: int) -> list[dict]:
            names = self._lib.read_spindle_names(h)
            speeds = self._lib.read_actual_spindle_speeds(h)
            return [{"name": n or f"S{i + 1}", "actual_rpm": speeds[i]} for i, n in enumerate(names)]

        return self._call(read)

    def read_pmc(self, adr_type: str, start: int, data_type: str, count: int) -> list[int]:
        type_code, size = PMC_DATA_TYPES[data_type]
        raw = self._call(
            lambda h: self._lib.read_pmc_range(h, PMC_ADDRESS_TYPES[adr_type], type_code, start, size, count)
        )
        return [int.from_bytes(raw[i * size : (i + 1) * size], "little") for i in range(count)]
