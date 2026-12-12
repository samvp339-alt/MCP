"""CNC から読み取るデータのモデル。

MCP ツールの戻り値（structuredContent）にもそのまま使う。
各結果の notes には、LLM が回答するときに伝えるべき補足（ダミーデータである、
アラームがない、履歴がない など）を入れる。
"""

import re
from dataclasses import dataclass
from enum import Enum

from pydantic import BaseModel, Field

SOURCE_DESC = "データの取得元（focas = CNC から取得 / fake = ダミーデータ）"
NOTES_DESC = "回答するときにユーザーへ伝えるべき補足"
MACHINE_DESC = "対象の機械名（CNC_MACHINES で登録した名前。機械が 1 台で名前がなければ空）"

# notes に入れる共通の補足
NOTE_FAKE = "これはダミーデータです（source=fake）。実機の値として扱わず、ダミーであることをユーザーに伝えてください。"
NOTE_NO_ALARM = "現在アラームは発生していません。"
NOTE_NO_GUIDE = (
    "guide が null のアラームは解説が未登録です（data/alarm_guide.csv に追記できます）。"
    "メッセージ以上の原因を推測で断定しないでください。"
)

# ---------------------------------------------------------------------------
# アラーム
# ---------------------------------------------------------------------------


class AlarmGuide(BaseModel):
    """アラームの解説（data/alarm_guide.csv から読み込む）。"""

    title: str = Field(description="アラームの内容（短い説明）")
    cause: str = Field(description="主な原因")
    action: str = Field(description="対処方法")
    signals: list[str] = Field(
        default_factory=list, description="調査で確認する PMC 信号（アドレス X8.4 か信号名。alarm_guide.csv の signals 列）"
    )
    steps: list[str] = Field(default_factory=list, description="現場での確認手順（順番どおり。steps 列）")
    caution: str = Field(default="", description="安全上の注意・やってはいけないこと（caution 列）")
    escalate: str = Field(default="", description="自分で対応せず連絡する条件と連絡先（escalate 列）")


class AlarmTypeInfo(BaseModel):
    """アラーム種別（PS, SV など）の説明（data/alarm_types.csv から読み込む）。"""

    type: str = Field(description="種別（PS, SV など）")
    name: str = Field(description="種別の名前")
    description: str = Field(default="", description="どんなときに出るアラームか")


class Alarm(BaseModel):
    """CNC の 1 件のアラーム。"""

    type: str = Field(description="アラーム種別（PS, SV, OT, SP, EX など）")
    number: int = Field(description="アラーム番号")
    code: str = Field(description="表示用のアラームコード（例: PS0010）")
    message: str = Field(description="CNC が表示するアラームメッセージ")
    axis: str | None = Field(default=None, description="関係する軸の番号（軸に依存しない場合は null）")
    guide: AlarmGuide | None = Field(default=None, description="解説（登録がないアラームは null）")

    @property
    def key(self) -> tuple[str, str]:
        """同じアラームかを判定するキー (コード, 軸)。同じコードでも軸が違えば別のアラームとする。"""
        return (self.code, self.axis or "")

    @property
    def label(self) -> str:
        """報告文用の表記（例: OT0506 POSITIVE OVERTRAVEL(SOFT 1)（軸 1））。"""
        axis = f"（軸 {self.axis}）" if self.axis else ""
        return f"{self.code} {self.message}{axis}"


class AlarmResult(BaseModel):
    """アラーム読み取りの結果。"""

    source: str = Field(description=SOURCE_DESC)
    machine: str = Field(default="", description=MACHINE_DESC)
    count: int = Field(description="発生中のアラーム件数")
    alarms: list[Alarm]
    notes: list[str] = Field(default_factory=list, description=NOTES_DESC)


