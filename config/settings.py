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

    # CNC 接続
    cnc_collector: str = os.getenv("CNC_COLLECTOR", "fake").lower()  # fake / focas
    cnc_host: str = os.getenv("CNC_HOST", "127.0.0.1")
    cnc_port: int = int(os.getenv("CNC_PORT", "8193"))
    cnc_timeout: int = int(os.getenv("CNC_TIMEOUT", "10"))


settings = Settings()
