# シェルとの統合の仕様（UC2・終了コード）

> **状態: 一部確定（v1）**（plan 5.6 の 8、2026-11-29）。最初のマイルストーン（milestones の M1）に要る部分を確定した: 対話かどうかの判定、標準入出力と文字コード、`llmc ask` の引数と stdin、`--json` の形、終了コードの番号と、エラー・停止の理由との対応。タスクスケジューラの手順と、PowerShell のプロファイルの設定の手順（7 章）は下書き。

## 1. 範囲

- UC2（シェルからの単発の実行）の振る舞いと、すべてのコマンドに共通の約束（終了コード、`--json`、文字コード、対話かどうか）を定める
- 終了コード・エラー・警告のコードの原本は、実装のコードの列挙型（`llmc.errors`）とする。本書の表はそれと同じものを載せる（変えるときは両方を変える）

## 2. 対話かどうか

| 判定 | 条件 |
|---|---|
| 対話 | stdin と stderr がどちらもコンソール（`GetConsoleMode` が成功する）で、`--non-interactive` が無い |
| 非対話 | 上のどれかが当てはまらない（パイプ、リダイレクト、タスクスケジューラ、`--non-interactive`） |

- 非対話では、入力を一切待たない（FR-UC2-02）。確認が要る場面では、決まった終了コードで止める（4 章の `NEEDS_*`・`NOT_ALLOWED`・`EXISTS`）
- stdout がパイプでも、stdin と stderr がコンソールなら対話とする（`llmc ask "..." | more` で確認を出せるように）。確認は stderr に出し、答えはコンソールから読む（`CONIN$`）

## 3. 標準入出力と文字コード

### 3.1 出力

- **stdout には回答の本文だけ**を出す。進捗・警告・確認は stderr（FR-UC2-03）。`--json` のときは stdout に JSON の 1 オブジェクトだけ
- 文字コード（`--output-encoding` で変えられる。`config.yaml` の `io.output_encoding` でも）

| stdout の先 | 既定の文字コード | 理由 |
|---|---|---|
| コンソール | Unicode のまま書く（Python の既定。`WriteConsoleW`） | 文字化けしない |
| パイプ・ファイルで、コンソールがある | コンソールの出力のコードページ（`GetConsoleOutputCP`。日本語の Windows の既定は 932、利用者が `[Console]::OutputEncoding` を UTF-8 にしていれば 65001） | PowerShell 5.1 は、ネイティブのコマンドの出力を `[Console]::OutputEncoding` で読むため。cmd.exe のリダイレクトでもメモ帳で読める |
| コンソールが無い（タスクスケジューラ） | UTF-8（BOM なし） | 読む側がコンソールの設定を持たないため |

- コードページで表せない文字は `?` に置き換え、stderr に「N 文字を表せませんでした。`--output-encoding utf-8` か `--json` を使ってください」と 1 回だけ出す（`W_OUTPUT_UNENCODABLE`）
- `--json` の出力は、上の表によらず **UTF-8（BOM なし）で、ASCII 以外を `\uXXXX` にする**（`ensure_ascii=True`）。どのシェルでも壊れずに渡せる
- stderr は、コンソールなら Unicode のまま、リダイレクトならコンソールの出力のコードページ

### 3.2 入力

- stdin がコンソールでなければ、stdin を最後まで読んで入力にする（FR-UC2-01）。バイト列として読み、次の順に復号する（`--input-encoding` で固定できる）
  1. BOM があれば、その文字コード（UTF-8・UTF-16）
  2. UTF-8 として正しければ UTF-8
  3. それ以外は、コンソールの入力のコードページ（`GetConsoleCP`。無ければ 932）
- **PowerShell 5.1 のパイプ**: 5.1 は、ネイティブのコマンドへ渡す文字列を `$OutputEncoding`（既定は ASCII）で書くので、日本語は llmc に届く前に `?` になる（plan 前提 4）。llmc では直せない
  - 届いた入力のうち、`?` の割合が 5% を超え、かつ ASCII 以外の文字が 1 つも無ければ、stderr に「PowerShell 5.1 のパイプで日本語が失われた可能性があります。`-i` でファイルを渡すか、`$OutputEncoding` を UTF-8 にしてください（`llmc setup-shell` で手順を示します）」と出す（`W_STDIN_LOSSY`）。止めはしない
  - 勧める使い方は `-i`（ファイルを llmc が直接読む）。`git diff > d.txt; llmc ask -i d.txt "..."` か、`llmc ask --run "git diff" "..."`（llmc がコマンドを実行して出力を読む。spec-runtime 2.2 の `/run` と同じ実行器）
