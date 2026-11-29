"""MCP ツールの登録。

ツールを追加するときは、モジュール（例: cnc.py）に関数を書き、
ToolSpec（関数と表示名）をリストに加えて register_tools() で登録する。

ツール名は関数名になる。クライアントがほかのサーバのツールと区別できるよう、
CNC 関連のツールは cnc_ で始める。
説明文（docstring）と引数の description は、LLM がツールを選ぶ唯一の手がかりなので、
「使う場面」「返す内容」「使わない場面」を書く。
"""

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from src.tools.cnc import CNC_TOOLS, ToolSpec

# CNC ツールはすべて読み取り専用。外部機器（CNC）にアクセスする
CNC_ANNOTATIONS = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True)


def register_tools(mcp: MCPServer) -> None:
    """CNC_TOOLS に並べたツールをすべてサーバに登録する。"""
    spec: ToolSpec
    for spec in CNC_TOOLS:
        mcp.add_tool(spec.fn, title=spec.title, annotations=CNC_ANNOTATIONS)
