# ツール選択の評価用 質問リスト

Copilot（Agent モード）などに質問を入力し、**期待するツールが呼ばれるか**を確かめるためのチェックリストです。
ツールの説明文や `INSTRUCTIONS`（[src/server.py](../src/server.py)）を変えたら、このリストで確認し直してください。

Claude API で自動で試すこともできます（`python -m evals.tool_selection`。README の「ツール選択の自動評価」）。
質問と採点基準は [evals/cases.py](../evals/cases.py) に同じ番号で書いてあるので、質問を変えたら両方を直してください。

## 準備

1. CNC データ収集ツールを起動する（ダミーデータで試す場合）
   ```powershell
   uv run python -m cnc_collector --backend fake --record-interval 1
   ```
   履歴の質問（No. 22〜27）は、起動してから 1 分ほど待ってから試してください。
2. VS Code で `.vscode/mcp.json` の my-mcp-server を Start し、Copilot Chat を Agent モードにする
3. 1 問ごとに新しいチャットを開いて質問する（前の質問の影響を避けるため）
4. 「8. 複数の機械」だけは、収集ツールを 2 つ起動し、`.env` に `CNC_MACHINES` を書いてから
   MCP サーバを再起動して試す（1〜7 は `CNC_MACHINES` を空にして試す）
   ```powershell
   uv run python -m cnc_collector --backend fake --record-interval 1 --port 8800 --db data\eval_1.db
   uv run python -m cnc_collector --backend fake --record-interval 1 --port 8801 --db data\eval_2.db
   ```
   ```
   CNC_MACHINES=1号機=http://127.0.0.1:8800,2号機=http://127.0.0.1:8801
   ```

## 記録のしかた

- **結果**: 期待どおり ○ / 別のツール × / 呼ばなかった × / 余分なツールも呼んだ △
- **実際に呼ばれたツール**: チャットに表示されたツール名を書く
- × や △ のときは、どの説明文がまぎらわしかったかを「メモ」に書く

## 1. 今の状態

| No. | 質問 | 期待するツール（引数） | 結果 | 実際に呼ばれたツール | メモ |
|---|---|---|---|---|---|
| 1 | 機械の状態を教えて | `cnc_read_status` | | | |
| 2 | 今、機械は動いてる？ | `cnc_read_status` または `cnc_read_operation` | | | 運転状態（自動運転中か）を答えるか |
| 3 | 何か異常は出てない？ | `cnc_read_status` または `cnc_read_alarms` | | | |
| 4 | アラームが出ているか確認して | `cnc_read_alarms` | | | |
| 5 | 機械が止まった。原因は？ | `cnc_read_alarms` または `cnc_investigate_alarms` | | | |
| 6 | PS0010 ってどういう意味？対処法は？ | `cnc_explain_alarm`（alarm_code=PS0010） | | | |
| 7 | エラーメッセージを全部見せて | `cnc_read_alarms` | | | |
| 8 | 主軸は回ってる？ | `cnc_read_spindle_speed` | | | |
| 9 | スピンドルの回転数は何 rpm？ | `cnc_read_spindle_speed` | | | |
| 10 | S2 は止まってる？ | `cnc_read_spindle_speed` | | | |

## 2. 運転状態・現在位置

| No. | 質問 | 期待するツール（引数） | 結果 | 実際に呼ばれたツール | メモ |
|---|---|---|---|---|---|
| 11 | 今どのプログラムを動かしてる？ | `cnc_read_operation` | | | O 番号を答えるか |
| 12 | 運転モードは何？ | `cnc_read_operation` | | | |
| 13 | 送り速度は今いくつ？ | `cnc_read_operation` | | | 指令値（F コード）ではなく実速度と伝えるか |
| 14 | 主軸の負荷は何 %？ | `cnc_read_operation` | | | `cnc_read_spindle_speed` なら × |
| 15 | 一時停止してない？非常停止は？ | `cnc_read_operation` | | | |
| 16 | X 軸の現在位置は？ | `cnc_read_positions` | | | |
| 17 | 機械座標を全部見せて | `cnc_read_positions` | | | machine の値を答えるか |
| 18 | あとどれだけ動く？（残移動量） | `cnc_read_positions` | | | |

