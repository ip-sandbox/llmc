# llmc

Microsoft 365 Copilot Chat を、Windows のターミナルから使うためのクライアントです。画面ありの Edge（最小化）を Playwright で操作します（API は使いません）。設計は [docs/](docs/) にあります。

いまは **M4**（`llmc ask` の単発の往復、`llmc convert`・`llmc ask -o` によるテキストのファイルの作成、`llmc undo`、`llmc loop`、引数なしの `llmc` での対話のセッション）までです（[docs/milestones.md](docs/milestones.md)）。

## 準備（初回のみ、管理者権限は要りません）

```powershell
cd <このリポジトリ>
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
```

- `error: invalid command 'bdist_wheel'` で止まる場合は、次を実行してから入れ直してください: `.\.venv\Scripts\python.exe -m pip install setuptools wheel` → `.\.venv\Scripts\python.exe -m pip install --no-build-isolation -e .`
- Edge は PC に入っているものを使います（Playwright のブラウザのダウンロードは要りません）
- ブラウザのプロファイルは `%LOCALAPPDATA%\llmc\profiles\copilot-m365\` に新しく作ります（PoC のプロファイルとは別）。最初に `llmc login` でログインしてください

## 使い方（M1）

```powershell
.\.venv\Scripts\llmc.exe login                                  # Edge の画面でログイン（終わると最小化に戻す）
.\.venv\Scripts\llmc.exe ask "PowerShell で今日の日付を出す方法"
.\.venv\Scripts\llmc.exe ask -i .\script.py "このスクリプトを説明して"
.\.venv\Scripts\llmc.exe ask --run "git diff --staged" "レビューして"
.\.venv\Scripts\llmc.exe ask --dry-run -i .\config.yaml "説明して"   # 送る本文（伏せ字にした後）を示すだけ
.\.venv\Scripts\llmc.exe ask --json "質問"                       # 結果を JSON で
.\.venv\Scripts\llmc.exe doctor                                 # 環境と安全の設定を確かめる（送信しない）
```

- cmd.exe では `git diff | llmc ask "レビューして"` のようにパイプで渡せます。PowerShell 5.1 のパイプは日本語を `?` にしてしまうので、`-i` か `--run` を使ってください
- 回答を待っている間の Ctrl+C で、画面の停止ボタンを押して取り消します（終了コード 130）
- パスワードやキーらしい値は、送る前に伏せ字（`@@LLMC-MASK-0001@@`）にします。何が伏せられるかは `--dry-run` で確かめられます
- 終了コードの一覧は [docs/spec-shell-integration.md](docs/spec-shell-integration.md) の 4 章

### Edge の常駐

最初にブラウザが要るコマンドを実行すると、裏で常駐プロセスが起動し、Edge（最小化）を開いたまま持ち続けます。2 回目からのコマンドは、Edge の起動（約 20 秒）を待ちません（[docs/spec-runtime.md](docs/spec-runtime.md) 12 章）。

```powershell
.\.venv\Scripts\llmc.exe browser status    # 常駐プロセスが動いているか、Edge を開いているか
.\.venv\Scripts\llmc.exe browser stop      # 常駐プロセスを止める（Edge も閉じる）
```

- 何もしない時間が 120 分続くと、Edge を閉じて終わります（`config.yaml` の `runtime.daemon_idle_min`）
- 最小化された Edge のウィンドウは閉じてもかまいません。次のコマンドで開き直します
- 常駐プロセスをジョブの外に出せない環境（タスクスケジューラの下など）では、そう表示します。その場合はコマンドが終わると Edge も閉じるので、下の `process` の形を勧めます

#### 前の形（コマンドごとに Edge を開いて閉じる）を使う

常駐させずに、そのコマンドの中で Edge を開き、終わりに閉じる形も選べます（`process`）。選び方は 3 つで、上ほど優先します。

| 方法 | 例 | 向いている使い方 |
|---|---|---|
| 引数 `--browser` | `llmc ask --browser process "質問"`、`llmc --browser process`（対話のセッション） | その 1 回だけ |
| 環境変数 `LLMC_BROWSER` | タスクスケジューラのタスクの「操作」で、`cmd /c "set LLMC_BROWSER=process&& C:\work\llmc\.venv\Scripts\llmc.exe ask ..."` | 特定のタスクやスクリプトだけ |
| `config.yaml` | 下の YAML | いつも |

```yaml
runtime:
  browser: process     # 既定は daemon
