"""アプリケーション設定。

環境変数（およびプロジェクト直下の .env）から値を読み込む。
"""

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# .env があれば読み込む（既に設定済みの環境変数は上書きしない）
load_dotenv(PROJECT_ROOT / ".env")


@dataclass(frozen=True)
class Settings:
    server_name: str = os.getenv("MCP_SERVER_NAME", "my-mcp-server")
    version: str = "0.1.0"
    log_level: str = os.getenv("LOG_LEVEL", "INFO").upper()
    transport: str = os.getenv("MCP_TRANSPORT", "stdio")
    example_api_key: str | None = os.getenv("EXAMPLE_API_KEY") or None

    # CNC データ収集ツール
    cnc_collector: str = os.getenv("CNC_COLLECTOR", "http").lower()  # http / fake
    collector_url: str = os.getenv("COLLECTOR_URL", "http://127.0.0.1:8800")
    collector_timeout: float = float(os.getenv("COLLECTOR_TIMEOUT", "15"))

    # 参照データ（CSV）。結果にアラーム解説や PMC 信号名を付けるのに使う
    alarm_guide_path: str = os.getenv("ALARM_GUIDE_PATH", str(PROJECT_ROOT / "data" / "alarm_guide.csv"))
    pmc_signals_path: str = os.getenv("PMC_SIGNALS_PATH", str(PROJECT_ROOT / "data" / "pmc_signals.csv"))


settings = Settings()
