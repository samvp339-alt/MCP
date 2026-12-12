"""MCP ツールの登録。

ツールは用途ごとのモジュールに書き、各モジュールの *_TOOLS（ToolSpec: 関数と表示名）を
ALL_TOOLS に並べて register_tools() で登録する。

- cnc.py       : 現在の値・履歴・PMC 信号名の参照
- summary.py   : アラームの自動調査・引き継ぎ/日報・繰り返しと傾向
- education.py : 新人向けのアラーム説明・クイズ
- runtime.py   : 収集処理の呼び出し・エラー変換（ツールではない）

ツール名は関数名になる。クライアントがほかのサーバのツールと区別できるよう、
CNC 関連のツールは cnc_ で始める。
説明文（docstring）と引数の description は、LLM がツールを選ぶ唯一の手がかりなので、
「使う場面」「返す内容」「使わない場面」を書く。
"""

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from src.tools.cnc import CNC_TOOLS
from src.tools.education import EDUCATION_TOOLS
from src.tools.summary import SUMMARY_TOOLS

ALL_TOOLS = [*CNC_TOOLS, *SUMMARY_TOOLS, *EDUCATION_TOOLS]


def register_tools(mcp: MCPServer) -> None:
    """ALL_TOOLS に並べたツールをすべてサーバに登録する（すべて読み取り専用）。"""
    for spec in ALL_TOOLS:
        annotations = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=spec.open_world)
        mcp.add_tool(spec.fn, title=spec.title, annotations=annotations)
