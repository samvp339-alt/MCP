"""ツールの登録内容と、LLM がツールを選ぶための説明のテスト。"""

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from src.server import INSTRUCTIONS, mcp
from src.tools.cnc import CNC_TOOLS

EXPECTED = {
    "cnc_read_alarms": "CNC アラーム読み取り",
    "cnc_read_spindle_speed": "CNC 主軸回転数読み取り",
    "cnc_read_pmc": "CNC PMC 読み取り",
}


async def test_only_cnc_tools_registered():
    tools = {t.name: t for t in await mcp.list_tools()}
    assert set(tools) == set(EXPECTED)  # サンプル（add / now）は残っていない
    for name, title in EXPECTED.items():
        assert tools[name].title == title


async def test_no_sample_resources_or_prompts():
    assert await mcp.list_resources() == []
    assert await mcp.list_resource_templates() == []
    assert await mcp.list_prompts() == []


async def test_descriptions_explain_when_to_use():
    tools = {t.name: t for t in await mcp.list_tools()}
    for name, tool in tools.items():
        assert "使う場面" in tool.description, name
    # 引数にはすべて説明がある
    for prop in tools["cnc_read_pmc"].input_schema["properties"].values():
        assert prop.get("description"), prop


def test_instructions_mention_every_tool():
    for spec in CNC_TOOLS:
        assert spec.fn.__name__ in INSTRUCTIONS
    assert "fake" in INSTRUCTIONS  # ダミーデータの扱い
    assert "できないこと" in INSTRUCTIONS


async def test_bit_address_error_explains_how_to_read_bit():
    # 入力チェックで止まるので収集処理は呼ばれない
    with pytest.raises(ToolError, match=r"address=X8 を byte で読み.*右から 5 桁目"):
        await mcp.call_tool("cnc_read_pmc", {"address": "X8.4"})
