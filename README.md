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
│   ├── prompts.py       # 調査手順の Prompt
│   ├── notifier.py      # 通知プロセス（アラーム発生時の自動調査・引き継ぎ/日報の定時送信・監視停止の通知）
│   ├── http_auth.py     # streamable-http で動かすときの Bearer トークン認証
│   ├── tools/
│   │   ├── __init__.py  # register_tools()（ALL_TOOLS を、表示名・読み取り専用の注釈を付けて登録）
│   │   ├── runtime.py   # 収集処理の呼び出し・エラー変換（ツールではない）
│   │   ├── cnc.py       # 現在の値・履歴・PMC 信号名の参照（cnc_read_* / cnc_find_pmc_signal）
│   │   ├── summary.py   # 自動調査・引き継ぎ/日報・傾向（cnc_investigate_alarms / cnc_shift_report / cnc_detect_trends）
│   │   └── education.py # 新人の教育（cnc_explain_alarm / cnc_training_quiz）
│   ├── cnc/             # 収集ツールとの接続部（HttpCollector / FakeCollector）、参照データ（CSV）、
│   │                    # 自動調査・引き継ぎ/日報（analysis.py）、傾向の検出（trends.py）、新人の教育（training.py）、
│   │                    # 時刻の扱いと共通の定数（common.py）
│   └── utils/
│       └── logger.py    # ロギング設定（stderr 出力）
├── cnc_collector/       # CNC データ収集ツール（別プロセス・32bit Python。履歴の SQLite 記録も担当）
├── data/                # アラーム解説・PMC 信号名の CSV、履歴 DB（DB は Git 管理外）
├── docs/
│   └── tool_selection_eval.md  # ツール選択の評価用 質問リスト
├── evals/               # ツール選択の自動評価（Claude API。質問と採点基準は cases.py）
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
| `cnc_list_machines` | CNC 機械の一覧と様子 | 登録されているすべての機械の、読めるか・アラーム・運転状態・主軸の様子（機械ごとに並行して読む） |
| `cnc_read_status` | CNC 状態まとめ | 運転状態・アラーム・主軸回転数をまとめて返す（要約文付き） |
| `cnc_read_operation` | CNC 運転状態読み取り | 運転モード・運転状態（自動運転中 / 一時停止 / 停止）・非常停止・プログラム番号・実際の送り速度・主軸負荷 |
| `cnc_read_positions` | CNC 現在位置読み取り | 各軸の絶対・機械・相対座標と残移動量 |
| `cnc_read_alarms` | CNC アラーム読み取り | 現在発生中のアラーム一覧（解説付き） |
| `cnc_read_spindle_speed` | CNC 主軸回転数読み取り | 各主軸の実回転数 [min^-1] |
| `cnc_read_pmc` | CNC PMC 読み取り | PMC アドレスの値と信号名・ON/OFF（例: `address="R100", count=2, data_type="word"`） |
| `cnc_find_pmc_signal` | PMC 信号名検索 | 信号名・説明からアドレスを探す（CNC にはアクセスしない） |
| `cnc_read_alarm_history` | CNC アラーム履歴 | 過去のアラームの発生・解除（解説付き） |
| `cnc_read_spindle_history` | CNC 主軸回転数履歴 | 過去の回転数の統計（最小・最大・平均）と最近の記録 |
| `cnc_investigate_alarms` | CNC アラーム自動調査 | 解説・発生回数（24 時間 / 7 日）・前回の発生・関連 PMC 信号・主軸の様子をまとめ、報告文も返す |
| `cnc_shift_report` | CNC 引き継ぎ・日報 | 直近 N 時間のアラーム回数・発生時間、主軸の回転割合を集計し、引き継ぎ事項と本文（Markdown）を返す。過去 7 日間と比べた傾向も入る |
| `cnc_detect_trends` | CNC 繰り返し・傾向の検出 | 直近 N 時間（既定 24）を過去 7 日間と比べ、アラームの増加・新規・繰り返し・減少と、主軸の回転割合・回転数の変化を返す |
| `cnc_explain_alarm` | アラームの新人向け説明 | 種別の説明・内容・原因・確認手順・対処・安全上の注意・連絡する条件をまとめる（CNC にはアクセスしない） |
| `cnc_training_quiz` | アラームのクイズ | `alarm_guide.csv` から原因・対処を問う選択式の問題を作る。この機械で最近よく出たアラームを優先する |