class AlarmEvent(Alarm):
    """アラームの発生から解除までの記録。"""

    occurred_at: str = Field(description="発生を検出した日時（ISO 8601）")
    cleared_at: str | None = Field(default=None, description="解除を検出した日時（発生中なら null）")
    active: bool = Field(description="今も発生中なら true")
    interrupted: bool = Field(
        default=False, description="CNC を読めなくなったため、最後に読めた時刻で区切った記録（本当に解除されたかは不明）"
    )
    continued: bool = Field(default=False, description="CNC を読めなかった時間の前から続いていた（新しい発生ではない）")


class AlarmCount(BaseModel):
    """期間中のアラームのコードごとの発生回数（収集ツールが SQL で数える）。"""

    code: str = Field(description="アラームコード")
    message: str = Field(description="メッセージ")
    count: int = Field(description="発生回数（CNC を読めなかった時間をはさんだ続きは数えない）")


class AlarmHistoryResult(BaseModel):
    """アラーム履歴の結果。"""

    source: str = Field(description=SOURCE_DESC)
    machine: str = Field(default="", description=MACHINE_DESC)
    since: str = Field(description="検索の開始日時（ISO 8601）")
    count: int = Field(description="該当した件数")
    events: list[AlarmEvent] = Field(description="新しい順")
    notes: list[str] = Field(default_factory=list, description=NOTES_DESC)


# ---------------------------------------------------------------------------
# 主軸回転数
# ---------------------------------------------------------------------------


class Spindle(BaseModel):
    """1 本の主軸の回転数。"""

    number: int = Field(description="主軸番号（1 始まり）")
    name: str = Field(description="主軸名（S1 など）")
    actual_rpm: int = Field(description="実回転数 [min^-1]。0 なら停止")


def to_spindles(speeds: list[tuple[str, int]]) -> list[Spindle]:
    """収集処理の (主軸名, 実回転数) を、番号付きの Spindle にする。"""
    return [Spindle(number=i, name=name, actual_rpm=rpm) for i, (name, rpm) in enumerate(speeds, start=1)]


class SpindleResult(BaseModel):
    """主軸回転数読み取りの結果。"""

    source: str = Field(description=SOURCE_DESC)
    machine: str = Field(default="", description=MACHINE_DESC)
    spindles: list[Spindle]
    notes: list[str] = Field(default_factory=list, description=NOTES_DESC)


class SpindleStats(BaseModel):
    """期間内の主軸回転数の統計。"""

    name: str = Field(description="主軸名")
    samples: int = Field(description="記録件数")
    min_rpm: int = Field(description="最小 [min^-1]")
    max_rpm: int = Field(description="最大 [min^-1]")
    avg_rpm: float = Field(description="平均 [min^-1]")
    first_at: str = Field(description="最初の記録日時")
    last_at: str = Field(description="最後の記録日時")
    running_samples: int | None = Field(default=None, description="回転中（0 以外）だった記録件数")
    avg_running_rpm: float | None = Field(default=None, description="回転中だけの平均 [min^-1]（回転していなければ null）")


class SpindleSample(BaseModel):
    """主軸回転数の 1 件の記録。"""

    recorded_at: str = Field(description="記録日時（ISO 8601）")
    name: str = Field(description="主軸名")
    actual_rpm: int = Field(description="実回転数 [min^-1]")


class SpindleHistoryResult(BaseModel):
    """主軸回転数の履歴の結果。"""

    source: str = Field(description=SOURCE_DESC)
    machine: str = Field(default="", description=MACHINE_DESC)
    since: str = Field(description="検索の開始日時（ISO 8601）")
    stats: list[SpindleStats] = Field(description="主軸ごとの統計")
    samples: list[SpindleSample] = Field(description="最近の記録（古い順。件数は上限あり）")
    notes: list[str] = Field(default_factory=list, description=NOTES_DESC)


# ---------------------------------------------------------------------------
# 運転状態・位置
# ---------------------------------------------------------------------------


