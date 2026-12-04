# マイルストーンと実装の決めごと

> **状態: 確定（v1 の始め）**（2026-11-29）。Opus のサブエージェントのレビューの提案をもとに、最初のマイルストーン（M1）の範囲と、実装の前に決めることを定めた。M2 以降の範囲は、M1 が終わったときに見直す。

## 1. マイルストーン

| # | 内容 | 主な仕様書 | 終わりの条件 |
|---|---|---|---|
| **M1** | **組織版で `llmc ask` の単発の往復**（ファイルは書かない） | spec-runtime、spec-auth、spec-browser-driver、spec-security（マスキング）、spec-shell-integration | 組織の PC で `llmc ask "..."`、`git diff \| llmc ask`（cmd.exe）、`llmc ask -i x.py`、`--json` が動き、回答が stdout に出る。`llmc login`・`llmc doctor` が動く |
| M2 | 書式の解析と書き込み（`ask -o`、変換の方式 A）、ジャーナル、`llmc undo` | spec-file-protocol、spec-agent、spec-convert | 架空のファイルで、書き込み・拒否・`undo` が通る。**M1 は済（2026-11-29、組織の PC で確認）**。M2 の続きの依頼（spec-file-protocol 6.7）は、作り直しの依頼で代える（変換は出力が 1 つなので） |
| M3 | ループ（UC3） | spec-loop | PoC-7 と同じ 10 ラウンドが、本体で通る（`examples/loop-tune-config`）。範囲は 1.3。**済（2026-11-29、組織の PC で確認。最良はラウンド 8 の throughput 1650）** |
| M4 | 対話のセッションと TUI（UC1） | spec-tui | 組織の PC で、引数なしの `llmc` で、送る・止める・`@ファイル`・書き出し・`/undo`・`/resume` が通る（spec-tui 10 章）。**済（2026-11-30、組織の PC で確認。6 つとも通った。PR #5・#6）** |
| M5 | 変換の方式 C とレシピ、方式 B と添付 | spec-convert | 3 種類の依頼（spec-convert 13 章）が通る |
| M6 | 人が送信する方式（個人版） | spec-browser-driver 13 章 | 個人版で `ask` とループが通る |

### 1.1 M1 の範囲

