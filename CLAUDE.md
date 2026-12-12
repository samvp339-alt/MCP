# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

FANUC CNC（CNC GUIDE / 実機）のアラーム・主軸回転数・PMC・履歴を読む、読み取り専用の MCP サーバ。
コード・コメント・docstring・ログ・コミットメッセージはすべて日本語で書く（既存の文体に合わせる）。

## コマンド

```powershell
uv sync --extra dev                                   # 依存のインストール（pytest / ruff は extra の dev）
uv run pytest                                         # テスト全体
uv run pytest tests/test_analysis.py::test_名前 -q     # 1 件だけ
uv run ruff check .                                   # lint（設定は pyproject.toml。--fix で自動修正）
uv run my-mcp-server                                  # MCP サーバ（stdio）
uv run my-mcp-notifier --report-now --hours 8         # 通知プロセスを 1 回だけ実行
uv run python -m cnc_collector --backend fake         # 収集ツール（ダミーデータ。127.0.0.1:8800）
uv run --extra eval python -m evals.tool_selection --dry-run   # ツール選択の自動評価（--dry-run を外すと Claude API を呼ぶ。課金）
uv run mcp dev src/server.py                          # MCP Inspector（画面。Node.js が必要）
# 画面なしでツールを確認する（--method tools/call --tool-name cnc_read_status で呼び出しも可）
npx -y @modelcontextprotocol/inspector --cli uv --directory C:/work/MCP run --no-sync my-mcp-server --method tools/list
uv export --no-hashes --no-emit-project -o requirements.txt   # 依存を変えたら requirements.txt も更新
```

- この MCP サーバを Claude Code / VS Code が起動している間は `.venv\Scripts\my-mcp-server.exe` がロックされ、
  `uv sync` や（pyproject.toml の変更後の）`uv run` が `os error 32` で失敗する。
  その間は `uv run --no-sync pytest` を使い、同期はサーバを止めてから行う。
- MCP サーバのコードを変えたら、クライアント側でサーバを再起動しないと反映されない。

## 全体の構成（3 つのプロセス）

```
MCP クライアント ─stdio / streamable-http─> MCP サーバ（src/, 64bit Python）
                                              │ HTTP 127.0.0.1:8800（cnc/collector.py の HttpCollector）
通知プロセス（src/notifier.py, 常駐）───────────┤
                                              ▼
                          収集ツール（cnc_collector/, 32bit Python）── FOCAS2 (Fwlib32.dll) ─> CNC
                                              └─ 履歴を SQLite に記録（data/cnc_history.db）
```