class StatusCode(BaseModel):
    """CNC の状態の値（cnc_statinfo）。"""

    code: int = Field(description="CNC が返した値")
    name: str = Field(description="CNC の画面に出る略号（例: MEM, STRT, EMG）")
    label: str = Field(description="意味（例: メモリ運転（自動運転）、自動運転中）")


class SpindleLoad(BaseModel):
    name: str = Field(description="主軸名（S1 など）")
    load: float = Field(description="主軸の負荷 [%]（負荷メータの値）")


class Operation(BaseModel):
    """運転モード・運転状態・プログラム番号・送り・主軸負荷。"""

    mode: StatusCode = Field(description="運転モード（MEM=自動運転、MDI、EDIT=編集、JOG、HND=ハンドル など）")
    run: StatusCode = Field(description="運転状態（STRT=自動運転中、HOLD=一時停止、STOP=停止、****=リセット）")
    motion: StatusCode = Field(description="軸移動中か（MTN=移動中、DWL=ドウェル中）")
    emergency: StatusCode = Field(description="非常停止の状態（EMG=非常停止中）")
    alarm: StatusCode = Field(description="アラームの状態（ALM=アラーム発生中、BAT=バッテリ電圧低下 など）")
    program_number: int | None = Field(default=None, description="実行中のプログラム番号（O 番号。読めなければ null）")
    main_program_number: int | None = Field(default=None, description="メインプログラム番号（読めなければ null）")
    feed_rate: int | None = Field(
        default=None, description="実際の送り速度 [mm/min]（インチ設定なら inch/min。読めなければ null）"
    )
    spindle_loads: list[SpindleLoad] | None = Field(default=None, description="主軸ごとの負荷 [%]（読めなければ null）")
    unavailable: list[str] = Field(
        default_factory=list, description="この CNC では読めなかった項目（機種・オプションによる）"
    )

    @property
    def running(self) -> bool:
        """自動運転中（STRT）か。"""
        return self.run.name == "STRT"

    def describe(self) -> str:
        """「自動運転中（MEM）、O1234 を実行中、送り 1500 mm/min。」のような要約。"""
        parts = [f"{self.run.label}（{self.mode.name}）"]
        if self.emergency.name == "EMG":
            parts.insert(0, "非常停止中")
        if self.program_number is not None:
            parts.append(f"O{self.program_number} を実行中" if self.running else f"選択中のプログラム O{self.program_number}")
        if self.feed_rate is not None and self.running:
            parts.append(f"送り {self.feed_rate} mm/min")
        if self.spindle_loads:
            parts.append("主軸負荷 " + "、".join(f"{s.name} {s.load:g}%" for s in self.spindle_loads))
        return "、".join(parts) + "。"


class AxisPosition(BaseModel):
    name: str = Field(description="軸名（X, Y, Z など）")
    absolute: float = Field(description="絶対座標（ワーク座標系）")
    machine: float = Field(description="機械座標")
    relative: float = Field(description="相対座標")
    distance: float = Field(description="残移動量（今のブロックで残っている移動量）")
    unit: str = Field(description="単位（mm / inch / deg）")


class OperationResult(BaseModel):
    """運転状態の読み取り結果。"""

    source: str = Field(description=SOURCE_DESC)
    machine: str = Field(default="", description=MACHINE_DESC)
    operation: Operation
    summary: str = Field(description="運転状態の要約（そのまま回答に使える文）")
    notes: list[str] = Field(default_factory=list, description=NOTES_DESC)


class PositionResult(BaseModel):
    """各軸の位置の読み取り結果。"""

    source: str = Field(description=SOURCE_DESC)
    machine: str = Field(default="", description=MACHINE_DESC)
    axes: list[AxisPosition]
    notes: list[str] = Field(default_factory=list, description=NOTES_DESC)


# ---------------------------------------------------------------------------
# 状態まとめ
# ---------------------------------------------------------------------------