結果の `source` が `fake` の場合はダミーデータです。
結果の `notes` には、回答時にユーザーへ伝えるべき補足（ダミーデータである、アラームがない など）が入ります。
CNC を読むツールには `machine` 引数（機械名）があります。機械が 1 台だけなら省略できます（下記「複数の機械」）。

`cnc_read_operation` の項目のうち、プログラム番号・送り速度・主軸負荷は、機種やオプションによって読めないことがあります。
その場合は `null` になり、`unavailable` に項目名が入ります（運転状態そのものが読めなければエラー）。
オーバライド・送りの指令値（F コード）・プログラムの中身は読めません。運転状態と位置の履歴は記録していません。

### 複数の機械

収集ツールを機械ごとに 1 つ起動し（ポートと履歴 DB を分ける）、MCP サーバと通知プロセスの `.env` の
`CNC_MACHINES` に「機械名=収集ツールの URL」を並べます。`CNC_MACHINES` が空なら、今までどおり `COLLECTOR_URL` の 1 台だけを見ます。

```powershell
# 1号機・2号機の収集ツール（32bit Python。CNC の IP・ポート・履歴 DB を分ける）
uv run --no-project --python cpython-3.12-windows-x86 python -m cnc_collector --backend focas --dll C:\FOCAS2\Fwlib32.dll `
    --cnc-host 192.168.0.11 --port 8800 --db C:\work\MCP\data\cnc_history_1.db
uv run --no-project --python cpython-3.12-windows-x86 python -m cnc_collector --backend focas --dll C:\FOCAS2\Fwlib32.dll `
    --cnc-host 192.168.0.12 --port 8801 --db C:\work\MCP\data\cnc_history_2.db
```

```ini
# .env
CNC_MACHINES=1号機=http://127.0.0.1:8800,2号機=http://127.0.0.1:8801
```

- 機械名は、全角・半角や大文字・小文字の違いを区別しません（「１号機」でも「1号機」になります）。
- 機械が複数あるとき、CNC を読むツールは `machine` の指定が必要です。省略するとエラーになり、登録されている機械名と
  `cnc_list_machines` の案内を返します。サーバの案内（instructions）にも機械名の一覧が入ります。
- `cnc_training_quiz` は `machine` を省略すると、すべての機械の発生回数を合わせて出題します。
- 通知プロセスは機械ごとに監視します。件名に機械名が入り（例: `アラーム発生 1号機: PS0010 …`）、保存するファイル名・
  状態ファイル（`notifier_state_1号機.json`）も機械ごとに分かれます。`--machine 1号機` で 1 台だけを対象にできます。
- 送り先が止まっているときは、1 回の確認の中で失敗した送り先にはほかの機械の通知を送らず、次の確認で再送します
  （タイムアウトを待つのは、1 回の確認につき送り先ごとに最大 1 回）。
- PMC 信号名表（`pmc_signals.csv`）とアラーム解説は、すべての機械で共通です（ラダーが機械ごとに違う場合は今後の課題）。

### 調査手順の Prompt

Copilot Chat では `/` から選べます。

| Prompt | 表示名 | 手順 |
|---|---|---|
| `check_machine_status` | 機械の状態確認 | `cnc_read_status` → 要約 |
| `investigate_alarms` | アラームの原因調査 | `cnc_investigate_alarms` → アラームごとにまとめ |
| `check_pmc_signal` | PMC 信号の状態確認 | `cnc_find_pmc_signal` → `cnc_read_pmc` → ON/OFF |
| `make_shift_report` | 引き継ぎ・日報の作成 | `cnc_shift_report` → 引き継ぎ事項 |
| `check_trends` | 傾向の確認 | `cnc_detect_trends` → 増えている・新しいアラームは `cnc_explain_alarm` で補足 |
| `training_quiz` | 新人向けアラームクイズ | `cnc_training_quiz` → 1 問ずつ出題し、回答を聞いてから正誤と解説 |

