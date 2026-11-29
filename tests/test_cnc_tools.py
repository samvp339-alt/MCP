import pytest
from mcp.server.mcpserver.exceptions import ToolError

from src.cnc.collector import CncError, FakeCollector
from src.cnc.models import Alarm, PmcAddress
from src.server import mcp
from src.tools import cnc


@pytest.fixture
def fake():
    collector = FakeCollector()
    cnc.set_collector(collector)
    yield collector
    cnc.set_collector(None)


class BrokenCollector(FakeCollector):
    def read_alarms(self):
        raise CncError("接続できません (EW_SOCKET)")


# ---------------------------------------------------------------------------
# 登録
# ---------------------------------------------------------------------------


async def test_cnc_tools_registered_read_only():
    tools = {t.name: t for t in await mcp.list_tools()}
    for name in ("cnc_read_alarms", "cnc_read_spindle_speed", "cnc_read_pmc"):
        assert name in tools
        assert tools[name].annotations.read_only_hint is True
        assert tools[name].output_schema is not None


# ---------------------------------------------------------------------------
# アラーム
# ---------------------------------------------------------------------------


async def test_read_alarms(fake):
    result = await mcp.call_tool("cnc_read_alarms", {})
    assert not result.is_error
    data = result.structured_content
    assert data["source"] == "fake"
    assert data["count"] == 2
    assert data["alarms"][0]["code"] == "PS0010"
    assert data["alarms"][1]["axis"] == "1"


async def test_read_alarms_none(fake):
    fake.alarms = []
    data = (await mcp.call_tool("cnc_read_alarms", {})).structured_content
    assert data["count"] == 0
    assert data["alarms"] == []


async def test_read_alarms_cnc_error():
    cnc.set_collector(BrokenCollector())
    try:
        with pytest.raises(ToolError, match="EW_SOCKET"):
            await mcp.call_tool("cnc_read_alarms", {})
    finally:
        cnc.set_collector(None)


# ---------------------------------------------------------------------------
# 主軸回転数
# ---------------------------------------------------------------------------


async def test_read_spindle_speed(fake):
    fake.spindles = [("S1", 3500)]
    data = (await mcp.call_tool("cnc_read_spindle_speed", {})).structured_content
    assert data["spindles"] == [{"number": 1, "name": "S1", "actual_rpm": 3500}]


# ---------------------------------------------------------------------------
# PMC
# ---------------------------------------------------------------------------


def test_pmc_address_parse():
    assert PmcAddress.parse("r100") == PmcAddress("R", 100)
    assert str(PmcAddress.parse(" X8 ")) == "X0008"
    for bad in ("100", "R", "Q100", "R100.4", "R123456"):
        with pytest.raises(ValueError):
            PmcAddress.parse(bad)


async def test_read_pmc_byte(fake):
    fake.pmc_memory = {"X": {8: 0b0001_0000}}
    data = (await mcp.call_tool("cnc_read_pmc", {"address": "X8"})).structured_content
    assert data["values"] == [{"address": "X0008", "value": 16, "bits": "00010000", "signals": []}]


async def test_read_pmc_word_steps_by_two(fake):
    fake.pmc_memory = {"D": {0: 0x34, 1: 0x12, 2: 0xFF, 3: 0x00}}
    data = (
        await mcp.call_tool("cnc_read_pmc", {"address": "D0", "count": 2, "data_type": "word"})
    ).structured_content
    assert [v["address"] for v in data["values"]] == ["D0000", "D0002"]
    assert [v["value"] for v in data["values"]] == [0x1234, 0x00FF]
    assert data["data_type"] == "word"


@pytest.mark.parametrize(
    "args",
    [
        {"address": "Q1"},  # 未対応種別
        {"address": "R100", "count": 0},  # 個数が範囲外
        {"address": "R100", "count": 101},
        {"address": "R100", "data_type": "bit"},  # 未対応単位
        {"address": "R99999", "count": 1, "data_type": "word"},  # 上限超え
    ],
)
async def test_read_pmc_invalid(fake, args):
    with pytest.raises(ToolError):
        await mcp.call_tool("cnc_read_pmc", args)


def test_fake_collector_alarm_model():
    assert all(isinstance(a, Alarm) for a in FakeCollector().read_alarms())
