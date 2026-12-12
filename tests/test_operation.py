"""運転状態・位置のテスト: FOCAS の構造体・バックエンド・収集ツールの API・MCP ツール。

FOCAS の部分は実機・CNC GUIDE で未確認。ここでは構造体の大きさと、値の変換・読めないときの扱いを確かめる。
"""

import ctypes

import pytest

from cnc_collector import focas
from cnc_collector.backends import BackendError, FocasBackend
from cnc_collector.focas import EW_SOCKET, FocasError
from src.cnc.collector import CncError, FakeCollector, HttpCollector
from src.server import mcp
from src.tools import cnc

EW_FUNC = 1


# ---------------------------------------------------------------------------
# FOCAS の構造体（fwlib32.h の 30i 系の定義と同じ大きさか）
# ---------------------------------------------------------------------------


@pytest.mark.skipif(ctypes.sizeof(ctypes.c_long) != 4, reason="Fwlib32.dll（Windows）の long は 4 バイト")
@pytest.mark.parametrize(
    "struct, size",
    [(focas.ODBST, 18), (focas.ODBPRO, 12), (focas.ODBACT, 8), (focas.LOADELM, 12), (focas.ODBSPLOAD, 24),
     (focas.POSELM, 12), (focas.ODBPOS, 48)],
)
def test_struct_sizes(struct, size):
    assert ctypes.sizeof(struct) == size


# ---------------------------------------------------------------------------
# FocasBackend（DLL の代わりに FakeLib を使う）
# ---------------------------------------------------------------------------


def _elm(cls, data, dec, **kw):
    e = cls()
    e.data, e.dec = data, dec
    for k, v in kw.items():
        setattr(e, k, v)
    return e


class FakeLib:
    def __init__(self, fail: dict[str, int] | None = None):
        self.fail = fail or {}  # 関数名 → 返すエラーコード

    def _maybe_fail(self, name):
        if name in self.fail:
            raise FocasError(name, self.fail[name])

    def connect(self, host, port, timeout):
        return 1

    def disconnect(self, handle):
        return 0

    def read_status_info(self, h):
        self._maybe_fail("cnc_statinfo")
        st = focas.ODBST()
        st.aut, st.run, st.motion, st.emergency, st.alarm = 1, 2, 0, 1, 0
        return st

    def read_program_numbers(self, h):
        self._maybe_fail("cnc_rdprgnum")
        return 12345678, 1000

    def read_actual_feed(self, h):
        self._maybe_fail("cnc_actf")
        return 800

    def read_spindle_loads(self, h):
        self._maybe_fail("cnc_rdspmeter")
        return [_elm(focas.LOADELM, 425, 1), _elm(focas.LOADELM, 0, 0)]

    def read_spindle_names(self, h):
        return ["S1", ""]

    def read_positions(self, h):
        self._maybe_fail("cnc_rdposition")
        p = focas.ODBPOS()
        p.abs = _elm(focas.POSELM, 123456, 3, unit=0, name=b"X", suff=b"\0")
        p.mach = _elm(focas.POSELM, -230000, 3, unit=0)
        p.rel = _elm(focas.POSELM, 123456, 3, unit=0)
        p.dist = _elm(focas.POSELM, 0, 3, unit=0)
        b = focas.ODBPOS()
        b.abs = _elm(focas.POSELM, 900000, 4, unit=2, name=b"B", suff=b"\0")
        return [p, b]


def backend(lib):
    return FocasBackend("unused.dll", "192.0.2.1", 8193, 10, lib=lib)


def test_read_operation_converts_values():
    op = backend(FakeLib()).read_operation()
    assert op["mode"] == {"code": 1, "name": "MEM", "label": "メモリ運転（自動運転）"}
    assert op["run"]["name"] == "HOLD"
    assert op["emergency"]["name"] == "EMG"
    assert op["program_number"] == 12345678
    assert op["feed_rate"] == 800
    assert op["spindle_loads"] == [{"name": "S1", "load": 42.5}, {"name": "S2", "load": 0.0}]
    assert op["unavailable"] == []


def test_read_operation_skips_unsupported_items():
    op = backend(FakeLib(fail={"cnc_rdspmeter": EW_FUNC, "cnc_actf": EW_FUNC})).read_operation()
    assert op["spindle_loads"] is None
    assert op["feed_rate"] is None
    assert op["unavailable"] == ["feed_rate", "spindle_loads"]
    assert op["program_number"] == 12345678


def test_read_operation_communication_error_fails_whole():
    with pytest.raises(BackendError):
        backend(FakeLib(fail={"cnc_rdspmeter": EW_SOCKET})).read_operation()