### アラーム解説・PMC 信号名（CSV）

| ファイル | 列 | 内容 |
|---|---|---|
| `data/alarm_guide.csv` | `code,title,cause,action,signals,steps,caution,escalate` | アラームコード（例: PS0010）ごとの内容・原因・対処。`signals` 以降は省略可（下表） |
| `data/alarm_types.csv` | `type,name,description` | アラーム種別（PS, SV など）の説明。新人向けの説明に使う |
| `data/pmc_signals.csv` | `address,bit,name,comment` | PMC アドレス（例: X8）とビット（0〜7。空欄ならアドレス全体）ごとの信号名・説明 |

`alarm_guide.csv` の省略できる列:

| 列 | 内容 | 使われるところ |
|---|---|---|
| `signals` | 状態を確認する PMC 信号（`X8.4` や信号名を `;` 区切り） | 自動調査 |
| `steps` | 現場での確認手順（`;` 区切り。順番どおり） | 自動調査・新人向け説明 |
| `caution` | 安全上の注意・やってはいけないこと | 自動調査・新人向け説明 |
| `escalate` | 自分で対応せず連絡する条件と連絡先 | 自動調査・新人向け説明（未登録なら「判断に迷ったら連絡」の一般的な案内） |

- 入っている行は**記入例**です（【記入例・要確認】と書いてあります）。機械のマニュアルやラダーのシンボル表を見て、正しい内容に書き換えてください。
- Excel で編集してかまいません。UTF-8 と Shift_JIS（Excel の「CSV（コンマ区切り）」）のどちらでも読めます。
- 保存すると次の呼び出しから反映されます（サーバの再起動は不要）。不正な行は読み飛ばし、ログに出します。
- 場所は `.env` の `ALARM_GUIDE_PATH` / `PMC_SIGNALS_PATH` / `ALARM_TYPES_PATH` で変えられます。
- 新人向けの説明とクイズは、CSV に書かれた内容だけを使います。教材として使う前に、記入例を正しい内容に書き換えてください。

### 繰り返しと傾向の判定

直近の期間（既定 24 時間）を、その前の基準期間（既定 7 日間）と比べます。基準期間の回数は、直近の期間と同じ長さあたりの平均にならします。

| 傾向 | 条件 |
|---|---|
| 増加 | 直近 3 回以上、かつ基準期間の平均の 2 倍以上 |
| 新規 | 基準期間には出ておらず、直近に出た |
| 繰り返し | 直近 3 回以上（増加ではない） |
| 減少 | 基準期間に平均 1 回以上出ていたが、直近は 0 回 |
| 主軸 | 回転中の割合が 20 ポイント以上、回転中の平均回転数が 20% 以上変わった、最大回転数が基準期間の最大の 1.1 倍を超えた（記録が直近・基準とも 30 件以上のとき） |

- 基準期間の記録がない（記録を始めたばかり）ときは「繰り返し」だけを判定します。
- 判定は気づくきっかけで、故障の予兆と断定するものではありません。

### 履歴（SQLite）

収集ツールが一定間隔（既定 10 秒）でアラームと主軸回転数を読み、`data/cnc_history.db` に記録します。

- アラームは発生と解除を 1 行で記録します。記録間隔より短いアラームは残らないことがあります。
- CNC を読めない間（電源断・通信断・収集ツールの停止）は、アラームが続いているか分かりません。そのため、発生中のアラームは最後に読めた時刻で区切ります（`interrupted`）。読めるようになってもまだ出ていれば、新しい発生ではなく続き（`continued`）として記録します。読めなかった時間は発生時間に入らず、発生回数も増えません。
- 時刻は UTC で保存し、API ではこの PC のローカル時刻で返します。夏時間やタイムゾーンを変えても、時刻の順序は崩れません。以前の版（ローカル時刻で保存）の DB は、開いたときに 1 回だけ変換します。
- 既定で 30 日を過ぎたデータを削除します（発生中のアラームは消しません）。
- DB ファイルは `.gitignore` で除外しています。

