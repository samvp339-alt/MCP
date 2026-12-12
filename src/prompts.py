"""調査手順の Prompt。

どのツールをどの順番で呼ぶかを決めておき、Copilot などのクライアントから選んで使えるようにする。
（VS Code の Copilot Chat では「/」から選べる）
"""

from typing import Annotated

from mcp.server.mcpserver import MCPServer
from pydantic import Field

ANSWER_RULES = """\
回答のルール:
- 結果の notes に書かれた補足は必ずユーザーに伝える（特に source=fake のダミーデータ）。
- アラームの原因は guide（解説）に書かれた範囲で説明し、guide がないものは推測で断定しない。
- CNC への書き込みや操作はできないので、対処はユーザーに依頼する形で書く。
"""


def check_machine_status() -> str:
    """CNC の今の状態（アラームと主軸）を確認し、短くまとめる。"""
    return f"""\
CNC の今の状態を確認してください。

手順:
1. cnc_read_status を呼ぶ。
2. summary をもとに、アラームの有無と主軸の回転状態を 2〜3 行でまとめる。
3. アラームがあれば、各アラームの guide（内容・原因・対処）を箇条書きで添える。

{ANSWER_RULES}"""


def investigate_alarms(
    alarm_code: Annotated[
        str, Field(description="調べたいアラームコード（例: PS0010）。空なら発生中のアラームすべて")
    ] = "",
) -> str:
    """発生中のアラームの原因と対処を調べる。過去の発生状況も確認する。"""
    target = f"アラーム {alarm_code}" if alarm_code else "発生中のアラーム"
    return f"""\
{target}の原因と対処を調べてください。

手順:
1. cnc_investigate_alarms（alarm_code="{alarm_code}"）を呼ぶ。
   count=0 なら notes の内容を伝えて終了する。
2. アラームごとに次の形でまとめる:
   - コードとメッセージ、今も発生中か
   - 内容・原因・対処（guide がなければ「解説未登録」と書く）
   - findings（発生回数・前回の発生・関連信号の状態）
3. 最後に spindle_summary で主軸の様子を 1 行添える。
   繰り返し発生しているアラームは、その旨を目立つように書く。

{ANSWER_RULES}"""


def make_shift_report(
    hours: Annotated[str, Field(description="直近何時間をまとめるか（例: 8、日報なら 24）")] = "8",
) -> str:
    """シフトの引き継ぎ・日報をまとめる。"""
    return f"""\
直近 {hours} 時間の引き継ぎ・日報をまとめてください。

手順:
1. cnc_shift_report（hours={hours}）を呼ぶ。
2. highlights を引き継ぎ事項として箇条書きで伝える。発生中のアラームがあれば最初に書く。
3. ユーザーが求めたら report（Markdown の本文）をそのまま渡す。

{ANSWER_RULES}"""


def check_pmc_signal(
    signal: Annotated[str, Field(description="信号名・機能名・アドレス（例: 非常停止、*ESP、X8.4）")],
) -> str:
    """PMC 信号の今の状態（ON / OFF）を、信号名から調べる。"""
    return f"""\
PMC 信号「{signal}」の今の状態を調べてください。

手順:
1. 「{signal}」がアドレス（例: X8.4、R100）なら手順 2 に進む。
   信号名や機能名なら cnc_find_pmc_signal で検索してアドレスとビットを調べる。
   見つからなければアドレスを推測せず、ユーザーにアドレスを確認して終了する。
2. cnc_read_pmc をそのバイトアドレス（例: X8.4 なら address=X8、data_type=byte）で呼ぶ。
3. signals の state（なければ bits の該当ビット）から ON / OFF を答え、信号名と説明を添える。

{ANSWER_RULES}"""


PROMPTS = [
    (check_machine_status, "機械の状態確認"),
    (investigate_alarms, "アラームの原因調査"),
    (check_pmc_signal, "PMC 信号の状態確認"),
    (make_shift_report, "引き継ぎ・日報の作成"),
]


def register_prompts(mcp: MCPServer) -> None:
    for fn, title in PROMPTS:
        mcp.prompt(title=title)(fn)
