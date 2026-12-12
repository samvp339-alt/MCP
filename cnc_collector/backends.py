"""データ取得の実装（バックエンド）。

- FocasBackend: FOCAS2 で CNC GUIDE / 実機から読む
- FakeBackend : CNC なしで動作確認するためのダミー

どちらも同じメソッドを持ち、HTTP 層（api.py）はこれだけを呼ぶ。
戻り値は JSON にそのまま変換できる dict / list にする。
"""

from __future__ import annotations

import logging
import time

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


# cnc_statinfo の値 → (略号, 説明)。30i 系の定義（機種により異なるので要確認）
STATUS_CODES = {
    "mode": {  # aut
        0: ("MDI", "MDI 運転"),
        1: ("MEM", "メモリ運転（自動運転）"),
        2: ("****", "モードなし"),
        3: ("EDIT", "編集"),
        4: ("HND", "ハンドル送り"),
        5: ("JOG", "ジョグ送り"),
        6: ("TJOG", "ティーチイン ジョグ"),
        7: ("THND", "ティーチイン ハンドル"),
        8: ("INC", "インクレメンタル送り"),
        9: ("REF", "原点復帰"),
        10: ("RMT", "リモート運転（DNC）"),
    },
    "run": {
        0: ("****", "リセット"),
        1: ("STOP", "停止"),
        2: ("HOLD", "フィードホールド（一時停止）"),
        3: ("STRT", "自動運転中"),
        4: ("MSTR", "手動数値指令中"),
    },
    "motion": {
        0: ("***", "軸移動なし"),
        1: ("MTN", "軸移動中"),
        2: ("DWL", "ドウェル中"),
    },
    "emergency": {
        0: ("----", "非常停止ではない"),
        1: ("EMG", "非常停止中"),
        2: ("RSET", "リセット中"),
        3: ("WAIT", "待機中"),
    },
    "alarm": {
        0: ("***", "アラームなし"),
        1: ("ALM", "アラーム発生中"),
        2: ("BAT", "バッテリ電圧低下"),
        3: ("FAN", "ファンの異常"),
        4: ("PS", "PS 警告"),
        5: ("FSSB", "FSSB 警告"),
        6: ("INSU", "絶縁劣化の警告"),
        7: ("ENC", "エンコーダの警告"),
        8: ("PMC", "PMC アラーム"),
    },
}

POSITION_UNITS = {0: "mm", 1: "inch", 2: "deg"}


def _status(kind: str, code: int) -> dict:
    name, label = STATUS_CODES[kind].get(code, (f"?{code}", f"不明な値（{code}）"))
    return {"code": code, "name": name, "label": label}


def _scaled(data: int, dec: int) -> float:
    """FOCAS の整数値と小数点以下の桁数から、実際の値にする（例: 12345, 3 → 12.345）。"""
    return round(data / 10**dec, dec) if dec > 0 else float(data)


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
        self.operation = {
            "mode": _status("mode", 1),
            "run": _status("run", 3),
            "motion": _status("motion", 1),
            "emergency": _status("emergency", 0),
            "alarm": _status("alarm", 1),
            "program_number": 1234,
            "main_program_number": 1000,
            "feed_rate": 1500,
            "spindle_loads": [{"name": "S1", "load": 35.0}, {"name": "S2", "load": 0.0}],
            "unavailable": [],
        }
        self.positions = [
            {"name": "X", "absolute": 120.5, "machine": -230.0, "relative": 120.5, "distance": 0.0, "unit": "mm"},
            {"name": "Y", "absolute": 45.25, "machine": -154.75, "relative": 45.25, "distance": 10.0, "unit": "mm"},
            {"name": "Z", "absolute": -12.0, "machine": -312.0, "relative": -12.0, "distance": 0.0, "unit": "mm"},
        ]

    def describe(self) -> str:
        return "fake"

    def read_operation(self) -> dict:
        return dict(self.operation)

    def read_positions(self) -> list[dict]:
        return [dict(p) for p in self.positions]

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