### 通知プロセス（アラームの自動調査・引き継ぎ/日報）

MCP サーバは質問されたときにしか動かないため、自動で知らせる部分は別プロセス `my-mcp-notifier` にしています。
収集ツールを一定間隔（`NOTIFY_POLL_INTERVAL`、既定 10 秒）で確認し、次のものを送ります。

- **新しいアラームが出たとき**: 自動調査の報告文。内容は `cnc_investigate_alarms` と同じで、解説、直近 24 時間 / 7 日の発生回数、前回の発生、`signals` 列の PMC 信号の ON / OFF、主軸の様子です。
  起動時にすでに出ていたアラームは通知しません（`--notify-existing` で通知します）。同じアラーム（コードと軸が同じもの）は `NOTIFY_COOLDOWN`（既定 300 秒）の間、再通知しません。別の軸で出たものは通知します。
- **`NOTIFY_REPORT_TIMES` の時刻**: 前の時刻からの引き継ぎ・日報（過去 7 日間と比べた傾向を含む）。たとえば `08:00,20:00` なら、08:00 に 20:00 からの 12 時間分を送ります。時刻が 1 つなら 24 時間分です。
- **監視の停止・再開**: 収集ツールまたは CNC を `NOTIFY_DOWN_AFTER`（既定 300 秒、0 で無効）続けて読めなければ「監視停止」、読めるようになったら「監視再開」を送ります。「通知が来ない＝異常なし」と誤解されないようにするためです。通知プロセス自体が止まった場合は知らせられないので、Windows サービスの回復設定などで再起動してください。

想定外のエラーが出ても常駐は止まりません（ログに残して次の確認で再試行します）。
自動調査に失敗した場合も、アラームのコードとメッセージだけは通知します。

送り先は次の 2 つです（両方使えます）。

| 送り先 | 設定 | 内容 |
|---|---|---|
| ファイル | `NOTIFY_DIR`（既定 `data/reports`、空で無効） | `20261212_101500_alarm_PS0010.md` のような Markdown を保存 |
| Webhook | `NOTIFY_WEBHOOK_URL`、`NOTIFY_WEBHOOK_FORMAT` | `text` = `{"text": 本文}`（Slack の Incoming Webhook など）/ `teams` = Adaptive Card（Teams の「Webhook 要求を受信したとき」ワークフロー） |

#### 送れなかった通知と、逃した定時

- **送信に失敗したら再送します。** Webhook に届かないときなどは、次の確認のときに送り直します
  （間隔は 60 秒・120 秒・180 秒…と伸ばし、初回を含めて最大 5 回）。送り先が止まっている間も、
  1 回の確認で待つのは送り先ごとに 1 回だけなので、アラームの検知は遅れません。
- **それでも送れなければ `NOTIFY_DIR/failed/` に保存します**（既定 `data/reports/failed/`）。ログには ERROR が出ます。
  通知プロセスを止めたときに残っていた再送待ちも、ここに保存します。
  **保全担当は、`failed` フォルダにファイルが増えていないかを定期的に確認してください。**
  ファイルの先頭に、送り先・理由・最後のエラーが書かれています。`NOTIFY_DIR` を空にしているとファイルには残らず、ログだけになります。
- **逃した定時の日報は、起動後にまとめて送ります。** 日報を最後に送った時刻を `NOTIFY_STATE_PATH`
  （既定 `data/notifier_state.json`、空で無効）に残しています。通知プロセスが止まっていて定時を逃したときは、
  起動後すぐに、前回送ってから今までの分（最大 7 日）を送ります。
