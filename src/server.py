"""MCP サーバのメインファイル。

ツールは src/tools/ に実装し register_tools() で、調査手順の Prompt は src/prompts.py に
実装し register_prompts() で登録する。
"""

from mcp.server.mcpserver import MCPServer

from config.settings import settings
from src.prompts import register_prompts
from src.tools import register_tools
from src.utils.logger import get_logger

logger = get_logger(__name__)

# クライアント（Copilot など）に渡すサーバ全体の案内。
# どの質問でどのツールを使うか、結果をどう扱うか、何ができないかを書く。
INSTRUCTIONS = """\
このサーバは FANUC CNC（CNC GUIDE / 実機）の状態を読み取ります。読み取り専用です。

## ツールの使い分け
- 「機械の状態は？」「動いている？」のような漠然とした質問 → cnc_read_status
- 今のアラーム・エラー・異常・停止の理由 → cnc_read_alarms
- 今の主軸（スピンドル）の回転・回転数 → cnc_read_spindle_speed
- 過去のアラーム（昨日・さっき・繰り返し） → cnc_read_alarm_history
- 過去の主軸回転数・推移・最大や平均 → cnc_read_spindle_history
- PMC 信号・ラダー・R / D / X / Y などのアドレスの値 → cnc_read_pmc
- 信号名しかわからない PMC 信号（例: 非常停止） → cnc_find_pmc_signal でアドレスを調べてから cnc_read_pmc

## 結果の扱い
- 結果の notes に書かれた補足は必ずユーザーに伝えてください。
- source が "fake" の結果はダミーデータです。実機の値として答えず、ダミーであることを必ず伝えてください。
- アラームの原因と対処は guide に書かれた範囲で説明し、guide が null のものは推測で断定しないでください。
- ツールがエラーを返したら、メッセージの内容と、そこに書かれた「次にすること」をユーザーに伝えてください。

## できないこと（ツールを呼ばずに、未対応であると答える）
- CNC への書き込み（プログラム転送、パラメータ・PMC・マクロ変数の変更、運転操作、アラーム解除）
- NC プログラム、パラメータ、工具オフセット、送り速度、主軸負荷、現在位置の読み取り
- 信号名表に登録されていない信号のアドレス（推測せず、ユーザーに確認する）
"""

mcp = MCPServer(
    settings.server_name,
    version=settings.version,
    instructions=INSTRUCTIONS,
)

register_tools(mcp)
register_prompts(mcp)


def main() -> None:
    logger.info("Starting %s (%s)", settings.server_name, settings.transport)
    mcp.run(transport=settings.transport)


if __name__ == "__main__":
    main()
