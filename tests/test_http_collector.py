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
