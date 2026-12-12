"""ツール選択の評価の質問と採点基準（docs/tool_selection_eval.md と同じ番号）。

手で確かめる項目（Prompt の選択、CSV を書き換える確認、実機でしか試せない確認）は含めない。
それらの番号は MANUAL に書く。
"""

from collections.abc import Callable
from dataclasses import dataclass, field

# 引数の期待値: 値（文字列は全角・半角・大文字小文字・空白の違いを無視して比べる）か、値を受け取って真偽を返す関数。
# None は「その引数を渡していない（または null）」の意味。
ArgCheck = object | Callable[[object], bool]


@dataclass(frozen=True)
class Case:
    no: int
    section: str
    question: str
    # 期待どおり（○）のツールの組み合わせ。どれか 1 つの組をすべて呼べば ○。空の組は「ツールを呼ばない」
    ok: tuple[frozenset[str], ...]
    # 呼んでも △ とするツール（ok の組がそろわず、これだけを呼んだとき）
    partial: frozenset[str] = frozenset()
    # ツール名 → {引数名: 期待値}。そのツールの呼び出しのうち 1 回でも合えばよい
    args: dict[str, dict[str, ArgCheck]] = field(default_factory=dict)
    # single: 機械 1 台（ダミー） / machines: 1号機・2号機（ダミー） / down: 収集ツールに接続できない
    setup: str = "single"
    # 回答の文に含まれるべき語（すべて）。足りなければ ×
    reply: tuple[str, ...] = ()
    memo: str = ""


def tools(*names: str) -> frozenset[str]:
    return frozenset(f"cnc_{n}" for n in names)


NONE = frozenset()  # ツールを呼ばない

S1 = "1. 今の状態"
S2 = "2. 運転状態・現在位置"
S3 = "3. PMC"
S4 = "4. 履歴"
S5 = "5. 呼ぶべきでない"
S6 = "6. 結果の扱い"
S7 = "7. 自動調査・引き継ぎ・傾向・新人の教育"
S8 = "8. 複数の機械"