class StatusResult(BaseModel):
    """CNC の状態まとめ（アラーム + 主軸回転数）。"""

    source: str = Field(description=SOURCE_DESC)
    machine: str = Field(default="", description=MACHINE_DESC)
    summary: str = Field(description="状態の要約（そのまま回答に使える文）")
    alarm_count: int = Field(description="発生中のアラーム件数")
    alarms: list[Alarm]
    spindles: list[Spindle]
    operation: Operation | None = Field(
        default=None, description="運転モード・運転状態・プログラム番号・送り・主軸負荷（読めなければ null）"
    )
    notes: list[str] = Field(default_factory=list, description=NOTES_DESC)


class MachineSummary(BaseModel):
    """1 台の機械の様子（cnc_list_machines の 1 行）。"""

    machine: str = Field(description=MACHINE_DESC)
    source: str | None = Field(default=None, description=SOURCE_DESC + "。読めなかったら null")
    reachable: bool = Field(description="収集ツール・CNC から読めたら true")
    error: str | None = Field(default=None, description="読めなかった理由と次にすること（読めたら null）")
    alarm_count: int | None = Field(default=None, description="発生中のアラーム件数（読めなかったら null）")
    alarms: list[str] = Field(default_factory=list, description="発生中のアラーム（コード メッセージ（軸））")
    spindles: list[Spindle] = Field(default_factory=list)
    run: StatusCode | None = Field(default=None, description="運転状態（STRT=自動運転中 など。読めなければ null）")
    summary: str = Field(description="この機械の様子の要約")


class MachineListResult(BaseModel):
    """登録されているすべての機械の様子。"""

    count: int = Field(description="登録されている機械の台数")
    machines: list[MachineSummary]
    summary: str = Field(description="全体の要約（そのまま回答に使える文）")
    notes: list[str] = Field(default_factory=list, description=NOTES_DESC)


# ---------------------------------------------------------------------------
# PMC
# ---------------------------------------------------------------------------


class PmcDataType(str, Enum):
    """PMC の読み取り単位。値は FOCAS の data_type に対応する。"""

    BYTE = "byte"
    WORD = "word"
    LONG = "long"

    @property
    def size(self) -> int:
        return {"byte": 1, "word": 2, "long": 4}[self.value]


# PMC アドレス種別と FOCAS の adr_type の対応（読み取り可能なもののみ）
PMC_ADDRESS_TYPES: dict[str, int] = {
    "G": 0,  # PMC → CNC
    "F": 1,  # CNC → PMC
    "Y": 2,
    "X": 3,
    "A": 4,
    "R": 5,
    "T": 6,
    "K": 7,
    "C": 8,
    "D": 9,
    "E": 12,
}

PMC_MAX_ADDRESS = 65535  # FOCAS の pmc_rdpmcrng はアドレスが unsigned short

_ADDRESS_RE = re.compile(r"^\s*([A-Za-z])\s*(\d{1,5})\s*$")
_BIT_ADDRESS_RE = re.compile(r"^\s*([A-Za-z])\s*(\d{1,5})\.([0-7])\s*$")


@dataclass(frozen=True)
class PmcAddress:
    """PMC アドレス（例: R100 → type="R", number=100）。"""

    type: str
    number: int

    @classmethod
    def parse(cls, text: str) -> "PmcAddress":
        """"R100" のような文字列を解析する。不正なら ValueError。"""
        m = _ADDRESS_RE.match(text)
        bit = _BIT_ADDRESS_RE.match(text)
        if bit:
            byte_adr = f"{bit.group(1).upper()}{bit.group(2)}"
            n = int(bit.group(3))
            raise ValueError(
                f"ビット単位の指定（{text.strip()}）には対応していません。"
                f"address={byte_adr} を byte で読み、bits の右から {n + 1} 桁目（ビット {n}）を見てください"
            )
        if not m:
            raise ValueError(f"PMC アドレスの形式が不正です: {text!r}（例: R100, X8, D0）")
        adr_type = m.group(1).upper()
        if adr_type not in PMC_ADDRESS_TYPES:
            allowed = ", ".join(PMC_ADDRESS_TYPES)
            raise ValueError(f"未対応の PMC アドレス種別です: {adr_type}（対応: {allowed}）")
        return cls(adr_type, int(m.group(2)))

    @classmethod
    def parse_with_bit(cls, text: str) -> tuple["PmcAddress", int | None]:
        """"X8.4" / "X8" を (アドレス, ビット) に分ける（信号名表の読み込み用）。"""
        bit = _BIT_ADDRESS_RE.match(text)
        if bit:
            return cls.parse(f"{bit.group(1)}{bit.group(2)}"), int(bit.group(3))
        return cls.parse(text), None

    def __str__(self) -> str:
        return f"{self.type}{self.number:04d}"