# 接続に失敗したあと、次に接続を試すまでの待ち時間 [秒]（失敗が続くたびに 2 倍、上限あり）
RECONNECT_BACKOFF_MIN = 5.0
RECONNECT_BACKOFF_MAX = 30.0
# 通信エラーがこの秒数より早く返ってきたときだけ、その場で再接続して再試行する
RETRY_FAST_FAIL_SEC = 1.0


class FocasBackend:
    """FOCAS2 で CNC から読む。

    接続ハンドルは使い回し、使用中のハンドルで通信エラーが出たら 1 回だけ再接続して再試行する。
    接続そのものに失敗したら、待ち時間（5 秒から倍々、最大 30 秒）が過ぎるまで接続を試さず、
    すぐにエラーを返す。CNC の電源が切れている間、接続のタイムアウト待ちで収集ツールが
    ふさがり、MCP サーバからの要求がタイムアウトするのを防ぐため。
    FOCAS のハンドルはスレッドをまたいで使わないこと（api.py はシングルスレッドで動かす）。
    """

    source = "focas"

    def __init__(self, dll_path: str, cnc_host: str, cnc_port: int, timeout: int, lib: Fwlib | None = None) -> None:
        self._lib = lib or Fwlib(dll_path)
        self._host = cnc_host
        self._port = cnc_port
        self._timeout = timeout
        self._handle: int | None = None
        self._clock = time.monotonic
        self._backoff = 0.0
        self._retry_at = 0.0
        self._connect_error: FocasError | None = None

    def describe(self) -> str:
        return f"focas {self._host}:{self._port}"

    def _connect(self) -> int:
        """ハンドルを返す。接続に失敗したら BackendError（待ち時間中は接続を試さない）。"""
        if self._handle is not None:
            return self._handle
        now = self._clock()
        if self._connect_error is not None and now < self._retry_at:
            e = self._connect_error
            raise BackendError(f"CNC に接続できません（再接続を待っています）: {e}", e.name)
        logger.info("connecting to CNC %s:%s", self._host, self._port)
        try:
            self._handle = self._lib.connect(self._host, self._port, self._timeout)
        except FocasError as e:
            self._backoff = min(max(self._backoff * 2, RECONNECT_BACKOFF_MIN), RECONNECT_BACKOFF_MAX)
            self._retry_at = self._clock() + self._backoff
            if self._connect_error is None:
                logger.warning(
                    "CNC に接続できません。%.0f 秒後から再接続を試します（失敗が続くと最大 %.0f 秒間隔）: %s",
                    self._backoff, RECONNECT_BACKOFF_MAX, e,
                )
            self._connect_error = e
            raise BackendError(f"CNC に接続できません: {e}", e.name) from e
        if self._connect_error is not None:
            logger.info("CNC に再接続しました")
        self._backoff = 0.0
        self._connect_error = None
        return self._handle

    def close(self) -> None:
        if self._handle is not None:
            self._lib.disconnect(self._handle)
            self._handle = None
            logger.info("disconnected from CNC")

    def _drop_handle(self) -> None:
        """通信エラーになったハンドルを解放して捨てる（次の要求で接続し直す）。

        EW_SOCKET / EW_HANDLE のあとも cnc_freelibhndl でハンドルを解放する。解放しないと、
        CNC の電源断や LAN の断が繰り返されるたびに DLL 側のハンドルが残り、上限に達すると
        接続できなくなるおそれがあるため。解放の失敗（すでに無効なハンドル）は無視する。
        ※実機・CNC GUIDE で、切断後の cnc_freelibhndl がすぐ返ることを確認すること（README の確認項目 4）。
        """
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            self._lib.disconnect(handle)
        except Exception as e:  # noqa: BLE001 - 解放の失敗で読み取りのエラーを隠さない
            logger.debug("cnc_freelibhndl failed (ignored): %s", e)

    def _call(self, fn):
        """fn(handle) を実行する。使用中のハンドルで通信エラーなら、再接続して 1 回だけ再試行する。

        再試行するのは、エラーがすぐに返ってきたとき（切れたハンドルを使った など）だけ。
        タイムアウトまで待ってから失敗したときに再接続まですると、1 回の要求に CNC_TIMEOUT の
        2 倍以上かかり、MCP サーバ側（COLLECTOR_TIMEOUT）が先にタイムアウトしてしまうため。
        その場合はハンドルだけ捨てて BackendError を返し、次の要求で接続し直す。
        """
        for attempt in (1, 2):
            handle = self._connect()  # 接続の失敗は BackendError（再試行しない）
            started = self._clock()
            try:
                return fn(handle)
            except FocasError as e:
                if e.code in RECONNECT_CODES:
                    self._drop_handle()
                    fast = self._clock() - started < RETRY_FAST_FAIL_SEC
                    if attempt == 1 and fast:
                        logger.warning("%s; reconnecting", e)
                        continue
                    if attempt == 1:
                        logger.warning("%s; 次の要求で再接続します", e)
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

    def read_operation(self) -> dict:
        """運転モード・運転状態・プログラム番号・送り・主軸負荷。

        運転状態（cnc_statinfo）が読めなければ BackendError。プログラム番号・送り・主軸負荷は、
        機種やオプションによって読めないことがあるので、読めなければ null にして unavailable に名前を入れる。
        """

        def read(h: int) -> dict:
            st = self._lib.read_status_info(h)
            unavailable: list[str] = []
            programs = self._optional(lambda: self._lib.read_program_numbers(h), "program_number", unavailable)
            feed = self._optional(lambda: self._lib.read_actual_feed(h), "feed_rate", unavailable)
            loads = self._optional(lambda: self._lib.read_spindle_loads(h), "spindle_loads", unavailable)
            names = self._optional(lambda: self._lib.read_spindle_names(h), "spindle_loads", []) or []
            return {
                "mode": _status("mode", st.aut),
                "run": _status("run", st.run),
                "motion": _status("motion", st.motion),
                "emergency": _status("emergency", st.emergency),
                "alarm": _status("alarm", st.alarm),
                "program_number": programs[0] if programs else None,
                "main_program_number": programs[1] if programs else None,
                "feed_rate": feed,
                "spindle_loads": None if loads is None else [
                    {"name": names[i] if i < len(names) and names[i] else f"S{i + 1}", "load": _scaled(e.data, e.dec)}
                    for i, e in enumerate(loads)
                ],
                "unavailable": unavailable,
            }

        return self._call(read)

    def read_positions(self) -> list[dict]:
        """全軸の絶対・機械・相対座標と残移動量。"""

        def read(h: int) -> list[dict]:
            axes = []
            for p in self._lib.read_positions(h):
                name = (p.abs.name + p.abs.suff).split(b"\0", 1)[0].decode("ascii", "replace").strip()
                axes.append({
                    "name": name,
                    "absolute": _scaled(p.abs.data, p.abs.dec),
                    "machine": _scaled(p.mach.data, p.mach.dec),
                    "relative": _scaled(p.rel.data, p.rel.dec),
                    "distance": _scaled(p.dist.data, p.dist.dec),
                    "unit": POSITION_UNITS.get(p.abs.unit, str(p.abs.unit)),
                })
            return axes

        return self._call(read)

    @staticmethod
    def _optional(fn, name: str, unavailable: list[str]):
        """fn() の結果。機種・オプションで読めないとき（通信エラー以外）は None にして name を記録する。"""
        try:
            return fn()
        except FocasError as e:
            if e.code in RECONNECT_CODES:  # 通信エラーは全体のエラーにする（_call が再接続する）
                raise
            logger.debug("%s は読めません: %s", name, e)
            if name not in unavailable:
                unavailable.append(name)
            return None

    def read_pmc(self, adr_type: str, start: int, data_type: str, count: int) -> list[int]:
        type_code, size = PMC_DATA_TYPES[data_type]
        raw = self._call(
            lambda h: self._lib.read_pmc_range(h, PMC_ADDRESS_TYPES[adr_type], type_code, start, size, count)
        )
        return [int.from_bytes(raw[i * size : (i + 1) * size], "little") for i in range(count)]
