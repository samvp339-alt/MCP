"""CNC 読み取りツール（現在のアラーム / 主軸回転数 / PMC）。

すべて読み取り専用。CNC への書き込みを行うツールはここに置かない。
ツール関数は同期関数で、SDK がワーカースレッドで実行する。
FOCAS のハンドルはスレッド間で共有できないため、ロックで呼び出しを直列化する。
"""

import threading
from collections.abc import Callable
from typing import Annotated, TypeVar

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


def read_alarms() -> AlarmResult:
    """CNC で現在発生中のアラームを読み取る。

    アラームがなければ count=0 で空のリストを返す。
    """
    alarms, source = _run("read_alarms", lambda c: c.read_alarms())
    return AlarmResult(source=source, count=len(alarms), alarms=alarms)


def read_spindle_speed() -> SpindleResult:
    """CNC の各主軸の実回転数 [min^-1] を読み取る。"""
    speeds, source = _run("read_spindle_speed", lambda c: c.read_spindle_speeds())
    spindles = [Spindle(number=i, name=name, actual_rpm=rpm) for i, (name, rpm) in enumerate(speeds, start=1)]
    return SpindleResult(source=source, spindles=spindles)


def read_pmc(
    address: Annotated[
        str,
        Field(description="先頭アドレス。種別 + 番号で指定（例: R100, X8, D0）。対応種別: G F Y X A R T K C D E"),
    ],
    count: Annotated[
        int,
        Field(ge=1, le=PMC_MAX_COUNT, description=f"読み取る個数（1〜{PMC_MAX_COUNT}）"),
    ] = 1,
    data_type: Annotated[
        PmcDataType,
        Field(description="読み取り単位。byte=1バイト, word=2バイト, long=4バイト"),
    ] = PmcDataType.BYTE,
) -> PmcResult:
    """CNC の PMC アドレスの値を連続して読み取る。

    word / long の場合、アドレスは 2 / 4 ずつ進む（例: R100 から word で 3 個 → R100, R102, R104）。
    各値には 2 進表記も付けるので、ビット（例: X8.4）の状態はそこから読み取れる。
    """
    try:
        start = PmcAddress.parse(address)
    except ValueError as e:
        raise ToolError(str(e)) from e

    last = start.number + count * data_type.size - 1
    if last > PMC_MAX_ADDRESS:
        raise ToolError(f"読み取り範囲がアドレスの上限を超えています: {start.type}{last}")

    raw, source = _run("read_pmc", lambda c: c.read_pmc(start, data_type, count))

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


CNC_TOOLS = [read_alarms, read_spindle_speed, read_pmc]