- stdin の大きさは `limits.max_input_chars` の範囲で受ける。超えたら送らずに `EXIT_INPUT_TOO_LARGE`

## 4. 終了コード

| 番号 | 名前 | 意味（主なきっかけ） | `--json` の `status` |
|---|---|---|---|
| 0 | `EXIT_OK` | 成功。ループでは目標の達成（`success`）か、利用者が決めた最大ラウンド数で正常に終わった（`max_rounds`） | `ok` |
| 1 | `EXIT_ERROR` | 想定していない内部のエラー（例外）。`llmc runs prune` で一部を消せなかった（`PruneFailed`。消せたものは `--json` の `removed` に入る）。常駐プロセスを起動できない・やり取りに失敗した（`DaemonError`。spec-runtime 12 章） | `error` |
| 2 | `EXIT_USAGE` | 引数・設定・ループ定義の誤り（検証のエラー） | `usage` |
| 3 | `EXIT_BUSY` | 別の llmc が動いている（spec-runtime 3 章。PoC-8 の rc=3 と同じ） | `busy` |
| 10 | `EXIT_LOGIN_REQUIRED` | `LoginRequired`（spec-auth 6 章） | `login_required` |
| 11 | `EXIT_RATE_LIMITED` | `RateLimited`、`state\rate_limit.json` の時刻の前（spec-runtime 6 章） | `rate_limited` |
| 12 | `EXIT_LOCAL_LIMIT` | `LocalLimit`（llmc の送信の上限。NFR-14） | `local_limit` |
| 13 | `EXIT_SITE_ERROR` | `SelectorMissing`・`InputRejected`・`NotSent`・`GenerationFailed`・`SiteBusy`・`ModeMismatch`・`AgentUnavailable`・`AttachmentRejected`・`ProfileInUse` | `site_error` |
| 14 | `EXIT_TIMEOUT` | `Timeout` | `timeout` |
| 15 | `EXIT_BROWSER_CRASHED` | `BrowserCrashed`（送ったかどうか分からない） | `browser_crashed` |
| 16 | `EXIT_INPUT_TOO_LARGE` | 送る前に上限を超えた（`E_PROMPT_TOO_LARGE`、3.2） | `input_too_large` |
| 20 | `EXIT_NEEDS_APPROVAL` | 非対話で承認が要る（spec-loop 3.3、spec-convert 7.3・9 章） | `needs_approval` |
| 21 | `EXIT_NEEDS_HUMAN` | 非対話で人が送信する方式を使おうとした | `needs_human` |
| 22 | `EXIT_NOT_ALLOWED` | `config.yaml` で許していない機能・サイト（spec-security 9 章） | `not_allowed` |
| 23 | `EXIT_EXISTS` | 出力が既にある（`E_EXISTS`） | `exists` |
| 24 | `EXIT_MISSING_MODULE` | 変換に要るモジュールが無い（spec-convert 6.2） | `missing_module` |
| 30 | `EXIT_PROTOCOL_ERROR` | 回答の書式の誤りが、出し直しでも直らなかった（ループの `protocol_error`、`ask -o` の解析の失敗） | `protocol_error` |
| 31 | `EXIT_CONVERT_FAILED` | 変換の作り直しを使い切った（spec-convert 10.3） | `convert_failed` |
| 32 | `EXIT_TOO_LARGE` | 出力の上限を超えた（`E_TOO_LARGE`、ループの `too_large`） | `too_large` |
| 33 | `EXIT_LOOP_STOPPED` | ループが目標に届かずに止まった（`no_improve`・`same_failure`・`no_proposal`・`budget`） | `loop_stopped`（`stop_reason` に詳しい理由） |
| 34 | `EXIT_SAFETY_STOP` | 安全のために止めた（`E_PROTECTED_CHANGED`・`E_LLMC_DATA_CHANGED`・`E_MASK_TIMEOUT`・`E_MASKS_UNREADABLE`） | `safety_stop` |
| 130 | `EXIT_CANCELLED` | 利用者が Ctrl+C で取り消した（`Cancelled`、ループの `interrupted`） | `cancelled` |

- ループの最大ラウンド数で止まった場合は、目標に届いていなくても `EXIT_OK`（利用者が決めた回数を回し切ったため）。`stop_reason` で区別する
- 番号は飛び飛びにしてある（10 番台はサイト、20 番台は利用者の判断が要るもの、30 番台は結果）。足すときは、同じ番台の空きを使う

## 5. `--json`

