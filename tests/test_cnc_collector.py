"""CNC データ収集ツール（cnc_collector）単体のテスト。"""

import ctypes
import json
import sys
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest

from cnc_collector import focas
from cnc_collector.backends import BackendError, FakeBackend


def get(url: str) -> tuple[int, dict]:
    try:
        with urlopen(url, timeout=5) as res:
            return res.status, json.load(res)
    except HTTPError as e:
        return e.code, json.load(e)


def test_health(collector_service):
    url, _ = collector_service
    status, body = get(f"{url}/health")
    assert status == 200
    assert body["status"] == "ok"
    assert body["source"] == "fake"


def test_alarms(collector_service):
    url, _ = collector_service
    status, body = get(f"{url}/alarms")
    assert status == 200
    assert body["alarms"][0] == {
        "type": "PS",
        "number": 10,
        "code": "PS0010",
        "message": "IMPROPER G-CODE",
        "axis": None,
    }


def test_spindles(collector_service):
    url, _ = collector_service
    _, body = get(f"{url}/spindles")
    assert body["spindles"][0] == {"name": "S1", "actual_rpm": 1200}


def test_pmc(collector_service):
    url, backend = collector_service
    backend.pmc_memory = {"D": {0: 0x34, 1: 0x12}}
    status, body = get(f"{url}/pmc?type=d&start=0&data_type=word&count=1")
    assert status == 200
    assert body["type"] == "D"
    assert body["values"] == [0x1234]


@pytest.mark.parametrize(
    "query",
    [
        "type=Q&start=0",  # 未対応種別
        "type=R",  # start なし
        "type=R&start=abc",  # 整数でない
        "type=R&start=0&count=0",  # 個数が範囲外
        "type=R&start=0&data_type=bit",  # 未対応単位
        "type=R&start=65535&data_type=word",  # 上限超え
    ],
)
def test_pmc_bad_request(collector_service, query):
    url, _ = collector_service
    status, body = get(f"{url}/pmc?{query}")
    assert status == 400
    assert body["error"]["code"] == "BAD_REQUEST"


def test_not_found(collector_service):
    url, _ = collector_service
    status, body = get(f"{url}/unknown")
    assert status == 404


def test_backend_error_returns_502(collector_service):
    url, backend = collector_service

    def broken():
        raise BackendError("cnc_rdalmmsg2 failed: EW_SOCKET (-16)", "EW_SOCKET")

    backend.read_alarms = broken
    status, body = get(f"{url}/alarms")
    assert status == 502
    assert body["error"]["code"] == "EW_SOCKET"


def test_unexpected_error_returns_500(collector_service):
    url, backend = collector_service
    backend.read_spindles = lambda: 1 / 0
    status, body = get(f"{url}/spindles")
    assert status == 500
    # サーバは落ちずに次の要求を処理できる
    assert get(f"{url}/health")[0] == 200


def test_fake_backend_pmc_long():
    backend = FakeBackend()
    backend.pmc_memory = {"R": {100: 1, 101: 0, 102: 0, 103: 0x80}}
    assert backend.read_pmc("R", 100, "long", 1) == [0x80000001]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows の c_long（4 バイト）前提")
def test_focas_struct_sizes():
    # fwlib32.h の構造体サイズと一致すること
    assert ctypes.sizeof(focas.ODBALMMSG2) == 76
    assert ctypes.sizeof(focas.ODBSPDLNAME) == 4


def test_focas_dll_not_found(tmp_path):
    if sys.platform != "win32":
        pytest.skip("Windows のみ")
    with pytest.raises(OSError, match="見つかりません"):
        focas.Fwlib(str(tmp_path / "Fwlib32.dll"))


def test_focas_error_name():
    e = focas.FocasError("cnc_allclibhndl3", -16)
    assert e.name == "EW_SOCKET"
    assert "EW_SOCKET" in str(e)