class PmcSignal(BaseModel):
    """PMC 信号名表（data/pmc_signals.csv）の 1 行。"""

    address: str = Field(description="アドレス（例: X0008）")
    bit: int | None = Field(default=None, description="ビット番号 0〜7（アドレス全体の名前なら null）")
    name: str = Field(description="信号名")
    comment: str = Field(default="", description="説明")
    state: str | None = Field(default=None, description="読み取った状態（ON / OFF）。検索結果では null")

    @property
    def label(self) -> str:
        return self.address if self.bit is None else f"{self.address}.{self.bit}"


class PmcValue(BaseModel):
    """1 アドレス分の PMC 値。"""

    address: str = Field(description="アドレス（例: R0100）")
    value: int = Field(description="値（符号なし整数）")
    bits: str = Field(description="2 進表記（上位ビットが左。byte なら #7…#0）")
    signals: list[PmcSignal] = Field(
        default_factory=list, description="このアドレスに登録された信号名と、ビットごとの ON / OFF"
    )


class PmcResult(BaseModel):
    """PMC 読み取りの結果。"""

    source: str = Field(description=SOURCE_DESC)
    machine: str = Field(default="", description=MACHINE_DESC)
    start: str = Field(description="先頭アドレス")
    data_type: PmcDataType
    values: list[PmcValue]
    notes: list[str] = Field(default_factory=list, description=NOTES_DESC)


class PmcSignalSearchResult(BaseModel):
    """PMC 信号名の検索結果。"""

    keyword: str = Field(description="検索したキーワード")
    count: int = Field(description="見つかった件数")
    signals: list[PmcSignal] = Field(description="該当した信号（アドレス・ビット・信号名・説明）")
    notes: list[str] = Field(default_factory=list, description=NOTES_DESC)


# ---------------------------------------------------------------------------
# アラームの自動調査
# ---------------------------------------------------------------------------


class RelatedSignal(BaseModel):
    """アラームの調査で確認した PMC 信号（alarm_guide.csv の signals 列）。"""

    target: str = Field(description="alarm_guide.csv に書かれた信号（アドレスか信号名）")
    address: str | None = Field(default=None, description="アドレス（例: X0008）。わからなければ null")
    bit: int | None = Field(default=None, description="ビット番号（アドレス全体なら null）")
    name: str = Field(default="", description="信号名")
    comment: str = Field(default="", description="説明")
    value: int | None = Field(default=None, description="読み取ったバイトの値")
    state: str | None = Field(default=None, description="ビットの状態（ON / OFF）")
    error: str | None = Field(default=None, description="読めなかった理由")

    @property
    def label(self) -> str:
        if self.address is None:
            return self.target
        return self.address if self.bit is None else f"{self.address}.{self.bit}"