```json
{
  "llmc_json": 1,
  "status": "ok",
  "exit_code": 0,
  "command": "ask",
  "run_id": "20261129-101200-K3P9QZ",
  "site": "copilot-m365",
  "answer": "回答の本文（Markdown。伏せ字は戻さない。--unmask のときだけ戻す）",
  "conversation_url": "https://m365.cloud.microsoft/chat/...",
  "extract_method": "copy_html",
  "seconds": 12.4,
  "sends": 1,
  "warnings": [{"code": "W_RELOGIN", "message": "..."}],
  "error": null
}
```

- `error` は、失敗のとき `{"code": "LoginRequired", "message": "...", "stage": "send"}`
- Ctrl+C で取り消したときは、`status: cancelled` に、途中までの回答（`answer`、`complete: false`）を入れる
- エラーで終わったときも、それまでの警告を `warnings` に残す
- コマンドごとに足す項目: `convert` は spec-convert 10.2、`loop` は `rounds`・`best`・`stop_reason`、`ask -o` は `written`（書いたファイルの一覧）
- 会話の URL は、組織のテナントの情報を含みうるが、利用者のものなので出す。ログ（spec-runtime 7 章）には書かない

## 6. `llmc ask`

```powershell
llmc ask "質問"                                  # 引数のプロンプトだけ
git diff | llmc ask "レビューして"                # stdin を入力にする（cmd.exe か、$OutputEncoding を UTF-8 にした PowerShell）
llmc ask -i a.py -i b.py "違いを説明して"          # ファイルを入力にする（複数可）
llmc ask --run "git diff --staged" "レビューして"  # llmc がコマンドを実行し、その出力を入力にする
llmc ask -i notes.md -o notes.csv "表を CSV に"    # -o があれば convert と同じ処理（spec-convert 2 章）
```

| 引数 | 意味 |
|---|---|
| 位置の引数 | 要求の文（必須。`-` なら stdin の 1 行目までを要求の文にする） |
| `-i <パス>` | 入力のファイル。llmc がバイト列で読み、spec-file-protocol 9.1 の判定で復号する |
| `--run <コマンド>` | コマンドを実行し、その stdout と stderr を入力にする。シェルを通さず、引数は Windows の規則で分ける（シェルの機能が要るときは `--run-shell`）。実行器は spec-loop 7 章 |
| `--new` / `--continue` | 新しい会話（既定）／直前の会話（`state\` に記録した URL）に続ける |
| `--site <ID>` | サイト（既定は `config.yaml` の `default_site`。`security.allowed_sites` の中だけ） |
| `--extract code` | 回答のコードブロックだけを出す（FR-UC2-08。コピーの HTML の `<pre>` から。複数あれば区切りの行 `----` でつなぐ。1 つも無ければ `EXIT_PROTOCOL_ERROR`） |
| `--unmask` | 伏せ字を戻して出す（spec-security 4.6。要求の文と入力のファイルが出どころのものだけ。`--run` の出力のものは戻さない） |
| `--no-stdin` | stdin を読まない（閉じないパイプから起動する場合。IDE やほかのプログラムから呼ぶとき） |
| 共通 | `--json`、`--non-interactive`、`--dry-run`、`--wait-busy <秒>`、`--timeout <秒>`、`--output-encoding`、`--input-encoding`、`--browser daemon\|process`（Edge の持ち方。環境変数 `LLMC_BROWSER` でも。spec-runtime 12.7）、`-v`（詳しいログを stderr に） |

- 送る本文の形: 要求の文、次に入力を 1 つずつ区切って入れる。入力の区切りは spec-file-protocol 5 章の `LLMC-CTX`（パスは llmc が付けた名前 `input1.txt`・`stdin.txt`・`run.txt`。spec-convert 4.1 と同じ理由）。書式の規則（spec-agent）は、`-o` が無ければ入れない（ふつうの回答を求めるため）
- マスキングは、要求の文と入力のすべてにかける（spec-security 4.1）
- 回答は、コピーの HTML から作った Markdown（spec-browser-driver 7 章）を stdout に出す
- 入力が無く、要求の文も無い（`llmc ask` だけ）: `EXIT_USAGE`

## 7. 手順（下書き）

- `llmc setup-shell`: PowerShell 5.1 のプロファイルに足す設定（`$OutputEncoding = [System.Text.UTF8Encoding]::new($false)`、`[Console]::OutputEncoding` を UTF-8 にするかどうか）を示す。llmc はプロファイルを自分では書き換えない（利用者が貼る）
- タスクスケジューラ: 「ユーザーがログオンしているときのみ実行する」で作る（spec-runtime 2.1）。`--non-interactive` と `--wait-busy` を付ける。手順と例は M3（ループ）のときに書く
- AI のコードを実行するループの勧め（spec-security 7.4）
