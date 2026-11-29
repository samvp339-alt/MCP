"""MCP サーバのメインファイル。

ツールは src/tools/ に実装し、ここで登録する。
Resource と Prompt のサンプルもここに置いている。
"""

from mcp.server.mcpserver import MCPServer

from config.settings import settings
from src.tools import register_tools
from src.utils.logger import get_logger

logger = get_logger(__name__)

mcp = MCPServer(
    settings.server_name,
    version=settings.version,
    instructions=(
        "CNC（FANUC CNC GUIDE / 実機）からデータを読み取る MCP サーバです。"
        "read_alarms で現在のアラーム、read_spindle_speed で主軸の実回転数、"
        "read_pmc で PMC アドレス（例: R100, X8）の値を読み取れます。"
        "すべて読み取り専用で、CNC への書き込みはできません。"
        "結果の source が fake の場合はダミーデータです。"
    ),
)

register_tools(mcp)


# ---------------------------------------------------------------------------
# Resources: クライアントが読み取れるデータ。URI でアクセスする
# ---------------------------------------------------------------------------
@mcp.resource("info://server")
def server_info() -> str:
    """サーバの情報を返す。"""
    return f"{settings.server_name} v{settings.version}"


@mcp.resource("greeting://{name}")
def greeting(name: str) -> str:
    """名前を受け取って挨拶文を返す（テンプレートリソースの例）。"""
    return f"こんにちは、{name}さん！"


# ---------------------------------------------------------------------------
# Prompts: 再利用可能なプロンプトテンプレート
# ---------------------------------------------------------------------------
@mcp.prompt()
def review_code(code: str) -> str:
    """コードレビューを依頼するプロンプト。"""
    return f"以下のコードをレビューして、問題点と改善案を挙げてください。\n\n```\n{code}\n```"


def main() -> None:
    logger.info("Starting %s (%s)", settings.server_name, settings.transport)
    mcp.run(transport=settings.transport)


if __name__ == "__main__":
    main()