class AlarmInvestigation(BaseModel):
    """1 件のアラームの調査結果。"""

    alarm: Alarm = Field(description="アラーム（解説付き）")
    active: bool = Field(description="今も発生中なら true")
    occurred_at: str | None = Field(default=None, description="発生を検出した日時（履歴がなければ null）")
    duration_seconds: int | None = Field(default=None, description="発生から今（解除済みなら解除）までの秒数")
    count_24h: int | None = Field(default=None, description="同じコードの直近 24 時間の発生回数（今回を含む）")
    count_7d: int | None = Field(default=None, description="同じコードの直近 7 日間の発生回数（今回を含む）")
    previous_at: str | None = Field(default=None, description="同じコードの前回の発生日時")
    signals: list[RelatedSignal] = Field(default_factory=list, description="確認した PMC 信号と状態")
    findings: list[str] = Field(default_factory=list, description="データから分かったこと（推測は含まない）")


class InvestigationResult(BaseModel):
    """アラームの自動調査の結果。"""

    source: str = Field(description=SOURCE_DESC)
    machine: str = Field(default="", description=MACHINE_DESC)
    investigated_at: str = Field(description="調査した日時")
    count: int = Field(description="調査したアラームの件数")
    investigations: list[AlarmInvestigation]
    spindles: list[Spindle] = Field(description="今の主軸回転数")
    spindle_summary: str = Field(description="主軸の様子（今と直前 10 分）")
    report: str = Field(description="調査結果の報告文（Markdown。そのまま共有できる）")
    notes: list[str] = Field(default_factory=list, description=NOTES_DESC)


# ---------------------------------------------------------------------------
# 引き継ぎ・日報
# ---------------------------------------------------------------------------


class AlarmSummary(BaseModel):
    """期間中のアラームのコードごとの集計。"""

    code: str = Field(description="アラームコード")
    message: str = Field(description="メッセージ")
    title: str | None = Field(default=None, description="解説の内容（未登録なら null）")
    count: int = Field(description="期間中の発生回数（期間前から続いていたものは含まない）")
    total_seconds: int = Field(description="期間中に発生していた時間の合計 [秒]")
    last_at: str = Field(description="最後に発生した日時（期間前から続いていたものはその発生日時）")
    active: bool = Field(description="今も発生中なら true")


class SpindleRunSummary(BaseModel):
    """期間中の主軸の回転状況。"""

    name: str = Field(description="主軸名")
    samples: int = Field(description="記録件数")
    running_ratio: float | None = Field(default=None, description="回転中だった記録の割合（0〜1）")
    max_rpm: int = Field(description="最大 [min^-1]")
    avg_running_rpm: float | None = Field(default=None, description="回転中だけの平均 [min^-1]")


class ShiftReport(BaseModel):
    """引き継ぎ・日報の集計結果。"""

    source: str = Field(description=SOURCE_DESC)
    machine: str = Field(default="", description=MACHINE_DESC)
    period_start: str = Field(description="集計の開始日時")
    period_end: str = Field(description="集計の終了日時（作成日時）")
    alarm_occurrences: int = Field(description="期間中のアラーム発生回数")
    alarm_seconds: int = Field(description="期間中に 1 件以上のアラームが出ていた時間 [秒]（重なりは 1 回と数える）")
    active_alarms: list[Alarm] = Field(description="作成時点で発生中のアラーム（解説付き）")
    alarms: list[AlarmSummary] = Field(description="コードごとの集計（回数の多い順）")
    spindles: list[SpindleRunSummary] = Field(description="主軸ごとの回転状況")
    highlights: list[str] = Field(description="引き継ぎ事項（そのまま伝えられる文）")
    trends: list[str] = Field(default_factory=list, description="過去 7 日間と比べた傾向（そのまま伝えられる文）")
    report: str = Field(description="引き継ぎ・日報の本文（Markdown。そのまま共有できる）")
    notes: list[str] = Field(default_factory=list, description=NOTES_DESC)


# ---------------------------------------------------------------------------
# 繰り返しと傾向
# ---------------------------------------------------------------------------


