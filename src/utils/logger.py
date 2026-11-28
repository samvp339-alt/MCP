"""ロギング設定。

stdio トランスポートでは stdout が MCP の通信路になるため、
ログは必ず stderr に出力する。print() は使わないこと。
"""

import logging
import sys

from config.settings import settings

_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
_configured = False


def setup_logging(level: str | None = None) -> None:
    """ルートロガーを stderr 出力で初期化する（2回目以降は何もしない）。"""
    global _configured
    if _configured:
        return
    logging.basicConfig(
        level=level or settings.log_level,
        stream=sys.stderr,
        format=_FORMAT,
    )
    _configured = True


def get_logger(name: str) -> logging.Logger:
    """設定済みのロガーを返す。"""
    setup_logging()
    return logging.getLogger(name)