def test_read_operation_status_error_fails_whole():
    with pytest.raises(BackendError, match="cnc_statinfo"):
        backend(FakeLib(fail={"cnc_statinfo": EW_FUNC})).read_operation()


def test_read_positions():
    axes = backend(FakeLib()).read_positions()
    assert axes[0] == {"name": "X", "absolute": 123.456, "machine": -230.0, "relative": 123.456, "distance": 0.0, "unit": "mm"}
    assert axes[1]["name"] == "B"
    assert axes[1]["absolute"] == 90.0
    assert axes[1]["unit"] == "deg"


def test_unknown_status_value():
    lib = FakeLib()
    original = lib.read_status_info

    def odd(h):
        st = original(h)
        st.aut = 99
        return st

    lib.read_status_info = odd
    assert backend(lib).read_operation()["mode"] == {"code": 99, "name": "?99", "label": "不明な値（99）"}


# ---------------------------------------------------------------------------
# 収集ツールの API → HttpCollector
# ---------------------------------------------------------------------------


def test_http_operation_and_positions(collector_service):
    url, fake_backend = collector_service
    collector = HttpCollector(url, timeout=5)
    op = collector.read_operation()
    assert op.run.name == "STRT"
    assert op.program_number == 1234
    assert op.spindle_loads[0].load == 35.0
    axes = collector.read_positions()
    assert [a.name for a in axes] == ["X", "Y", "Z"]
    assert collector.source == "fake"


def test_http_operation_backend_error(collector_service):
    url, fake_backend = collector_service

    def broken():
        raise BackendError("cnc_statinfo failed: EW_FUNC (1)", "EW_FUNC")

    fake_backend.read_operation = broken
    with pytest.raises(CncError, match="EW_FUNC"):
        HttpCollector(url, timeout=5).read_operation()


# ---------------------------------------------------------------------------
# MCP ツール
# ---------------------------------------------------------------------------


@pytest.fixture
def fake():
    collector = FakeCollector()
    cnc.set_collector(collector)
    yield collector
    cnc.set_collector(None)


async def call(name, args=None):
    result = await mcp.call_tool(name, args or {})
    assert not result.is_error, result.content[0].text
    return result.structured_content


async def test_read_operation_tool(fake):
    data = await call("cnc_read_operation")
    assert data["summary"] == "自動運転中（MEM）、O1234 を実行中、送り 1500 mm/min、主軸負荷 S1 35%、S2 0%。"
    assert data["operation"]["mode"]["name"] == "MEM"
    assert any("ダミーデータ" in n for n in data["notes"])


async def test_read_operation_tool_unavailable_items(fake):
    fake.operation.spindle_loads = None
    fake.operation.unavailable = ["spindle_loads"]
    fake.operation.run.name, fake.operation.run.label = "STOP", "停止"
    data = await call("cnc_read_operation")
    assert data["summary"] == "停止（MEM）、選択中のプログラム O1234。"  # 停止中は送りを出さない
    assert any("読めない項目があります（主軸負荷" in n for n in data["notes"])


async def test_emergency_stop_comes_first(fake):
    fake.operation.emergency.name = "EMG"
    data = await call("cnc_read_operation")
    assert data["summary"].startswith("非常停止中、")


async def test_read_positions_tool(fake):
    data = await call("cnc_read_positions")
    assert data["axes"][1] == {
        "name": "Y", "absolute": 45.25, "machine": -154.75, "relative": 45.25, "distance": 10.0, "unit": "mm"
    }


async def test_status_survives_operation_error(fake):
    def broken():
        raise CncError("NOT_FOUND: 不明なパスです: /operation。収集ツールの版が古い可能性があります。")

    fake.read_operation = broken
    data = await call("cnc_read_status")
    assert data["operation"] is None
    assert data["summary"].startswith("アラームが 2 件発生しています")
    assert any("運転状態（モード・プログラム番号・送り・主軸負荷）を読めませんでした" in n for n in data["notes"])


async def test_list_machines_shows_running(fake):
    stopped = FakeCollector("2号機")
    stopped.operation.run.name, stopped.operation.run.label = "STOP", "停止"
    cnc.set_collectors({"1号機": FakeCollector("1号機"), "2号機": stopped})
    data = await call("cnc_list_machines")
    assert "自動運転中は 1 台（1号機）" in data["summary"]
    assert {m["machine"]: m["run"]["name"] for m in data["machines"]} == {"1号機": "STRT", "2号機": "STOP"}