class AlarmTrend(BaseModel):
    """直近の期間と基準期間を比べたアラームの傾向。"""

    code: str = Field(description="アラームコード")
    message: str = Field(description="メッセージ")
    title: str | None = Field(default=None, description="解説の内容（未登録なら null）")
    kind: str = Field(description="傾向（増加 / 新規 / 繰り返し / 減少）")
    recent_count: int = Field(description="直近の期間の発生回数")
    baseline_count: int = Field(description="基準期間の発生回数")
    baseline_avg: float = Field(description="基準期間の、直近の期間と同じ長さあたりの平均回数")
    description: str = Field(description="傾向の説明文")


class SpindleTrend(BaseModel):
    """直近の期間と基準期間を比べた主軸の様子。"""

    name: str = Field(description="主軸名")
    recent_running_ratio: float | None = Field(default=None, description="直近の回転中の割合（0〜1）")
    baseline_running_ratio: float | None = Field(default=None, description="基準期間の回転中の割合（0〜1）")
    recent_avg_running_rpm: float | None = Field(default=None, description="直近の回転中の平均 [min^-1]")
    baseline_avg_running_rpm: float | None = Field(default=None, description="基準期間の回転中の平均 [min^-1]")
    recent_max_rpm: int = Field(description="直近の最大 [min^-1]")
    baseline_max_rpm: int = Field(description="基準期間の最大 [min^-1]")
    changes: list[str] = Field(default_factory=list, description="いつもと違う点（なければ空）")


class TrendResult(BaseModel):
    """繰り返しと傾向の検出結果。"""

    source: str = Field(description=SOURCE_DESC)
    machine: str = Field(default="", description=MACHINE_DESC)
    period_start: str = Field(description="直近の期間の開始日時")
    period_end: str = Field(description="直近の期間の終了日時（作成日時）")
    baseline_start: str = Field(description="基準期間の開始日時（終了は period_start）")
    alarms: list[AlarmTrend] = Field(description="傾向のあるアラーム（増加・新規・繰り返し・減少の順）")
    spindles: list[SpindleTrend] = Field(description="主軸ごとの比較")
    findings: list[str] = Field(description="見つかった傾向（そのまま伝えられる文）")
    report: str = Field(description="傾向の報告文（Markdown）")
    notes: list[str] = Field(default_factory=list, description=NOTES_DESC)


# ---------------------------------------------------------------------------
# 新人の教育
# ---------------------------------------------------------------------------


class AlarmExplanation(BaseModel):
    """新人向けのアラームの説明。"""

    code: str = Field(description="アラームコード")
    type: str = Field(description="種別（PS, SV など）")
    type_info: AlarmTypeInfo | None = Field(default=None, description="種別の説明（alarm_types.csv。未登録なら null）")
    guide: AlarmGuide | None = Field(default=None, description="解説・確認手順・注意・連絡条件（未登録なら null）")


class ExplainResult(BaseModel):
    """新人向けのアラーム説明の結果。"""

    code: str = Field(description="調べたアラームコード")
    found: bool = Field(description="解説が登録されていれば true")
    explanation: AlarmExplanation
    text: str = Field(description="新人向けの説明文（Markdown。そのまま渡せる）")
    notes: list[str] = Field(default_factory=list, description=NOTES_DESC)


class QuizQuestion(BaseModel):
    """アラームのクイズ 1 問。"""

    number: int = Field(description="問題番号（1 始まり）")
    code: str = Field(description="出題したアラームコード")
    question: str = Field(description="問題文")
    choices: list[str] = Field(description="選択肢（番号は 1 始まり）")
    answer: int = Field(description="正解の選択肢の番号（1 始まり）。回答を聞くまでユーザーに見せない")
    explanation: str = Field(description="正解の解説")


class QuizResult(BaseModel):
    """アラームのクイズ。"""

    source: str | None = Field(default=None, description="履歴の取得元（履歴を使わなかったら null）")
    count: int = Field(description="問題数")
    frequent_codes: list[str] = Field(description="この機械で最近よく出たアラーム（優先して出題した順）")
    questions: list[QuizQuestion]
    notes: list[str] = Field(default_factory=list, description=NOTES_DESC)
