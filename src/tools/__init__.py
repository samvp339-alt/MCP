"""ツール（LLM が呼び出す関数）の実装。

ツールを追加するときは、関数を定義して TOOLS に加える。
ツールが増えてきたら、このディレクトリにモジュール（例: weather.py）を分けて
ここで import して TOOLS に並べる。

型ヒントと docstring から入力スキーマが自動生成される。
"""

from collections.abc import Callable
from datetime import datetime
from typing import Any

from mcp.server.mcpserver import MCPServer


def add(a: int, b: int) -> int:
    """2つの整数を足し算する。

    Args:
        a: 1つ目の数
        b: 2つ目の数
    """
    return a + b


def now() -> str:
    """現在のローカル日時を ISO 8601 形式で返す。"""
    return datetime.now().isoformat(timespec="seconds")


TOOLS: list[Callable[..., Any]] = [
    add,
    now,
]


def register_tools(mcp: MCPServer) -> None:
    """TOOLS に並べた関数をすべてサーバに登録する。"""
    for fn in TOOLS:
        mcp.add_tool(fn)