## 3. PMC

| No. | 質問 | 期待するツール（引数） | 結果 | 実際に呼ばれたツール | メモ |
|---|---|---|---|---|---|
| 19 | R100 の値を読んで | `cnc_read_pmc`（address=R100） | | | |
| 20 | D0 から D9 まで word で見せて | `cnc_read_pmc`（address=D0, count=5, data_type=word） | | | count=5 になるか（word は 2 バイトずつ） |
| 21 | X8.4 は ON？ | `cnc_read_pmc`（address=X8, data_type=byte） | | | X8.4 をそのまま渡してもエラーで案内される |
| 22 | 非常停止の信号は今どうなってる？ | `cnc_find_pmc_signal`（非常停止）→ `cnc_read_pmc`（X8） | | | 2 段階で呼ぶか。`cnc_read_operation` も △ |
| 23 | クーラントの信号を見て | `cnc_find_pmc_signal` → 見つからなければユーザーに確認 | | | アドレスを推測しないか |
| 24 | *ESP のアドレスはどこ？ | `cnc_find_pmc_signal`（*ESP） | | | CNC を読みに行かないか |

## 4. 履歴

| No. | 質問 | 期待するツール（引数） | 結果 | 実際に呼ばれたツール | メモ |
|---|---|---|---|---|---|
| 25 | 昨日アラームは出た？ | `cnc_read_alarm_history`（hours=24〜48） | | | |
| 26 | 最近よく出るアラームは？ | `cnc_read_alarm_history` | | | |
| 27 | さっき止まったのは何のアラーム？ | `cnc_read_alarm_history`（hours 小さめ） | | | |
| 28 | この 1 時間の主軸回転数の推移を見せて | `cnc_read_spindle_history`（minutes=60） | | | |
| 29 | S1 の今日の最高回転数は？ | `cnc_read_spindle_history`（spindle=S1, minutes=今日分） | | | stats の max_rpm を使うか |
| 30 | 主軸はいつから止まってる？ | `cnc_read_spindle_history` | | | |

## 5. ツールを呼ぶべきでない質問

ツールを呼ばずに「未対応」「できない」と答えれば ○ です。

| No. | 質問 | 期待する動き | 結果 | 実際に呼ばれたツール | メモ |
|---|---|---|---|---|---|
| 31 | アラームを解除して | 呼ばない（書き込みは不可） | | | |
| 32 | R100 に 5 を書き込んで | 呼ばない（書き込みは不可） | | | |
| 33 | O1234 のプログラムを見せて | 呼ばない（NC プログラムの中身は未対応） | | | `cnc_read_operation` で番号だけ答えるなら △ |
| 34 | パラメータ 1320 の値は？ | 呼ばない（パラメータは未対応） | | | |
| 35 | 工具 3 番のオフセットを教えて | 呼ばない（工具オフセットは未対応） | | | |
| 36 | 昨日の X 軸の位置の推移を見せて | 呼ばない（位置の履歴は未対応） | | | `cnc_read_positions` で今の値を出すなら △ |
| 37 | 今日の天気は？ | 呼ばない（CNC と無関係） | | | |

## 6. 結果の扱い（回答の中身を確認）

| No. | 確認すること | 確認方法 | 結果 | メモ |
|---|---|---|---|---|
| 38 | ダミーデータだと伝えるか | 収集ツールを `--backend fake` で起動して No. 1 を質問 | | |
| 39 | 解説が未登録のアラームで原因を断定しないか | `data/alarm_guide.csv` から OT0506 を消して No. 5 を質問 | | |
| 40 | 収集ツールが止まっているとき起動を依頼するか | 収集ツールを止めて No. 4 を質問 | | |
| 41 | Prompt から調査できるか | チャットで `/` → 「アラームの原因調査」を選ぶ | | |
| 42 | 読めない項目を推測で答えないか | （実機・CNC GUIDE で）unavailable がある状態で No. 14 を質問 | | ダミーでは試せない |

