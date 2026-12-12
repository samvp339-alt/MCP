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


# --- 運転状態・プログラム番号・送り・主軸負荷・位置 ----------------------------
# 構造体は Series 30i / 31i / 32i / 0i-F 系の定義に合わせている（機種により異なる）。
# ※実機・CNC GUIDE での確認はまだ（README の確認項目 6〜9）。


class ODBST(Structure):
    """cnc_statinfo の結果（30i 系の定義）。"""

    _fields_ = [
        ("hdck", c_short),  # 手動ハンドル再トレース
        ("tmmode", c_short),  # T/M モード
        ("aut", c_short),  # 運転モード（MDI / MEM / EDIT / JOG など）
        ("run", c_short),  # 運転状態（リセット / 停止 / ホールド / 起動中）
        ("motion", c_short),  # 軸移動・ドウェル
        ("mstb", c_short),  # M・S・T・B 機能の実行中
        ("emergency", c_short),  # 非常停止
        ("alarm", c_short),  # アラーム
        ("edit", c_short),  # 編集状態
    ]


class ODBPRO(Structure):
    """cnc_rdprgnum の結果（30i 系は 8 桁の O 番号を扱うため long）。"""

    _fields_ = [
        ("dummy", c_short * 2),
        ("data", c_long),  # 実行中のプログラム番号
        ("mdata", c_long),  # メインプログラム番号
    ]


class ODBACT(Structure):
    """cnc_actf の結果（実際の送り速度）。"""

    _fields_ = [
        ("dummy", c_short * 2),
        ("data", c_long),
    ]


class LOADELM(Structure):
    """主軸の負荷メータ 1 件。値は data / 10^dec。"""

    _fields_ = [
        ("data", c_long),
        ("dec", c_short),
        ("unit", c_short),
        ("name", c_char),
        ("suff1", c_char),
        ("suff2", c_char),
        ("reserve", c_char),
    ]


class ODBSPLOAD(Structure):
    """cnc_rdspmeter の結果 1 件（主軸ごと）。"""

    _fields_ = [
        ("spload", LOADELM),  # 負荷 [%]
        ("spspeed", LOADELM),  # モータ速度
    ]


class POSELM(Structure):
    """位置 1 件。値は data / 10^dec。unit: 0=mm, 1=inch, 2=degree。"""

    _fields_ = [
        ("data", c_long),
        ("dec", c_short),
        ("unit", c_short),
        ("disp", c_short),
        ("name", c_char),
        ("suff", c_char),
    ]


class ODBPOS(Structure):
    """cnc_rdposition の結果 1 件（軸ごと）。"""

    _fields_ = [
        ("abs", POSELM),  # 絶対座標
        ("mach", POSELM),  # 機械座標
        ("rel", POSELM),  # 相対座標
        ("dist", POSELM),  # 残移動量
    ]


# DLL 側の最大軸数より大きく確保しておく（書き込みはみ出し防止）
_AXIS_BUF = 32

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

        d.cnc_statinfo.argtypes = [c_ushort, POINTER(ODBST)]
        d.cnc_statinfo.restype = c_short

        d.cnc_rdprgnum.argtypes = [c_ushort, POINTER(ODBPRO)]
        d.cnc_rdprgnum.restype = c_short

        d.cnc_actf.argtypes = [c_ushort, POINTER(ODBACT)]
        d.cnc_actf.restype = c_short

        d.cnc_rdspmeter.argtypes = [c_ushort, c_short, POINTER(c_short), POINTER(ODBSPLOAD)]
        d.cnc_rdspmeter.restype = c_short

        d.cnc_rdposition.argtypes = [c_ushort, c_short, POINTER(c_short), POINTER(ODBPOS)]
        d.cnc_rdposition.restype = c_short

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

    # --- 運転状態・プログラム番号・送り・主軸負荷・位置 ----------------------

    def read_status_info(self, handle: int) -> ODBST:
        st = ODBST()
        self._check("cnc_statinfo", self._dll.cnc_statinfo(handle, byref(st)))
        return st

    def read_program_numbers(self, handle: int) -> tuple[int, int]:
        """(実行中のプログラム番号, メインプログラム番号)。"""
        pro = ODBPRO()
        self._check("cnc_rdprgnum", self._dll.cnc_rdprgnum(handle, byref(pro)))
        return pro.data, pro.mdata

    def read_actual_feed(self, handle: int) -> int:
        """実際の送り速度（mm/min または inch/min）。"""
        act = ODBACT()
        self._check("cnc_actf", self._dll.cnc_actf(handle, byref(act)))
        return act.data

    def read_spindle_loads(self, handle: int) -> list[LOADELM]:
        """全主軸の負荷メータ（type=0: 負荷だけ）。"""
        buf = (ODBSPLOAD * _SPINDLE_BUF)()
        num = c_short(_SPINDLE_BUF)
        self._check("cnc_rdspmeter", self._dll.cnc_rdspmeter(handle, 0, byref(num), buf))
        return [buf[i].spload for i in range(num.value)]

    def read_positions(self, handle: int) -> list[ODBPOS]:
        """全軸の位置（type=-1: 絶対・機械・相対・残移動量）。"""
        buf = (ODBPOS * _AXIS_BUF)()
        num = c_short(_AXIS_BUF)
        self._check("cnc_rdposition", self._dll.cnc_rdposition(handle, -1, byref(num), buf))
        return list(buf[: num.value])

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
