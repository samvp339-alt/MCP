from src.server import mcp
from src.tools import add


def test_add_function():
    assert add(2, 3) == 5


async def test_tools_registered():
    tools = await mcp.list_tools()
    names = {t.name for t in tools}
    assert {"add", "now"} <= names


async def test_add_tool_via_server():
    result = await mcp.call_tool("add", {"a": 2, "b": 3})
    assert not result.is_error
    assert result.content[0].text == "5"


async def test_greeting_resource():
    contents = list(await mcp.read_resource("greeting://太郎"))
    assert "太郎" in contents[0].content
