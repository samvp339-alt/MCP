"""MCP ツール → HttpCollector → CNC データ収集ツール（fake）の通しのテスト。"""

import socket

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from src.cnc.collector import HttpCollector
from src.server import mcp
from src.tools import cnc


@pytest.fixture
def via_http(collector_service):
    url, backend = collector_service
    cnc.set_collector(HttpCollector(url, timeout=5))
    yield backend
    cnc.set_collector(None)


async def test_read_alarms_via_http(via_http):
    data = (await mcp.call_tool("cnc_read_alarms", {})).structured_content
    assert data["source"] == "fake"  # 収集ツール側の source が伝わる
    assert data["count"] == 2
    assert data["alarms"][0]["code"] == "PS0010"


async def test_read_spindle_speed_via_http(via_http):
    via_http.spindles = [{"name": "S1", "actual_rpm": 4500}]
    data = (await mcp.call_tool("cnc_read_spindle_speed", {})).structured_content
    assert data["spindles"] == [{"number": 1, "name": "S1", "actual_rpm": 4500}]


async def test_read_pmc_via_http(via_http):
    via_http.pmc_memory = {"X": {8: 0b0001_0000}}
    data = (await mcp.call_tool("cnc_read_pmc", {"address": "X8"})).structured_content
    assert data["values"] == [{"address": "X0008", "value": 16, "bits": "00010000", "signals": []}]


async def test_backend_error_becomes_tool_error(via_http):
    from cnc_collector.backends import BackendError

    def broken():
        raise BackendError("cnc_allclibhndl3 failed: EW_SOCKET (-16)", "EW_SOCKET")

    via_http.read_alarms = broken
    with pytest.raises(ToolError, match="EW_SOCKET"):
        await mcp.call_tool("cnc_read_alarms", {})


def _unused_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def test_collector_not_running():
    # Windows は閉じたポートへの接続拒否に約 2 秒かかるため、タイムアウトはそれより長くする
    cnc.set_collector(HttpCollector(f"http://127.0.0.1:{_unused_port()}", timeout=10))
    try:
        with pytest.raises(ToolError, match="接続できません"):
            await mcp.call_tool("cnc_read_alarms", {})
    finally:
        cnc.set_collector(None)


# ---------------------------------------------------------------------------
# 応答の形式の違い・並行の呼び出し
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("body", [{"source": "focas"}, {"source": "focas", "alarms": [{"code": "PS0010"}]}, []])
def test_unexpected_response_becomes_cnc_error(monkeypatch, body):
    """収集ツールの版が違って応答の形が違っても、KeyError などではなく CncError（案内付き）にする。"""
    from src.cnc.collector import CncError

    collector = HttpCollector("http://127.0.0.1:1", timeout=1)
    if isinstance(body, dict):
        monkeypatch.setattr(collector, "_get", lambda path, params=None: body)
    else:
        import io
        import json

        monkeypatch.setattr(
            "src.cnc.collector.urlopen", lambda *a, **k: io.BytesIO(json.dumps(body).encode())
        )
    with pytest.raises(CncError, match="形式が想定と違います"):
        collector.read_alarms()


def test_source_is_per_thread():
    """ほかのスレッドの応答で、自分のスレッドの source が書き換わらない。"""
    import threading

    collector = HttpCollector("http://127.0.0.1:1", timeout=1)
    collector._local.source = "focas"
    seen = []
    t = threading.Thread(target=lambda: seen.append(collector.source))
    t.start()
    t.join()
    assert seen == ["http"]  # 別のスレッドではまだ何も受け取っていない
    assert collector.source == "focas"


async def test_tools_run_concurrently():
    """1 つのツールが収集処理の応答を待っている間も、ほかのツールの呼び出しは待たされない（run_cnc で直列化しない）。"""
    import asyncio
    import threading
    import time

    from src.cnc.collector import FakeCollector

    release = threading.Event()

    class Slow(FakeCollector):
        def read_spindle_speeds(self):
            release.wait(5)
            return super().read_spindle_speeds()

    cnc.set_collector(Slow())
    try:
        slow = asyncio.create_task(mcp.call_tool("cnc_read_spindle_speed", {}))
        await asyncio.sleep(0.2)  # 遅いほうが収集処理を呼び出し中になるまで待つ
        started = time.monotonic()
        result = await mcp.call_tool("cnc_read_alarms", {})
        elapsed = time.monotonic() - started
        release.set()
        assert not result.is_error
        assert elapsed < 1, f"ほかのツールの完了を待たされました（{elapsed:.1f} 秒）"
        assert not (await slow).is_error
    finally:
        release.set()
        cnc.set_collector(None)