- **cnc_collector/** は別プログラム。Fwlib32.dll が 32bit なので 32bit Python で動かし、**標準ライブラリだけ**を使う
  （`src/` を import しない・外部パッケージを追加しない）。そのため `FakeBackend` と `src/cnc/collector.py` の
  `FakeCollector` のように似たコードが両側にあるのは意図どおり。
  HTTPServer は**シングルスレッド**で、FOCAS のハンドルも履歴の記録（`service_actions`）も同じスレッドで扱う。
- **focas.py は実機・CNC GUIDE で未確認**（README の「実機・CNC GUIDE での確認項目」）。動作確認済みとして扱わない。
  FOCAS の関数を足したら、構造体の大きさのテスト（tests/test_operation.py）と README の確認項目にも足す。
  機種・オプションで読めないことがある値は、全体をエラーにせず null と `unavailable` で返す（`FocasBackend._optional`）。
- **複数の機械**: 収集ツールは機械ごとに 1 プロセス（ポートと履歴 DB を分ける）。MCP サーバと通知プロセスは
  `CNC_MACHINES`（機械名=URL）から機械名 → `CncCollector` を作り（`create_collectors`）、ツールは `machine` 引数で選ぶ
  （`runtime.get_collector`。1 台だけで名前がなければ機械名は空で、省略できる）。結果と報告文の見出しに機械名を入れる。
  通知プロセスは機械ごとの `Notifier` を `run_round()` で回し、送れなかった送り先の記録（failed_sinks）を共有する。
- **src/cnc/** が処理の本体（LLM を使わず決まった手順で集計する）。MCP ツールと通知プロセスの両方から呼ぶ。
  - `collector.py`: `CncCollector` プロトコル。ツールや分析はこれだけに依存する。`HttpCollector` は収集ツールの
    エラーコードを `ERROR_HINTS`（ユーザーに伝える「次にすること」）付きの `CncError` にする
  - `analysis.py`（自動調査・引き継ぎ/日報）、`trends.py`（繰り返し・傾向）、`training.py`（新人向け説明・クイズ）
  - `reference.py`: data/*.csv（アラーム解説・PMC 信号名・アラーム種別）。UTF-8 / Shift_JIS 両対応、更新時刻を見て再読込
  - `models.py`: 結果の pydantic モデル。MCP ツールの戻り値（structuredContent）にそのまま使う
- **src/tools/** は薄いラッパ。`runtime.run_cnc()` で収集処理を呼び、`CncError` を `ToolError` に変換する。
  モジュールごとの `*_TOOLS`（`ToolSpec`）を `src/tools/__init__.py` の `ALL_TOOLS` で登録する（すべて読み取り専用の注釈）。

## 守ること（複数ファイルにまたがる約束）

- **読み取り専用**。CNC への書き込み（PMC・パラメータ・運転操作・アラーム解除など）を行うコードは追加しない。
- **時刻**: 履歴 DB には UTC で保存し、収集ツールの API はローカル時刻（オフセット付き ISO 8601）で返す。
  `src/` 側では `common.parse_ts()` で datetime に戻して比べる（文字列のまま比較しない）。aware な datetime を使う。
- **CNC を読めなかった時間**: 発生中のアラームは最後に読めた時刻で区切り（`interrupted`）、再び読めたときに出ていれば
  続き（`continued`）として記録する。続きは発生回数に数えず、読めなかった時間は発生時間に含めない
  （`analysis.event_chain()` で元の発生までさかのぼる）。回数は履歴 API の件数上限に左右されないよう
  `/history/alarm_counts`（SQL で集計）を使う。
- **アラームの同一性**は (コード, 軸) で判定する（`Alarm.key`）。通知の再通知抑制もこの単位。
- **結果の書き方**: `findings` / `highlights` にはデータから言える事実（回数・時間・状態）だけを書き、原因を推測しない。
  回答時の補足は `notes` に入れる。`source == "fake"` なら `NOTE_FAKE` を入れ、報告文にもダミーであることを書く。
  解説（guide）がないアラームは `NOTE_NO_GUIDE`。
- **stdout に出力しない**（stdio トランスポートでは通信路になる）。`print()` ではなく `src.utils.logger.get_logger()`。
- 常駐するもの（通知プロセスの `tick()`、収集ツールの `service_actions()`）は、想定外の例外でも止まらないようにし、
  同じエラーのトレースバックは 1 回だけログに出す、という既存のパターンに合わせる。

## ツールを追加・変更するとき

1. 関数名がツール名になる。`cnc_` で始める。
2. docstring に「使う場面」「返す内容」「使わない場面」を書く（LLM がツールを選ぶ唯一の手がかり。`tests/test_tools.py` が確認する）。
3. `src/server.py` の `INSTRUCTIONS`（ツールの使い分け・できないこと）にも書く（すべてのツールが載っているかをテストが確認する）。
4. 必要なら `src/prompts.py` の調査手順と `docs/tool_selection_eval.md` の評価用の質問も更新する
   （質問と採点基準は `evals/cases.py` にも同じ番号である。`tests/test_eval.py` が 64 問そろっているかを確認する）。

## テスト

- `tests/conftest.py` の autouse fixture が参照データを空にする（data/*.csv の内容に左右されない）。
  CSV が必要なテストは `reference_files` fixture で書く。
- 収集ツールを実際に起動するテストは `collector_service` / `collector_with_history`（FakeBackend・空きポート・
  メモリ上の SQLite。`server.record_once()` で 1 回記録する）を使う。
- MCP 側だけのテストは `src.tools.runtime.set_collector(FakeCollector())` で収集処理を差し替える。
  複数の機械は `set_collectors({"1号機": FakeCollector("1号機"), ...})`。終わったら `set_collector(None)` で戻す。
- 時刻に依存する処理（調査・日報・傾向・通知）は `now=` / `clock=` を渡して固定する。