- 起動と実行の形: ロック（`state\llmc.lock`、`EXIT_BUSY`）、自分用のジョブ（`KILL_ON_JOB_CLOSE`）、`exit_type` の修正、Ctrl+C の扱い（入力モードを変えて読む、停止ボタン）（spec-runtime）
- ブラウザ: 最小化した Edge の persistent context、`handle_*=False`、起動の引数はコードの中だけ（spec-security 6 章）
- ログイン: 状態の判定、サインインのボタンを自動で押す、`llmc login`（spec-auth）
- 送信と回答: `paste_text`（空行の代わりの行）、読み戻し、送信の確認、ターン ID での回答の特定、完了の判定（コピーのボタン、無ければ本文の安定）、コピーの HTML の横取り、区分への分割、Markdown（spec-browser-driver）
- マスキングのエンジン（spec-security 4.1〜4.5。`key`・`regex`・`literals`、範囲の和集合、一度伏せた値の再検出、DPAPI の対応表）。M1 では `ask` の送る側だけに使う
- 入出力: 対話の判定、stdin の復号と `W_STDIN_LOSSY`、stdout の文字コード、`--json`、終了コード（spec-shell-integration）
- 記録: run ディレクトリ（`runs\ask\<run ID>\`）、`state\sends.jsonl`、本文を書かないログ、`diag\`（DOM の断片にマスキング）
- `llmc doctor`: データの権限、Edge と Playwright、プロファイル、リモートデバッグのポートが無いこと
- `--dry-run`: 送る本文（マスキングの後）を示し、送らない

### 1.2 M1 でしないこと

- ファイルの書き込み（`-o`）、書式 llmc/1 の規則と解析（M2）
- 対話のセッション（M4）。M1 の `llmc` を引数なしで起動したら「M4 で作る」と示して `EXIT_USAGE`
- 添付、ダウンロード、人が送信する方式

### 1.3 M3 の範囲（ループ）

M2 は済（2026-11-29、PR #3）。M3 では spec-loop のうち、次を作る。

- `llmc loop run|validate|approve`。`run` の `--dry-run`・`--approve-exec`・`--skip-baseline`・`--max-rounds`・`--keep-raw`
- ループ定義の読み込みと検証（3 章）。知らない項目・版は読まない。`masking` は `default`・`<名前>`・`{add: [...]}`（`base` は書けない）。`chat.agent` は v1 では使わない（検証のエラー）
- 実行の承認（3.3）: 承認の範囲のハッシュを `approvals\loop\` に記録する。非対話で記録が無ければ `EXIT_NEEDS_APPROVAL`
- ラウンド 0（基準）、依頼・回答・書き込み・実行・評価の繰り返し（4 章）。各ラウンドの書き込みは M2 の書き込みの手順（ジャーナル）を使う。`llmc undo` で 1 ラウンド分を戻せる
- プロンプト（5 章）: 伏せ字 → 代わりの記号の順、`state=unchanged` で省く、予算に収まるまで削る、試行の履歴の要約（失敗を後に省く）
- 回答の扱い（6 章）: 続きの依頼、出し直し、書式の無い回答への 1 回の念押し、読み取り要求への返答、`E_STALE_BASE`・`E_STALE_CONTEXT` での全文の送り直し、出力の上限の判定
- 実行器（7 章）: シェルを通さない `argv`（`argv[0]` は PATH だけから探し、ワークスペースの中は使わない）、`shell: powershell|cmd`、`env`・`env_remove`、`LLMC_` の値を渡さない、ジョブで時間を区切る。出力の改行は LF にそろえる
- 評価（8 章）: 成功の条件、指標（`regex`・`json`・`file_regex`、`repeat` の中央値、`min_delta`）、最良の状態、失敗の署名、停止の条件。実行の前後の走査、変更禁止のファイルの写しと戻し、llmc のデータの変化での停止（spec-security 7.2・7.3）
- 記録（9 章）: `state.json`・`summary.md`・`rounds\NNN\`。回答の原文は `--keep-raw` のときだけ
- 終わりの戻し（10.1）、送信の予算・1 時間あたりの上限での待ち・時間の上限（11 章）、Ctrl+C での後始末
- 例: `examples/loop-tune-config`（PoC-7 と同じ架空のベンチマーク）

M3 の後に回すもの:

- 再開 `llmc loop resume`（10.3）と後からの戻し `llmc loop restore`（10.2）。`state.json` と各ラウンドの `written\` は、いまから残す
- 対話の実行で、AI の質問を利用者に示して答えさせること（6.3）。M3 は非対話と同じく「前提を置いて提案して」と 1 回返す
- 同じエラーが 2 回続いたときの、規則の抜き出しと例（6.2）
- 人が送信する方式でのループ（12 章、M6）。`llmc runs prune` は済（spec-security 5.5）
- M2 の残り（`ReplaceFileW` の予備、ハードリンクの警告、CR だけの改行、`E_TOOL_ARTIFACT` の検出の強化）
- M3 のレビューの残り（低）: 実行器のプロセスを `CREATE_SUSPENDED` で起動してからジョブに入れる（いまは起動の直後に入れるので、その間の孫のプロセスが漏れうる）と、出力を 8 MB まで読んだら捨てながら読むこと。指標が同じときの比べ方（そのラウンドで書き換えた行数か、最初の状態からの累計か）。新しい会話でのやり直しは 1 回の run で 1 回だけ（spec-loop 8.5 の読み方のまま）

### 1.4 M4 の前に決めたこと（対話のセッション）

M3 は済（2026-11-29、PR #4）。画面の案を利用者に示して、次のとおり決めた（2026-11-29、利用者）。詳しくは spec-tui に書いた（PoC-9 の後）。

- 画面の形: Claude Code や Codex のように、ふつうのターミナルの中で上から順に出していく（画面全体を切り替えない。スクロールで見返せて、コピーできる）
- ライブラリ: 入力欄は prompt_toolkit、表示（Markdown・コードの色・差分・生成中の表示）は Rich。Textual は使わない（画面全体を切り替える形で、Windows では前の表示を残す形が使えないため）。スレッドは使わない（入力は手が空いている間だけ。生成中はメインのスレッドで、ドライバを見る合間に表示を書き換える）
- 使うターミナル: 組織の PC のコマンドプロンプト。PoC-9 で、Windows Terminal の中で動いていると分かった
- 送信は Enter、改行は Ctrl+Enter（Ctrl+J も効く）。はじめ Alt+Enter としたが、PoC-9 で Windows Terminal の全画面の切り替えに取られたので変えた（利用者）
- 範囲: 対話（新しいチャット・続き）、`@ファイル`・`/run`・`/paste`、書き出しと読み取りの確認と `/undo`、履歴（`/chats`・`/resume`）、`/login`・`/quit`。`/convert`・`/loop` は単発のコマンドと同じ処理と表示を呼ぶ
- 依存に `rich` と `prompt_toolkit` を足す（組織の PC で pip で入れられる）

## 2. 実装の決めごと

| 事項 | 決定 | 理由 |
|---|---|---|
| Python | 3.11（64 ビット）。3.11.9 で試す | PoC と同じ。組織の PC に入っている |
| Playwright | 1.65 系に固定（`playwright>=1.65,<1.66`）。上げるときは PoC の項目（貼り付け、コピーの横取り、`force` の要るクリック）を確かめ直す | 画面の操作の細部が版で変わりうる |
| 依存 | `playwright`、`PyYAML`、`regex`（マスキングの時間の上限。spec-security 4.1）。Windows の API は `ctypes` で呼ぶ（pywin32 は使わない） | 依存を少なくし、管理者権限なしで venv に入れられるように（NFR-15） |
| パッケージ | `pyproject.toml`（setuptools）、`src/llmc/`、console script `llmc = llmc.cli.main:main`。リポジトリの直下に置く（`poc/` とは別） | architecture 6.2 |
| 置き場所 | `src/llmc/` の下に `cli/`・`runtime/`・`browser/`・`auth/`・`security/`（マスキング、権限）・`io/`（入出力の文字コード）・`errors.py`（エラーと終了コードの原本）・`paths.py`（spec-security 5.1）・`config.py` | architecture 6.2 に合わせる |
| 設定 | `config.yaml` の読み込み（無ければ既定）。安全のキー（spec-security 5.2）は `config.yaml` だけから読む。サイト別プロファイルは、パッケージに同梱した既定（`src/llmc/sites/copilot-m365.yaml`）に、`%LOCALAPPDATA%\llmc\sites\<site>.yaml` を重ねる | spec-browser-driver 3.2、spec-security 5.2 |
| ログ | JSON Lines（`logs\llmc-YYYYMMDD.jsonl`）。1 行に時刻、run ID、イベントの名前、数値の項目だけ。本文・回答・題名・パスの中の利用者名は書かない | spec-runtime 7 章 |
| メッセージ | 利用者に示す文は日本語。エラーのコードと終了コードの名前は英語 | 利用者が日本語、コードは grep しやすく |
| テスト | `pytest`。ブラウザを使わない部分（マスキング、文字コード、終了コード、引数）は単体のテスト。ドライバは、PoC で分かった形を元に**架空の内容で作った**モックの HTML（`tests/fixtures/`）を Playwright で開いて確かめる。実物の Copilot の回答の HTML はリポジトリに入れない（テナントの情報が入りうるため） | test-plan の方針（test-plan は M1 の後に書く） |
| PoC のコード | `poc/` のコードは使い捨て。本体には、仕組みを確かめたうえで書き直して入れる（そのまま写さない）。関連する他のプロジェクトのコードは使わない | plan の方針 |
| 改行 | 新しく作るソースは LF。ドキュメントは各ファイルの改行のまま | — |

## 3. M1 の後に書く仕様書

- test-plan: M1 のテストの形を元に書く
- spec-tui: M4 の前に書く（**済**、2026-11-29）
- open-questions: 組織の規程（添付、方式 B、チャットの履歴の保存期間）など、利用者や組織に確かめることをまとめる
