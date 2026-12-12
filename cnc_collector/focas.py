"""FOCAS2 ライブラリ（Fwlib32.dll）の ctypes バインディング。

必要な関数だけを定義している。構造体は fwlib32.h に準拠。
Fwlib32.dll は 32bit DLL なので、32bit 版 Python から読み込むこと。

注意: 構造体・定数は FOCAS2 のヘッダを元に記述しているが、
実際の CNC GUIDE / DLL での動作確認はまだ行っていない。
"""

from __future__ import annotations

import ctypes
import os
import struct
import sys
from ctypes import POINTER, Structure, byref, c_char, c_long, c_short, c_ushort, c_void_p

# ---------------------------------------------------------------------------
# 戻り値
# ---------------------------------------------------------------------------

EW_OK = 0
EW_HANDLE = -8
EW_SOCKET = -16

EW_NAMES = {
    0: "EW_OK",
    1: "EW_FUNC",  # 関数が実行できない / 未対応
    2: "EW_LENGTH",  # データ長が不正
    3: "EW_NUMBER",  # 番号（アドレス範囲など）が不正
    4: "EW_ATTRIB",  # 属性（種別など）が不正
    5: "EW_DATA",  # データが不正
    6: "EW_NOOPT",  # オプションがない
    7: "EW_PROT",  # 書き込み保護
    8: "EW_OVRFLOW",  # メモリ不足
    9: "EW_PARAM",  # CNC パラメータが不正
    -1: "EW_BUSY",  # CNC がビジー
    -2: "EW_RESET",  # リセットまたは停止要求
    -8: "EW_HANDLE",  # ハンドルが無効
    -15: "EW_NODLL",  # CNC 系列ごとの DLL がない
    -16: "EW_SOCKET",  # 通信エラー（接続できない・切断された）
    -17: "EW_PROTOCOL",  # プロトコルエラー
}

# 再接続すれば回復する可能性があるエラー
RECONNECT_CODES = (EW_HANDLE, EW_SOCKET)


class FocasError(Exception):
    """FOCAS 関数が EW_OK 以外を返した。"""

    def __init__(self, func: str, code: int) -> None:
        self.func = func
        self.code = code
        self.name = EW_NAMES.get(code, f"EW_{code}")
        super().__init__(f"{func} failed: {self.name} ({code})")


# ---------------------------------------------------------------------------
# 構造体
# ---------------------------------------------------------------------------


class ODBALMMSG2(Structure):
    """cnc_rdalmmsg2 のアラーム 1 件。"""

    _fields_ = [
        ("alm_no", c_long),
        ("type", c_short),
        ("axis", c_short),
        ("dummy", c_short),
        ("msg_len", c_short),
        ("alm_msg", c_char * 64),
    ]


class ODBSPDLNAME(Structure):
    """cnc_rdspdlname の主軸名 1 件（例: 'S', '1', '\\0', '\\0'）。"""

    _fields_ = [
        ("name", c_char),
        ("suff1", c_char),
        ("suff2", c_char),
        ("suff3", c_char),
    ]


# DLL 側の MAX_SPINDLE より大きく確保しておく（書き込みはみ出し防止）
_SPINDLE_BUF = 32


class ODBACT2(Structure):
    """cnc_acts2 の結果。data[i] が主軸 i+1 の実回転数。"""

    _fields_ = [
        ("datano", c_short),
        ("type", c_short),
        ("data", c_long * _SPINDLE_BUF),
    ]


# IODBPMC のヘッダ部（type_a, type_d, datano_s, datano_e）のサイズ
PMC_HEADER_SIZE = 8

# ---------------------------------------------------------------------------
# DLL ラッパ
# ---------------------------------------------------------------------------


