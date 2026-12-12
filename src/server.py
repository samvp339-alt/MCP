"""MCP サーバのメインファイル。

ツールは src/tools/ に実装し register_tools() で、調査手順の Prompt は src/prompts.py に
実装し register_prompts() で登録する。
"""

from mcp.server.mcpserver import MCPServer

from config.settings import settings
from src.cnc.collector import CncError, parse_machines
from src.http_auth import check_http_settings, protect
from src.prompts import register_prompts
from src.tools import register_tools
from src.utils.logger import get_logger

logger = get_logger(__name__)

# クライアント（Copilot など）に渡すサーバ全体の案内。
# どの質問でどのツールを使うか、結果をどう扱うか、何ができないかを書く。
INSTRUCTIONS = """\
このサーバは FANUC CNC（CNC GUIDE / 実機）の状態を読み取ります。読み取り専用です。

## ツールの使い分け
- 機械が複数あるときの全体の様子・どの機械でアラームが出ているか・機械の一覧 → cnc_list_machines
- 「機械の状態は？」「動いている？」のような漠然とした質問 → cnc_read_status
- 今のアラーム・エラー・異常の一覧と解説 → cnc_read_alarms
- アラームの原因を調べてほしい・前にも出たか・関連信号も見てほしい → cnc_investigate_alarms
- 引き継ぎ・日報・シフト中の振り返り → cnc_shift_report（日報なら hours=24）
- 増えているアラーム・いつもと違う様子・繰り返し・予兆 → cnc_detect_trends
- アラームの意味・確認手順・注意・連絡先（新人向けの説明。今出ていなくてよい） → cnc_explain_alarm
- 新人の学習用のアラームのクイズ → cnc_training_quiz（1 問ずつ出し、answer は回答を聞いてから伝える）
- 自動運転中か・運転モード・実行中のプログラム番号・送り速度・主軸負荷・一時停止や非常停止か → cnc_read_operation
- 軸の現在位置（絶対・機械・相対座標、残移動量） → cnc_read_positions
- 今の主軸（スピンドル）の回転・回転数 → cnc_read_spindle_speed
- 過去のアラーム（昨日・さっき・繰り返し） → cnc_read_alarm_history
- 過去の主軸回転数・推移・最大や平均 → cnc_read_spindle_history
- PMC 信号・ラダー・R / D / X / Y などのアドレスの値 → cnc_read_pmc
- 信号名しかわからない PMC 信号（例: 非常停止） → cnc_find_pmc_signal でアドレスを調べてから cnc_read_pmc

## 結果の扱い
- 結果の notes に書かれた補足は必ずユーザーに伝えてください。
- source が "fake" の結果はダミーデータです。実機の値として答えず、ダミーであることを必ず伝えてください。
- アラームの原因と対処は guide に書かれた範囲で説明し、guide が null のものは推測で断定しないでください。
- cnc_investigate_alarms / cnc_shift_report / cnc_detect_trends の findings・highlights はデータから分かった事実です。
  原因を断定する材料として扱わず、report はユーザーが求めたらそのまま渡してください。
- ツールがエラーを返したら、メッセージの内容と、そこに書かれた「次にすること」をユーザーに伝えてください。

## できないこと（ツールを呼ばずに、未対応であると答える）
- CNC への書き込み（プログラム転送、パラメータ・PMC・マクロ変数の変更、運転操作、アラーム解除）
- NC プログラムの中身、パラメータ、工具オフセット、マクロ変数、オーバライド、送り・回転の指令値（F / S コード）の読み取り
- 運転状態・位置の過去の推移（履歴は アラームと主軸回転数 だけ）
- operation の null の項目（その CNC では読めない。推測で答えない）
- 信号名表に登録されていない信号のアドレス（推測せず、ユーザーに確認する）
"""


def machines_section(names: list[str]) -> str:
    """登録されている機械の案内（機械名がなければ空）。CNC_MACHINES から作る。"""
    if not names:
        return ""
    return f"""
## 機械
登録されている機械: {"、".join(names)}
- CNC を読むツールは machine 引数で機械を指定する（ユーザーの言い方が「1号機」「１号機」のように違ってもよい）。
- どの機械のことか分からない質問では、機械を推測しない。全体の様子なら cnc_list_machines を使い、
  1 台の詳しい内容ならユーザーにどの機械か確認する。
- 回答では、どの機械の結果かを必ず書く（結果の machine）。
"""


def _machine_names() -> list[str]:
    try:
        return [name for name, _ in parse_machines(settings.cnc_machines)]
    except CncError as e:  # 設定の誤りはツールを呼んだときにエラーとして伝える
        logger.error("%s", e)
        return []


mcp = MCPServer(
    settings.server_name,
    version=settings.version,
    instructions=INSTRUCTIONS + machines_section(_machine_names()),
)

register_tools(mcp)
register_prompts(mcp)


def create_http_app():
    """streamable-http 用の ASGI アプリ（MCP_AUTH_TOKEN があればトークン認証付き）。"""
    check_http_settings(settings.mcp_http_host, settings.mcp_auth_token)
    app = mcp.streamable_http_app(host=settings.mcp_http_host)
    return protect(app, settings.mcp_auth_token)


def main() -> None:
    logger.info("Starting %s (%s)", settings.server_name, settings.transport)
    if settings.transport == "streamable-http":
        import uvicorn

        try:
            app = create_http_app()
        except ValueError as e:
            logger.error("%s", e)
            raise SystemExit(2) from e
        auth = "トークン認証あり" if settings.mcp_auth_token else "認証なし（ローカルのみ）"
        logger.info("listening on http://%s:%d/mcp（%s）", settings.mcp_http_host, settings.mcp_http_port, auth)
        uvicorn.run(app, host=settings.mcp_http_host, port=settings.mcp_http_port, log_level=settings.log_level.lower())
        return
    mcp.run(transport=settings.transport)


if __name__ == "__main__":
    main()