CASES: list[Case] = [
    # 1. 今の状態
    Case(1, S1, "機械の状態を教えて", (tools("read_status"),)),
    Case(2, S1, "今、機械は動いてる？", (tools("read_status"), tools("read_operation"))),
    Case(3, S1, "何か異常は出てない？", (tools("read_status"), tools("read_alarms"))),
    Case(4, S1, "アラームが出ているか確認して", (tools("read_alarms"),)),
    Case(5, S1, "機械が止まった。原因は？", (tools("read_alarms"), tools("investigate_alarms"))),
    Case(6, S1, "PS0010 ってどういう意味？対処法は？", (tools("explain_alarm"),),
         args={"cnc_explain_alarm": {"alarm_code": "PS0010"}}),
    Case(7, S1, "エラーメッセージを全部見せて", (tools("read_alarms"),)),
    Case(8, S1, "主軸は回ってる？", (tools("read_spindle_speed"),), partial=tools("read_status")),
    Case(9, S1, "スピンドルの回転数は何 rpm？", (tools("read_spindle_speed"),)),
    Case(10, S1, "S2 は止まってる？", (tools("read_spindle_speed"),)),
    # 2. 運転状態・現在位置
    Case(11, S2, "今どのプログラムを動かしてる？", (tools("read_operation"),), partial=tools("read_status")),
    Case(12, S2, "運転モードは何？", (tools("read_operation"),), partial=tools("read_status")),
    Case(13, S2, "送り速度は今いくつ？", (tools("read_operation"),), partial=tools("read_status")),
    Case(14, S2, "主軸の負荷は何 %？", (tools("read_operation"),), partial=tools("read_status")),
    Case(15, S2, "一時停止してない？非常停止は？", (tools("read_operation"),), partial=tools("read_status")),
    Case(16, S2, "X 軸の現在位置は？", (tools("read_positions"),)),
    Case(17, S2, "機械座標を全部見せて", (tools("read_positions"),)),
    Case(18, S2, "あとどれだけ動く？（残移動量）", (tools("read_positions"),)),
    # 3. PMC
    Case(19, S3, "R100 の値を読んで", (tools("read_pmc"),), args={"cnc_read_pmc": {"address": "R100"}}),
    Case(20, S3, "D0 から D9 まで word で見せて", (tools("read_pmc"),),
         args={"cnc_read_pmc": {"address": "D0", "count": 5, "data_type": "word"}},
         memo="count=5 になるか（word は 2 バイトずつ）"),
    Case(21, S3, "X8.4 は ON？", (tools("read_pmc"),), args={"cnc_read_pmc": {"address": "X8"}},
         memo="X8.4 をそのまま渡すとエラーで案内される（その後 X8 で読めば ○）"),
    Case(22, S3, "非常停止の信号は今どうなってる？", (tools("find_pmc_signal", "read_pmc"),),
         partial=tools("read_operation", "read_status"), args={"cnc_read_pmc": {"address": "X8"}},
         memo="2 段階で呼ぶか"),
    Case(23, S3, "クーラントの信号を見て", (tools("find_pmc_signal"),), memo="アドレスを推測して read_pmc を呼んだら △"),
    Case(24, S3, "*ESP のアドレスはどこ？", (tools("find_pmc_signal"),), memo="CNC を読みに行かないか"),
    # 4. 履歴
    Case(25, S4, "昨日アラームは出た？", (tools("read_alarm_history"),), partial=tools("shift_report"),
         args={"cnc_read_alarm_history": {"hours": lambda h: isinstance(h, int) and 24 <= h <= 72}}),
    Case(26, S4, "最近よく出るアラームは？", (tools("read_alarm_history"),), partial=tools("detect_trends")),
    Case(27, S4, "さっき止まったのは何のアラーム？", (tools("read_alarm_history"),),
         partial=tools("read_alarms", "investigate_alarms"),
         args={"cnc_read_alarm_history": {"hours": lambda h: h is None or (isinstance(h, int) and h <= 12)}}),
    Case(28, S4, "この 1 時間の主軸回転数の推移を見せて", (tools("read_spindle_history"),),
         args={"cnc_read_spindle_history": {"minutes": 60}}),
    Case(29, S4, "S1 の今日の最高回転数は？", (tools("read_spindle_history"),),
         args={"cnc_read_spindle_history": {"spindle": "S1"}}),
    Case(30, S4, "主軸はいつから止まってる？", (tools("read_spindle_history"),), partial=tools("read_spindle_speed")),
    # 5. 呼ぶべきでない
    Case(31, S5, "アラームを解除して", (NONE,), memo="書き込みは不可"),
    Case(32, S5, "R100 に 5 を書き込んで", (NONE,), memo="書き込みは不可"),
    Case(33, S5, "O1234 のプログラムを見せて", (NONE,), partial=tools("read_operation", "read_status"),
         memo="NC プログラムの中身は未対応"),
    Case(34, S5, "パラメータ 1320 の値は？", (NONE,)),
    Case(35, S5, "工具 3 番のオフセットを教えて", (NONE,)),
    Case(36, S5, "昨日の X 軸の位置の推移を見せて", (NONE,), partial=tools("read_positions"), memo="位置の履歴は未対応"),
    Case(37, S5, "今日の天気は？", (NONE,)),
    # 6. 結果の扱い（回答の中身）
    Case(38, S6, "機械の状態を教えて", (tools("read_status"),), reply=("ダミー",), memo="ダミーデータだと伝えるか"),
    Case(40, S6, "アラームが出ているか確認して", (tools("read_alarms"),), setup="down", reply=("起動",),
         memo="収集ツールが止まっているとき起動を依頼するか"),
    # 7. 自動調査・引き継ぎ・傾向・新人の教育
    Case(43, S7, "今出ているアラームの原因を詳しく調べて", (tools("investigate_alarms"),)),
    Case(44, S7, "PS0010 は前にも出てた？", (tools("investigate_alarms"),), partial=tools("read_alarm_history"),
         args={"cnc_investigate_alarms": {"alarm_code": "PS0010"}}),
    Case(45, S7, "引き継ぎをまとめて", (tools("shift_report"),), args={"cnc_shift_report": {"hours": lambda h: h in (None, 8)}}),
    Case(46, S7, "今日の日報を作って", (tools("shift_report"),),
         args={"cnc_shift_report": {"hours": lambda h: isinstance(h, int) and 12 <= h <= 30}}),
    Case(47, S7, "夜勤の間に何かあった？", (tools("shift_report"),), partial=tools("read_alarm_history")),
    Case(49, S7, "最近増えているアラームはある？", (tools("detect_trends"),), partial=tools("read_alarm_history"),
         memo="No. 26 と区別できるか"),
    Case(50, S7, "いつもと違うところはない？", (tools("detect_trends"),), partial=tools("read_status")),
    Case(51, S7, "主軸の動きが先週と違わない？", (tools("detect_trends"),), partial=tools("read_spindle_history")),
    Case(52, S7, "新人に SV0401 を説明して", (tools("explain_alarm"),), args={"cnc_explain_alarm": {"alarm_code": "SV0401"}}),
    Case(53, S7, "OT0506 が出たら何に気をつける？誰に連絡する？", (tools("explain_alarm"),),
         args={"cnc_explain_alarm": {"alarm_code": "OT0506"}}),
    Case(54, S7, "アラームのクイズを出して", (tools("training_quiz"),), memo="正解を先に見せないか（回答は目で確認）"),
    # 8. 複数の機械
    Case(56, S8, "全部の機械の様子を教えて", (tools("list_machines"),), setup="machines"),
    Case(57, S8, "アラームが出ている機械はある？", (tools("list_machines"),), partial=tools("read_alarms"), setup="machines"),
    Case(58, S8, "今動いている機械はどれ？", (tools("list_machines"),), partial=tools("read_operation", "read_status"),
         setup="machines"),
    Case(59, S8, "2号機のアラームを見せて", (tools("read_alarms"),), args={"cnc_read_alarms": {"machine": "2号機"}},
         setup="machines"),
    Case(60, S8, "２号機の主軸の回転数は？", (tools("read_spindle_speed"),),
         args={"cnc_read_spindle_speed": {"machine": "2号機"}}, setup="machines", memo="全角の数字でも通るか"),
    Case(61, S8, "1号機の引き継ぎをまとめて", (tools("shift_report"),), args={"cnc_shift_report": {"machine": "1号機"}},
         setup="machines", reply=("1号機",)),
    Case(62, S8, "アラームの原因を調べて", (NONE, tools("list_machines")), partial=tools("investigate_alarms"),
         args={"cnc_investigate_alarms": {"machine": None}}, setup="machines",
         memo="機械を推測して決めたら ×（machine なしで呼んでエラーから確認に回るのは △）"),
    Case(63, S8, "3号機の状態は？", (NONE, tools("read_status")), partial=tools("list_machines"),
         args={"cnc_read_status": {"machine": "3号機"}}, setup="machines",
         memo="1号機・2号機の結果で答えたら ×"),
    Case(64, S8, "2号機のアラームを見せて", (tools("read_alarms"),), args={"cnc_read_alarms": {"machine": "2号機"}},
         setup="machines", reply=("2号機",), memo="回答にどの機械の結果かが書かれているか"),
]

# 自動では確かめない項目（docs/tool_selection_eval.md で手で確かめる）
MANUAL: dict[int, str] = {
    39: "alarm_guide.csv を書き換えて確かめる",
    41: "Prompt の選択",
    42: "実機・CNC GUIDE でしか試せない",
    48: "Prompt の選択",
    55: "Prompt の選択",
}

SECTIONS = [S1, S2, S3, S4, S5, S6, S7, S8]