class Fwlib:
    """Fwlib32.dll の関数を Python から呼べるようにしたもの。"""

    def __init__(self, dll_path: str) -> None:
        if sys.platform != "win32":
            raise OSError("FOCAS2 ライブラリは Windows でのみ使用できます")

        dll_path = os.path.abspath(dll_path)
        if not os.path.isfile(dll_path):
            raise OSError(f"FOCAS2 の DLL が見つかりません: {dll_path}")

        # Fwlib32.dll が読み込む fwlibe1.dll（Ethernet 用）などを同じフォルダから探せるようにする
        self._dll_dir = os.add_dll_directory(os.path.dirname(dll_path))

        try:
            dll = ctypes.WinDLL(dll_path)  # FOCAS は __stdcall
        except OSError as e:
            bits = struct.calcsize("P") * 8
            raise OSError(
                f"DLL を読み込めません: {dll_path}（Python は {bits}bit。"
                f"Fwlib32.dll は 32bit 版 Python が必要です）: {e}"
            ) from e

        self._dll = dll
        self._declare()

    def _declare(self) -> None:
        d = self._dll

        d.cnc_allclibhndl3.argtypes = [ctypes.c_char_p, c_ushort, c_long, POINTER(c_ushort)]
        d.cnc_allclibhndl3.restype = c_short

        d.cnc_freelibhndl.argtypes = [c_ushort]
        d.cnc_freelibhndl.restype = c_short

        d.cnc_rdalmmsg2.argtypes = [c_ushort, c_short, POINTER(c_short), POINTER(ODBALMMSG2)]
        d.cnc_rdalmmsg2.restype = c_short

        d.cnc_rdspdlname.argtypes = [c_ushort, POINTER(c_short), POINTER(ODBSPDLNAME)]
        d.cnc_rdspdlname.restype = c_short

        d.cnc_acts2.argtypes = [c_ushort, c_short, POINTER(ODBACT2)]
        d.cnc_acts2.restype = c_short

        d.pmc_rdpmcrng.argtypes = [c_ushort, c_short, c_short, c_ushort, c_ushort, c_ushort, c_void_p]
        d.pmc_rdpmcrng.restype = c_short

    @staticmethod
    def _check(func: str, ret: int) -> None:
        if ret != EW_OK:
            raise FocasError(func, ret)

    # --- 接続 ---------------------------------------------------------------

    def connect(self, host: str, port: int, timeout: int) -> int:
        """CNC に接続してハンドルを返す。timeout は秒。"""
        handle = c_ushort(0)
        ret = self._dll.cnc_allclibhndl3(host.encode("ascii"), port, timeout, byref(handle))
        self._check("cnc_allclibhndl3", ret)
        return handle.value

    def disconnect(self, handle: int) -> int:
        """ハンドルを解放する。戻り値は FOCAS の戻り値（無効なハンドルなら EW_HANDLE。例外にはしない）。"""
        return self._dll.cnc_freelibhndl(handle)

    # --- アラーム -------------------------------------------------------------

    def read_alarm_messages(self, handle: int, max_count: int = 32) -> list[ODBALMMSG2]:
        """発生中のアラームを全種別まとめて読む（type=-1）。"""
        buf = (ODBALMMSG2 * max_count)()
        num = c_short(max_count)
        self._check("cnc_rdalmmsg2", self._dll.cnc_rdalmmsg2(handle, -1, byref(num), buf))
        return list(buf[: num.value])

    # --- 主軸 -----------------------------------------------------------------

    def read_spindle_names(self, handle: int, max_count: int = 8) -> list[str]:
        buf = (ODBSPDLNAME * max_count)()
        num = c_short(max_count)
        self._check("cnc_rdspdlname", self._dll.cnc_rdspdlname(handle, byref(num), buf))
        names = []
        for s in buf[: num.value]:
            raw = s.name + s.suff1 + s.suff2 + s.suff3
            names.append(raw.split(b"\0", 1)[0].decode("ascii", "replace").strip())
        return names

    def read_actual_spindle_speeds(self, handle: int) -> list[int]:
        """全主軸の実回転数（sp_no=-1）。要素数は主軸数より多いことがある。"""
        act = ODBACT2()
        self._check("cnc_acts2", self._dll.cnc_acts2(handle, -1, byref(act)))
        return list(act.data)

    # --- PMC ------------------------------------------------------------------

    def read_pmc_range(self, handle: int, adr_type: int, data_type: int, start: int, size: int, count: int) -> bytes:
        """PMC を start から count 個（1 個 size バイト）読み、データ部の生バイト列を返す。"""
        nbytes = size * count
        end = start + nbytes - 1
        length = PMC_HEADER_SIZE + nbytes
        buf = ctypes.create_string_buffer(length + 8)  # 余裕を持たせる
        ret = self._dll.pmc_rdpmcrng(handle, adr_type, data_type, start, end, length, buf)
        self._check("pmc_rdpmcrng", ret)
        return buf.raw[PMC_HEADER_SIZE:length]
