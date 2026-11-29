# my-mcp-server

Python製 MCP サーバのひな形です（公式 [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) v2 の `MCPServer` を使用）。

## 構成

```
.
├── .python-version      # Python のバージョン指定（uv / pyenv）
├── pyproject.toml       # プロジェクト設定（uv用）
├── uv.lock              # 依存のロックファイル（uv が生成）
├── requirements.txt     # 依存関係（pip 互換用。uv export で生成）
├── .env.example         # 環境変数のテンプレート
├── src/
│   ├── server.py        # MCP サーバのメインファイル（Resource / Prompt もここ）
│   ├── tools/           # ツール（関数）の実装
│   │   └── __init__.py  # ツール定義と register_tools()
│   └── utils/
│       └── logger.py    # ロギング設定（stderr 出力）
├── tests/
│   └── test_tools.py
└── config/
    └── settings.py      # 環境変数 / .env から設定を読み込む
```

## セットアップ

```powershell
uv sync --extra dev
copy .env.example .env   # 必要に応じて値を編集
```

pip を使う場合:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pip install -e .
```

## 起動・確認

```powershell
uv run my-mcp-server                   # stdio で起動（通常はクライアントが起動する）
uv run mcp dev src/server.py           # MCP Inspector で動作確認（Node.js が必要）
uv run pytest                          # テスト
```

## Claude Code に登録

```powershell
claude mcp add my-mcp-server -- uv --directory C:\work\MCP run my-mcp-server
```

## Claude Desktop に登録

`claude_desktop_config.json` に追加:

```json
{
  "mcpServers": {
    "my-mcp-server": {
      "command": "uv",
      "args": ["--directory", "C:\\work\\MCP", "run", "my-mcp-server"]
    }
  }
}
```

## CNC ツール（仮実装）

| ツール | 内容 |
|---|---|
| `read_alarms` | 現在発生中のアラーム一覧 |
| `read_spindle_speed` | 各主軸の実回転数 [min^-1] |
| `read_pmc` | PMC アドレスの値（例: `address="R100", count=2, data_type="word"`） |

すべて読み取り専用です。収集処理は `CNC_COLLECTOR` で切り替えます（現在は `fake` のみ実装、ダミーデータを返す）。
FOCAS 経由の実装は `src/cnc/collector.py` の `CncCollector` プロトコルに沿って追加してください。

## ツールの追加

`src/tools/__init__.py` に関数を書いて `TOOLS` に加えるだけです。
ツールが増えたら `src/tools/weather.py` のようにモジュールを分け、`__init__.py` で import して `TOOLS` に並べてください。

型ヒントと docstring から入力スキーマが自動生成されます。

## 依存関係の追加

```powershell
uv add httpx
uv export --no-hashes --no-emit-project -o requirements.txt   # requirements.txt を更新
```

> **注意:** stdio トランスポートでは stdout が通信路になるため、`print()` は使わず `src.utils.logger.get_logger()` を使ってください（stderr に出力されます）。