- **遅れて送った日報には `[遅れて送信]` と付きます。** 通知プロセスが止まっていたときと、定時に収集ツールから読めず
  10 分以上遅れたときです。本文の先頭に、本来の定時と遅れた理由が書かれます。
- `--report-now` / `--investigate-now`（1 回だけの実行）は再送しません。送れなかったものは `failed/` に保存して、
  終了コード 1 で終わります。タスク スケジューラで動かすときは、失敗時の再実行を設定してください。

調査と集計は LLM を使わず、収集データと CSV だけで決まった手順で作ります。
そのため Webhook を設定しなければ、データは PC の外に出ません。
報告文には、データから分かること（回数・時間・状態）だけを書き、原因の推測は書きません。

```powershell
uv run my-mcp-notifier                         # 常駐（収集ツールを先に起動しておく）
uv run my-mcp-notifier --report-now --hours 8  # 引き継ぎ・日報を 1 回作って送り、終了（タスク スケジューラ向け）
uv run my-mcp-notifier --investigate-now       # 発生中のアラームを 1 回調査して送り、終了
```

引き継ぎ・日報には収集ツールの履歴（`--db`）が必要です。
主軸の「回転中の割合」は、収集ツールが CNC を読めた時間（記録がある時間）の中での割合です。

### 収集ツールの起動

```powershell
# 32bit Python を用意（初回のみ）
uv python install cpython-3.12-windows-x86

# CNC GUIDE から取得
uv run --no-project --python cpython-3.12-windows-x86 python -m cnc_collector `
    --backend focas --dll C:\FOCAS2\Fwlib32.dll --cnc-host 127.0.0.1 --cnc-port 8193

# CNC なしで動作確認（ダミーデータ。64bit Python でも可）
uv run python -m cnc_collector --backend fake