```

- 常駐プロセスが動いている間は、`process` の形で Edge を開けません（同じプロファイルを使っているため）。先に `llmc browser stop` で止めてください。止めずに使うと、そう案内して止まります
- いまどちらの形で、どれで決まったかは `llmc doctor` の「ブラウザの持ち方」に出ます

### ファイルを作る（M2）

```powershell
.\.venv\Scripts\llmc.exe convert -i .\data.csv -o .\data.json "列名を英語のキーにした JSON の配列にして"
.\.venv\Scripts\llmc.exe ask -i .\memo.md -o .\memo.csv "表の部分だけを CSV に"
.\.venv\Scripts\llmc.exe undo                                  # 直前の書き込みを元に戻す
```

- 出力は 1 つのテキストのファイル（CSV・JSON・YAML・Markdown・Python など）。Excel・Word などのバイナリは M5 で作ります
- 出力が既にあれば、送る前に止めます（`--force` で上書き）。書き込みはジャーナルとスナップショットを付けて行い、`llmc undo` で戻せます
- 出力は形を検証してから書きます（JSON として読めるか、CSV の列の数がそろっているか、など）。だめなら理由を添えて 2 回まで作り直しを頼みます
- 出力の文字コードと改行は `--encoding utf-8|utf-8-sig|cp932`・`--newline lf|crlf` で指定できます（既定は UTF-8・LF。`.ps1` は BOM 付き UTF-8・CRLF、`.bat` は cp932・CRLF）。Excel で開く CSV は `--encoding utf-8-sig` を勧めます

### 対話のセッション（M4）

引数なしで `llmc` を起動すると、ブラウザを開いたまま続けて対話できます（[docs/spec-tui.md](docs/spec-tui.md)）。ブラウザは最初の送信で開きます。

```powershell
cd C:\work\app                  # 作業フォルダ（@ で付けられるファイルと、書き出せる範囲）
C:\work\llmc\.venv\Scripts\llmc.exe
```

- Enter で送り、Ctrl+Enter（Ctrl+J）で改行します。生成中は Esc か Ctrl+C で止めます。空の入力欄で Ctrl+C を 2 回か Ctrl+D で終わります
- `@src/calc.py` のように書くと、そのファイルを付けて送ります（Tab で補完）。ファイルを付けた会話では、AI がファイルの書き換えを提案できます。差分を示して確かめてから書き、`/undo` で戻せます
- `/run <コマンド> -- <要求>` でコマンドの出力を、`/paste` でクリップボードを入力にします。`/chats`・`/resume` で前の会話を続けます。`/help` でコマンドの一覧を出します
- 送る前に伏せ字をかけます。画面の回答では、要求の文と付けたファイルの伏せ字を元の値に戻して出します（送り返すことはありません）

### ループ（M3）

ループ定義（YAML）に従って、「AI に変更を頼む → 書き込む → 定義に書いたコマンドを実行する → 結果を返す」を繰り返します（[docs/spec-loop.md](docs/spec-loop.md)）。例は [examples/loop-tune-config](examples/loop-tune-config)（架空のベンチマーク）です。ループはファイルを書き換えるので、写してから使ってください。

```powershell
Copy-Item -Recurse .\examples\loop-tune-config $env:TEMP\llmc-loop-example
.\.venv\Scripts\llmc.exe loop validate $env:TEMP\llmc-loop-example\loop.yaml   # 定義を確かめる（送信も実行もしない）
.\.venv\Scripts\llmc.exe loop run --dry-run $env:TEMP\llmc-loop-example\loop.yaml   # 1 ラウンド目のプロンプトを示すだけ
.\.venv\Scripts\llmc.exe loop run $env:TEMP\llmc-loop-example\loop.yaml
```

- 最初の実行では、実行するコマンドと書き込めるパスを示して承認を求めます。非対話（タスクスケジューラなど）では、先に `llmc loop approve <定義>` で承認しておくか、`--approve-exec` を付けます。定義の `run`・`write`・`read`・`context` などを変えると、承認し直しになります
- 実行するのは定義に書いたコマンドだけです。AI が書いたコードを実行するループ（`write.allow` に `.py` など）は、作業用の複製（`git worktree` など）で動かしてください
- 終わると、最良のラウンドの状態に戻します（`on_finish.restore`）。記録は `%LOCALAPPDATA%\llmc\runs\loop\<run ID>\`（`summary.md` にラウンドごとの結果）。`llmc undo` で直前の書き込みを 1 回分戻せます
- Ctrl+C で止めると、後始末（最良の状態への戻し）をしてから終わります
- 終了コード: 目標の達成か最大ラウンド数で 0、改善が止まった・同じ失敗が続いたなどで 33、書式の誤りが続いたら 30（[docs/spec-shell-integration.md](docs/spec-shell-integration.md)）

## データの置き場所

llmc のデータ（設定の `config.yaml`、ブラウザのプロファイル、実行の記録 `runs\`、会話の履歴 `history\` など）は、既定で `%LOCALAPPDATA%\llmc\` に置きます。別の場所にしたいときは、環境変数 `LLMC_HOME` に**絶対パス**を設定します（[docs/spec-security.md](docs/spec-security.md) 5.1.1）。

```powershell
[Environment]::SetEnvironmentVariable("LLMC_HOME", "D:\llmc-data", "User")   # 設定した後に開いたターミナルから有効
.\.venv\Scripts\llmc.exe doctor                                              # 「データの置き場所: LLMC_HOME で指定」と出る
```

- データ全部の置き場所が変わります（`runs\` だけを動かすことはできません）。新しい場所ではログインからやり直しです。続けて使うなら、llmc を動かしていない間に、古いフォルダの中身を移してください
- **llmc 専用の新しいフォルダ**を指定してください。llmc はそのフォルダの権限を、本人と SYSTEM だけに書き換えます
- OneDrive の同期の中、作業リポジトリの中、ネットワーク上の場所（`\\server\share`）には置かないでください。相対パスとネットワーク上の場所は、誤りとして止めます
- 元に戻すときは、`[Environment]::SetEnvironmentVariable("LLMC_HOME", $null, "User")`

### 古い記録を消す（`llmc runs prune`）

`runs\` には、送った本文と回答、書き込む前のファイルの写しなどが平文で残ります。保存の期間（既定 30 日）を過ぎたものを、次のコマンドで消します（自動では消しません）。

```powershell
.\.venv\Scripts\llmc.exe runs prune --dry-run     # 消すものを示すだけ
.\.venv\Scripts\llmc.exe runs prune               # 一覧を示して確かめてから消す
.\.venv\Scripts\llmc.exe runs prune --days 7      # その回だけ 7 日より前を消す
```

保存の期間は `config.yaml`（`%LOCALAPPDATA%\llmc\config.yaml`、`LLMC_HOME` を設定していればその中）で変えられます。

```yaml
retention:
  runs_days: 30        # 30 日より前に始まった run を消す。null なら消さない
  history_days: 90     # 対話の履歴を、最後に使ってから 90 日で消す。既定は null（消さない）
```

- 消した run の書き込みは、`llmc undo` で戻せなくなります（一覧にその旨を出します）
- 定期的に消すなら、タスクスケジューラで `llmc.exe runs prune --non-interactive --yes` を動かします

## 安全について

[docs/spec-security.md](docs/spec-security.md) の 10 章「残るリスク」を読んでください。特に、送った本文と回答はチャットの履歴に組織の保存期間で残ります。個人版の Copilot は、`%LOCALAPPDATA%\llmc\config.yaml` で許可しない限り使えません。

## 開発

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m pytest
```

ドライバのテストは、架空の内容で作ったモックのページ（`tests/fixtures/`）を Edge で開いて行います。実物の Copilot には送りません。PoC（`poc/`）は使い捨ての確認用です。
