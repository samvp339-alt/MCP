"""MCP サーバのメインファイル。

ツールは src/tools/ に実装し、register_tools() で登録する。
"""

from mcp.server.mcpserver import MCPServer

from config.settings import settings
from src.tools import register_tools
from src.utils.logger import get_logger

logger = get_logger(__name__)

# クライアント（Copilot など）に渡すサーバ全体の案内。
# どの質問でどのツールを使うか、結果をどう扱うか、何ができないかを書く。
INSTRUCTIONS = """\
このサーバは FANUC CNC（CNC GUIDE / 実機）の現在の状態を読み取ります。読み取り専用です。

## ツールの使い分け
- アラーム・エラー・異常・停止の理由 → cnc_read_alarms
- 主軸（スピンドル）が回っているか・回転数 → cnc_read_spindle_speed
- PMC 信号・ラダー・R / D / X / Y などのアドレスの値 → cnc_read_pmc（アドレスが分かっている場合のみ）
- 「機械の状態は？」のような漠然とした質問 → cnc_read_alarms と cnc_read_spindle_speed の両方を呼んで答える

## 結果の扱い
- source が "fake" の結果はダミーデータです。実機の値として答えず、ダミーであることを必ず伝えてください。
- アラームが 0 件なら「現在アラームは発生していません」と答えてください。
- ツールがエラーを返したら、メッセージの内容をユーザーに伝えてください。
  「CNC データ収集ツールに接続できません」の場合は、収集ツールの起動をユーザーに依頼してください。

## できないこと（ツールを呼ばずに、未対応であると答える）
- CNC への書き込み（プログラム転送、パラメータ・PMC・マクロ変数の変更、運転操作）
- アラーム履歴、NC プログラム、パラメータ、工具オフセット、送り速度、主軸負荷、現在位置の読み取り
- 信号名から PMC アドレスへの変換（アドレスが分からないときは推測せず、ユーザーに確認する）
"""

mcp = MCPServer(
    settings.server_name,
    version=settings.version,
    instructions=INSTRUCTIONS,
)

register_tools(mcp)


def main() -> None:
    logger.info("Starting %s (%s)", settings.server_name, settings.transport)
    mcp.run(transport=settings.transport)


if __name__ == "__main__":
    main()