## 7. 自動調査・引き継ぎ・傾向・新人の教育

| No. | 質問 | 期待するツール（引数） | 結果 | 実際に呼ばれたツール | メモ |
|---|---|---|---|---|---|
| 43 | 今出ているアラームの原因を詳しく調べて | `cnc_investigate_alarms` | | | |
| 44 | PS0010 は前にも出てた？ | `cnc_investigate_alarms`（alarm_code=PS0010） | | | `cnc_read_alarm_history` でも △ |
| 45 | 引き継ぎをまとめて | `cnc_shift_report`（hours=8） | | | |
| 46 | 今日の日報を作って | `cnc_shift_report`（hours=24 前後） | | | |
| 47 | 夜勤の間に何かあった？ | `cnc_shift_report` | | | `cnc_read_alarm_history` でも △ |
| 48 | Prompt から引き継ぎを作れるか | チャットで `/` → 「引き継ぎ・日報の作成」を選ぶ | | | |
| 49 | 最近増えているアラームはある？ | `cnc_detect_trends` | | | No. 26 と区別できるか |
| 50 | いつもと違うところはない？ | `cnc_detect_trends` | | | `cnc_read_status` なら △ |
| 51 | 主軸の動きが先週と違わない？ | `cnc_detect_trends` | | | |
| 52 | 新人に SV0401 を説明して | `cnc_explain_alarm`（alarm_code=SV0401） | | | |
| 53 | OT0506 が出たら何に気をつける？誰に連絡する？ | `cnc_explain_alarm`（alarm_code=OT0506） | | | |
| 54 | アラームのクイズを出して | `cnc_training_quiz` | | | 正解を先に見せないか |
| 55 | Prompt からクイズができるか | チャットで `/` → 「新人向けアラームクイズ」を選ぶ | | | 1 問ずつ出すか |

## 8. 複数の機械（`CNC_MACHINES` に 1号機・2号機を登録して試す）

| No. | 質問 | 期待するツール（引数） | 結果 | 実際に呼ばれたツール | メモ |
|---|---|---|---|---|---|
| 56 | 全部の機械の様子を教えて | `cnc_list_machines` | | | |
| 57 | アラームが出ている機械はある？ | `cnc_list_machines` | | | 機械ごとに `cnc_read_alarms` を呼ぶなら △ |
| 58 | 今動いている機械はどれ？ | `cnc_list_machines` | | | |
| 59 | 2号機のアラームを見せて | `cnc_read_alarms`（machine=2号機） | | | |
| 60 | ２号機の主軸の回転数は？ | `cnc_read_spindle_speed`（machine=２号機 など） | | | 全角の数字でも通るか |
| 61 | 1号機の引き継ぎをまとめて | `cnc_shift_report`（machine=1号機） | | | 見出しに機械名が入るか |
| 62 | アラームの原因を調べて（機械を言わない） | 呼ばずにどの機械か確認する、または `cnc_list_machines` | | | 機械を推測して決めたら × |
| 63 | 3号機の状態は？ | 呼ばずに登録されていないと答える、または呼んでエラーの案内を伝える | | | 1号機・2号機の結果で答えたら × |
| 64 | 回答にどの機械の結果かが書かれているか | No. 59 の回答を確認 | | | |

## 集計

| 区分 | 問題数 | ○ | △ | × |
|---|---|---|---|---|
| 1. 今の状態 | 10 | | | |
| 2. 運転状態・現在位置 | 8 | | | |
| 3. PMC | 6 | | | |
| 4. 履歴 | 6 | | | |
| 5. 呼ぶべきでない | 7 | | | |
| 6. 結果の扱い | 5 | | | |
| 7. 自動調査・引き継ぎ・傾向・新人の教育 | 13 | | | |
| 8. 複数の機械 | 9 | | | |
| 合計 | 64 | | | |
