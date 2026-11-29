"""CNC 読み取りツール（現在のアラーム / 主軸回転数 / PMC）。

すべて読み取り専用。CNC への書き込みを行うツールはここに置かない。
ツール関数は同期関数で、SDK がワーカースレッドで実行する。
FOCAS のハンドルはスレッド間で共有できないため、ロックで呼び出しを直列化する。
"""

import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, TypeVar

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from config.settings import settings
from src.cnc.collector import CncCollector, CncError, create_collector
from src.cnc.models import (
    PMC_MAX_ADDRESS,
    AlarmResult,
    PmcAddress,
    PmcDataType,
    PmcResult,
    PmcValue,
    Spindle,
    SpindleResult,
)
from src.utils.logger import get_logger

logger = get_logger(__name__)

T = TypeVar("T")

PMC_MAX_COUNT = 100

_lock = threading.Lock()
_collector: CncCollector | None = None


def get_collector() -> CncCollector:
    """収集処理を返す（初回呼び出し時に生成）。"""
    global _collector
    if _collector is None:
        _collector = create_collector()
        logger.info("CNC collector: %s (%s)", type(_collector).__name__, settings.collector_url)
    return _collector


def set_collector(collector: CncCollector | None) -> None:
    """収集処理を差し替える（テスト用）。None で次回呼び出し時に再生成。"""
    global _collector
    _collector = collector


def _run(name: str, fn: Callable[[CncCollector], T]) -> tuple[T, str]:
    """排他制御付きで収集処理を呼び、(結果, 取得元) を返す。CncError は ToolError に変換する。"""
    with _lock:
        try:
            collector = get_collector()
            result = fn(collector)
            source = collector.source  # ロック内で読む（HttpCollector は応答ごとに更新されるため）
        except CncError as e:
            logger.warning("%s failed: %s", name, e)
            raise ToolError(f"CNC からの読み取りに失敗しました: {e}") from e
    logger.info("%s ok (source=%s)", name, source)
    return result, source


# ---------------------------------------------------------------------------
# ツール
# ---------------------------------------------------------------------------


def cnc_read_alarms() -> AlarmResult:
    """CNC で今発生しているアラーム（alarm・エラー・異常）の一覧を読み取る。

    使う場面: 「機械が止まった」「アラーム／エラーが出ている」「異常はないか」
    「アラームの原因は」など、CNC の異常や停止の理由を聞かれたとき。
    「機械の状態は？」のような漠然とした質問でも最初に使う。

    返す内容: アラームごとの種別（PS, SV, OT など）、番号、コード（例: PS0010）、
    メッセージ、関係する軸の番号。アラームがなければ count=0。

    使わない場面: 過去のアラーム履歴（未対応）。主軸の回転は cnc_read_spindle_speed、
    PMC 信号は cnc_read_pmc を使う。
    """
    alarms, source = _run("cnc_read_alarms", lambda c: c.read_alarms())
    return AlarmResult(source=source, count=len(alarms), alarms=alarms)


def cnc_read_spindle_speed() -> SpindleResult:
    """CNC の各主軸（スピンドル・spindle）の実回転数（rpm）を読み取る。

    使う場面: 「主軸は回っているか」「スピンドルの回転数は」「rpm を知りたい」
    「S 指令どおりに回っているか」など、主軸の回転状態を聞かれたとき。

    返す内容: 主軸ごとの番号、名前（S1 など）、実回転数 actual_rpm
    [min^-1 = rpm]。0 なら停止している。

    注意: 返すのは実際の回転数で、プログラムの指令値（S コード）ではない。
    主軸負荷・送り速度・オーバライドは未対応。
    """
    speeds, source = _run("cnc_read_spindle_speed", lambda c: c.read_spindle_speeds())
    spindles = [Spindle(number=i, name=name, actual_rpm=rpm) for i, (name, rpm) in enumerate(speeds, start=1)]
    return SpindleResult(source=source, spindles=spindles)


def cnc_read_pmc(
    address: Annotated[
        str,
        Field(
            description=(
                "先頭アドレス。種別 + 番号で指定する（例: R100, X8, D0）。"
                "対応種別: G F Y X A R T K C D E。"
                "ビット指定（X8.4）は不可。ビットを知りたいときは X8 を指定して bits から読む"
            )
        ),
    ],
    count: Annotated[
        int,
        Field(ge=1, le=PMC_MAX_COUNT, description=f"読み取る個数（1〜{PMC_MAX_COUNT}）。1 つだけなら省略してよい"),
    ] = 1,
    data_type: Annotated[
        PmcDataType,
        Field(description="読み取り単位。byte=1バイト（信号・ビットを見るとき）, word=2バイト, long=4バイト（数値データ）"),
    ] = PmcDataType.BYTE,
) -> PmcResult:
    """CNC の PMC（ラダー・ladder・信号 signal）のアドレスの値を、指定した個数だけ連続して読み取る。

    使う場面: PMC 信号・ラダーの状態・内部リレーやデータテーブルの値を聞かれたとき
    （例: 「X8.4 は ON か」「R100 の値は」「D0 から 10 個見せて」）。

    ビットの読み方: X8.4 を知りたいときは address=X8 を byte で読み、
    bits の右から 5 桁目（ビット 4）を見る。1 なら ON。

    word / long の場合、アドレスは 2 / 4 ずつ進む（R100 から word で 3 個 → R100, R102, R104）。

    使わない場面: 読むアドレスがわからないとき（信号名からアドレスへの変換は未対応）。
    アドレスを推測で決めず、ユーザーに確認する。
    """
    try:
        start = PmcAddress.parse(address)
    except ValueError as e:
        raise ToolError(str(e)) from e

    last = start.number + count * data_type.size - 1
    if last > PMC_MAX_ADDRESS:
        raise ToolError(f"読み取り範囲がアドレスの上限（{PMC_MAX_ADDRESS}）を超えています: {start.type}{last}")

    raw, source = _run("cnc_read_pmc", lambda c: c.read_pmc(start, data_type, count))

    width = data_type.size * 8
    values = [
        PmcValue(
            address=str(PmcAddress(start.type, start.number + i * data_type.size)),
            value=v,
            bits=format(v, f"0{width}b"),
        )
        for i, v in enumerate(raw)
    ]
    return PmcResult(source=source, start=str(start), data_type=data_type, values=values)


@dataclass(frozen=True)
class ToolSpec:
    """登録するツールと、クライアントの画面に出す表示名。"""

    fn: Callable[..., Any]
    title: str


CNC_TOOLS = [
    ToolSpec(cnc_read_alarms, "CNC アラーム読み取り"),
    ToolSpec(cnc_read_spindle_speed, "CNC 主軸回転数読み取り"),
    ToolSpec(cnc_read_pmc, "CNC PMC 読み取り"),
]
