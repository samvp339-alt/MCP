# my-mcp-server

FANUC CNC（CNC GUIDE / 実機）のアラーム・主軸回転数・PMC を読み取る MCP サーバです（公式 [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) v2 の `MCPServer` を使用）。

## 構成

```
.
├── .python-version      # Python のバージョン指定（uv / pyenv）
├── pyproject.toml       # プロジェクト設定（uv用）
├── uv.lock              # 依存のロックファイル（uv が生成）
├── requirements.txt     # 依存関係（pip 互換用。uv export で生成）
├── .env.example         # 環境変数のテンプレート
├── src/
│   ├── server.py        # MCP サーバのメインファイル（instructions = ツールの使い分けガイド）
│   ├── tools/
│   │   ├── __init__.py  # register_tools()（表示名・読み取り専用の注釈を付けて登録）
│   │   └── cnc.py       # CNC ツール（cnc_read_*）
│   ├── cnc/             # 収集ツールとの接続部（HttpCollector / FakeCollector）
│   └── utils/
│       └── logger.py    # ロギング設定（stderr 出力）
├── cnc_collector/       # CNC データ収集ツール（別プロセス・32bit Python）
├── tests/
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

## GitHub Copilot（VS Code）に登録

`.vscode/mcp.json` に登録済みです。このフォルダを VS Code で開くと読み込まれます。

1. Copilot Chat を **Agent** モードにする
2. 初回は `.vscode/mcp.json` を開き、`my-mcp-server` の上に出る **Start** を押す（信頼の確認が出たら許可）
3. チャット欄のツールボタンで `cnc_read_alarms` などが選択されていることを確認する

コードを変更したら、同じ場所の **Restart** でサーバを再起動してください。
CNC ツールを使うには、CNC データ収集ツール（下記）を先に起動しておく必要があります。

## Claude Code に登録

プロジェクト直下の `.mcp.json` に登録済みです。手動で登録する場合:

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

## CNC データ取得の構成

```
GitHub Copilot ──stdio──> MCP サーバ (64bit Python)
                              │ HTTP (127.0.0.1:8800)
                              ▼
                          CNC データ収集ツール cnc_collector (32bit Python)
                              │ FOCAS2 (Fwlib32.dll)
                              ▼
                          CNC GUIDE (127.0.0.1:8193)
```

Fwlib32.dll は 32bit DLL のため、64bit の MCP サーバからは読み込めません。
そのため収集ツールを別プロセス（32bit Python）で動かし、ローカル HTTP で呼び出します。
収集ツールは標準ライブラリだけで動くので、32bit 環境へのパッケージのインストールは不要です。

### MCP ツール（すべて読み取り専用）

| ツール | 表示名 | 内容 |
|---|---|---|
| `cnc_read_alarms` | CNC アラーム読み取り | 現在発生中のアラーム一覧 |
| `cnc_read_spindle_speed` | CNC 主軸回転数読み取り | 各主軸の実回転数 [min^-1] |
| `cnc_read_pmc` | CNC PMC 読み取り | PMC アドレスの値（例: `address="R100", count=2, data_type="word"`） |

結果の `source` が `fake` の場合はダミーデータです。

### 収集ツールの起動

```powershell
# 32bit Python を用意（初回のみ）
uv python install cpython-3.12-windows-x86

# CNC GUIDE から取得
uv run --no-project --python cpython-3.12-windows-x86 python -m cnc_collector `
    --backend focas --dll C:\FOCAS2\Fwlib32.dll --cnc-host 127.0.0.1 --cnc-port 8193

# CNC なしで動作確認（ダミーデータ。64bit Python でも可）
uv run python -m cnc_collector --backend fake
```

`fwlibe1.dll` など Fwlib32.dll が使う DLL は、Fwlib32.dll と同じフォルダに置いてください。
FOCAS2 の DLL は FANUC の配布物なのでリポジトリには含めません（`.gitignore` で除外）。

### HTTP API（収集ツール）

| パス | 内容 |
|---|---|
| `GET /health` | 稼働確認 |
| `GET /alarms` | 現在のアラーム |
| `GET /spindles` | 主軸の実回転数 |
| `GET /pmc?type=R&start=100&data_type=byte&count=1` | PMC の値 |

エラー時は `{"error": {"code": "...", "message": "..."}}`（400 入力エラー / 502 CNC 読み取りエラー / 500 想定外）。

### 設定

MCP サーバ側（`.env`）: `CNC_COLLECTOR`（`http` / `fake`）、`COLLECTOR_URL`、`COLLECTOR_TIMEOUT`
収集ツール側（環境変数またはオプション）: `COLLECTOR_PORT`、`COLLECTOR_BACKEND`、`FOCAS_DLL_PATH`、`CNC_HOST`、`CNC_PORT`、`CNC_TIMEOUT`

## ツールの追加

1. `src/tools/cnc.py`（または新しいモジュール）に関数を書く。ツール名は関数名になるので `cnc_` で始める
2. `ToolSpec(関数, "表示名")` を `CNC_TOOLS` に加える
3. `src/server.py` の `INSTRUCTIONS`（ツールの使い分け・できないこと）を更新する

型ヒントと docstring から入力スキーマと説明文が自動生成されます。
説明文と引数の `description` は、Copilot などがツールを選ぶ唯一の手がかりです。
「使う場面」「返す内容」「使わない場面」を必ず書いてください（`tests/test_tools.py` で確認しています）。

## 依存関係の追加

```powershell
uv add httpx
uv export --no-hashes --no-emit-project -o requirements.txt   # requirements.txt を更新
```

> **注意:** stdio トランスポートでは stdout が通信路になるため、`print()` は使わず `src.utils.logger.get_logger()` を使ってください（stderr に出力されます）。