# 履歴の記録間隔・保存日数・DB の場所を変える / 履歴を無効にする
uv run python -m cnc_collector --backend fake --record-interval 1 --retention-days 7 --db C:\data\cnc.db
uv run python -m cnc_collector --backend fake --db ""
```

CNC に接続できないときは、5 秒から倍々で最大 30 秒まで待ってから再接続します。待っている間は、接続を試さずにすぐエラー（`EW_SOCKET`）を返します。
これは、CNC の電源が切れている間に接続のタイムアウト待ちで収集ツールがふさがり、MCP サーバの要求がタイムアウトするのを防ぐためです。

使用中の接続で通信エラー（`EW_SOCKET` / `EW_HANDLE`）が出たときは、そのハンドルを `cnc_freelibhndl` で解放してから捨てます。
エラーがすぐに返ってきたとき（1 秒未満）だけ、その場で再接続して 1 回読み直します。タイムアウトまで待ってから失敗したときは
すぐにエラーを返し、次の要求で接続し直します（1 回の要求にかかるのは最悪でも `CNC_TIMEOUT` + 1 秒ほど）。

#### 実機・CNC GUIDE での確認項目（未実施）

FOCAS2 の部分（`cnc_collector/focas.py`）は、まだ実際の CNC GUIDE / 実機で確認していません。本番で使う前に、次の項目を確認して結果を残してください。

| # | 確認すること | 見るところ |
|---|---|---|
| 1 | アラームの読み取り（複数件・軸のあるもの・メッセージの文字化け） | `/alarms` と CNC の画面が一致する |
| 2 | 主軸名と実回転数（主軸が 2 つ以上の機械を含む） | `/spindles` と CNC の画面が一致する |
| 3 | PMC の byte / word / long（X・Y・R・D）。範囲外のアドレスは `EW_NUMBER` | `/pmc` とラダーの画面が一致する |
| 4 | CNC GUIDE の停止・LAN ケーブルを抜く → 戻す。を 20 回以上繰り返したあとも接続できる | 通信エラーのあとの `cnc_freelibhndl` がすぐ返り、ハンドルが残らない |
| 5 | 切断中の 1 回の要求にかかる時間が `COLLECTOR_TIMEOUT` より短い | MCP 側がタイムアウトせず、`EW_SOCKET` の案内が出る |
| 6 | 運転モード・運転状態・非常停止（`cnc_statinfo`）。MEM / MDI / EDIT / JOG、起動・一時停止・停止・リセット、非常停止ボタン | `/operation` の mode・run・emergency と CNC の画面の表示が一致する（`ODBST` は 30i 系の定義） |
| 7 | プログラム番号（`cnc_rdprgnum`）。4 桁と 8 桁の O 番号、サブプログラム実行中 | `/operation` の program_number・main_program_number が画面と一致する（`ODBPRO` を long で定義。機種によっては short） |
| 8 | 送り速度（`cnc_actf`）と主軸負荷（`cnc_rdspmeter`）。主軸が 2 つ以上の機械、負荷メータのない機種 | 画面の送り・負荷メータと一致する。読めない機種では `unavailable` に入り、全体はエラーにならない |
| 9 | 位置（`cnc_rdposition`）。直線軸・回転軸、インチ設定、軸名の添字 | `/positions` の絶対・機械・相対座標と残移動量、単位が画面と一致する |

`fwlibe1.dll` など Fwlib32.dll が使う DLL は、Fwlib32.dll と同じフォルダに置いてください。
FOCAS2 の DLL は FANUC の配布物なのでリポジトリには含めません（`.gitignore` で除外）。

### HTTP API（収集ツール）

| パス | 内容 |
|---|---|
| `GET /health` | 稼働確認 |
| `GET /alarms` | 現在のアラーム |
| `GET /spindles` | 主軸の実回転数 |
| `GET /pmc?type=R&start=100&data_type=byte&count=1` | PMC の値 |
| `GET /operation` | 運転モード・運転状態・非常停止・プログラム番号・送り速度・主軸負荷（読めない項目は `null` と `unavailable`） |
| `GET /positions` | 各軸の絶対・機械・相対座標と残移動量 |
| `GET /history/alarms?since=<ISO8601>&limit=50` | アラームの発生・解除の履歴 |
| `GET /history/alarm_counts?since=<ISO8601>&until=<ISO8601>` | アラームのコードごとの発生回数（SQL で数えるので件数の上限なし。`until` は省略可） |
| `GET /history/spindles?since=<ISO8601>&until=<ISO8601>&name=S1&limit=120` | 主軸回転数の統計と最近の記録（`until` は省略可） |

エラー時は `{"error": {"code": "...", "message": "..."}}`（400 入力エラー / 401 認証エラー / 404 不明なパス / 502 CNC 読み取りエラー / 503 履歴が無効 / 500 想定外）。

### 認証（工場のネットワークに出すとき）

既定では、収集ツールも MCP サーバもこの PC の中（127.0.0.1）でしか待ち受けないので、認証は不要です。
ほかの PC からつなぐ構成にするときは、トークンを設定してください。ローカル以外で待ち受けるのにトークンがない場合は、起動しません。

| 対象 | 待ち受け | トークン | クライアント側 |
|---|---|---|---|
| 収集ツール | `--host` / `COLLECTOR_HOST` | `--token` / `COLLECTOR_TOKEN` | MCP サーバ・通知プロセスの `.env` に同じ `COLLECTOR_TOKEN` |
| MCP サーバ（`MCP_TRANSPORT=streamable-http`） | `MCP_HTTP_HOST` / `MCP_HTTP_PORT`（既定 127.0.0.1:8000） | `MCP_AUTH_TOKEN` | `Authorization: Bearer <トークン>` ヘッダー（VS Code なら `.vscode/mcp.json` の `headers`） |

- トークンは推測されにくい長い文字列にしてください（例: `python -c "import secrets; print(secrets.token_urlsafe(32))"`）。
- 通信は暗号化されません（HTTP）。社外のネットワークを通す場合は、VPN やリバースプロキシで HTTPS にしてください。

### 設定

MCP サーバ側（`.env`）: `CNC_COLLECTOR`（`http` / `fake`）、`CNC_MACHINES`、`COLLECTOR_URL`、`COLLECTOR_TIMEOUT`、`COLLECTOR_TOKEN`、`ALARM_GUIDE_PATH`、`PMC_SIGNALS_PATH`、`ALARM_TYPES_PATH`、`MCP_HTTP_HOST`、`MCP_HTTP_PORT`、`MCP_AUTH_TOKEN`
通知プロセス（`.env`）: `NOTIFY_POLL_INTERVAL`、`NOTIFY_COOLDOWN`、`NOTIFY_DOWN_AFTER`、`NOTIFY_DIR`、`NOTIFY_WEBHOOK_URL`、`NOTIFY_WEBHOOK_FORMAT`、`NOTIFY_REPORT_TIMES`、`NOTIFY_STATE_PATH`
収集ツール側（環境変数またはオプション）: `COLLECTOR_HOST`、`COLLECTOR_TOKEN`、`COLLECTOR_PORT`、`COLLECTOR_BACKEND`、`FOCAS_DLL_PATH`、`CNC_HOST`、`CNC_PORT`、`CNC_TIMEOUT`、`COLLECTOR_DB`、`COLLECTOR_RECORD_INTERVAL`、`COLLECTOR_RETENTION_DAYS`

## ツールの追加

1. 用途に合うモジュール（`src/tools/cnc.py` / `summary.py` / `education.py`、または新しいモジュール）に関数を書く。ツール名は関数名になるので `cnc_` で始める。収集処理は `runtime.run_cnc()` で呼ぶ
2. `ToolSpec(関数, "表示名")` をそのモジュールの `*_TOOLS` に加える（新しいモジュールなら `src/tools/__init__.py` の `ALL_TOOLS` にも加える）
3. `src/server.py` の `INSTRUCTIONS`（ツールの使い分け・できないこと）を更新する
4. 必要なら `src/prompts.py` の調査手順と、`docs/tool_selection_eval.md` の評価用の質問（`evals/cases.py` も）を更新する
5. ツール選択の自動評価で、期待どおりのツールが選ばれるか確かめる（下記）

型ヒントと docstring から入力スキーマと説明文が自動生成されます。
説明文と引数の `description` は、Copilot などがツールを選ぶ唯一の手がかりです。
「使う場面」「返す内容」「使わない場面」を必ず書いてください（`tests/test_tools.py` で確認しています）。

## ツール選択の自動評価

`docs/tool_selection_eval.md` の質問を Claude API に送り、期待どおりのツールが呼ばれたかを ○ / △ / × で採点します。
ツールの説明文と `INSTRUCTIONS` は MCP サーバと同じものを渡し、呼ばれたツールはダミーデータで実行します（CNC・収集ツールは不要）。
**Claude API の料金がかかります**（全問 1 回で、問い合わせはおよそ 100〜150 回）。

```powershell
ant auth login                                                   # または環境変数 ANTHROPIC_API_KEY
uv run --extra eval python -m evals.tool_selection --dry-run      # API を呼ばずに質問を確認
uv run --extra eval python -m evals.tool_selection --only 11-18 --repeat 3
uv run --extra eval python -m evals.tool_selection                # 全問（結果は data/eval/ に .md と .json）
```

- 質問と採点基準は `evals/cases.py`（質問リストと同じ番号）。Prompt の選択など手で確かめる項目は含みません
- 実際のクライアント（Copilot など）とはモデルも呼び方も違うため、目安として使い、最後は質問リストで手で確かめてください
- MCP サーバの起動中で .venv がロックされているときは `uv run --no-sync --with anthropic python -m evals.tool_selection`

## 依存関係の追加

```powershell
uv add httpx
uv export --no-hashes --no-emit-project -o requirements.txt   # requirements.txt を更新
```

> **注意:** stdio トランスポートでは stdout が通信路になるため、`print()` は使わず `src.utils.logger.get_logger()` を使ってください（stderr に出力されます）。
