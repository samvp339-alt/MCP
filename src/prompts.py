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
- 機械が複数登録されているときは、どの機械の結果か（machine）を書く。どの機械か分からなければ推測せず確認する。
"""


def check_machine_status() -> str:
    """CNC の今の状態（運転状態・アラーム・主軸）を確認し、短くまとめる。"""
    return f"""\
CNC の今の状態を確認してください。

手順:
1. cnc_read_status を呼ぶ（機械が複数あり、どの機械か決まっていなければ cnc_list_machines）。
2. summary をもとに、運転状態（自動運転中か・プログラム番号）、アラームの有無、主軸の回転状態を 2〜3 行でまとめる。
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


def check_trends(
    hours: Annotated[str, Field(description="直近何時間を見るか（例: 24）")] = "24",
) -> str:
    """アラームの繰り返し・増加と、主軸のいつもと違う様子を確認する。"""
    return f"""直近 {hours} 時間に、いつもと違う傾向がないか確認してください。

手順:
1. cnc_detect_trends（hours={hours}）を呼ぶ。
2. findings を、増えているアラーム → 新しく出始めたアラーム → 繰り返しているアラーム → 主軸の変化 の順に伝える。
3. 増えている・新しく出始めたアラームがあれば、cnc_explain_alarm でそのアラームの確認手順と注意を添える。
4. 傾向は気づくきっかけであり、故障の予兆と断定しない。

{ANSWER_RULES}"""


def training_quiz(
    count: Annotated[str, Field(description="問題数（例: 5）")] = "5",
) -> str:
    """新人向けに、アラームのクイズを 1 問ずつ出す。"""
    return f"""新人の学習用に、アラームのクイズを {count} 問出してください。

手順:
1. cnc_training_quiz（count={count}）を呼ぶ。
2. 1 問ずつ、問題文と番号付きの選択肢だけを見せて回答を待つ。answer（正解）は先に見せない。
3. 回答を聞いたら正誤を伝え、explanation で解説する。安全上の注意があるアラームは cnc_explain_alarm で補足する。
4. 全問終わったら正解数と、間違えたアラームの復習ポイントをまとめる。

回答のルール:
- 問題と解説は結果に書かれた内容だけを使い、書かれていないことを足さない。
- notes に【記入例】の注意があれば、最初に伝える。
"""


PROMPTS = [
    (check_machine_status, "機械の状態確認"),
    (investigate_alarms, "アラームの原因調査"),
    (check_pmc_signal, "PMC 信号の状態確認"),
    (make_shift_report, "引き継ぎ・日報の作成"),
    (check_trends, "傾向の確認"),
    (training_quiz, "新人向けアラームクイズ"),
]


def register_prompts(mcp: MCPServer) -> None:
    for fn, title in PROMPTS:
        mcp.prompt(title=title)(fn)
