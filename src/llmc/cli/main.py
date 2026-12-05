"""`llmc` の入口（spec-runtime 2 章、spec-shell-integration）。"""
from __future__ import annotations

import argparse
import json
import sys

from .. import __version__
from .. import errors as E
from ..io import console
from ..config import BROWSER_MODES
from ..paths import new_run_id


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--json", action="store_true", help="結果を JSON の 1 オブジェクトで stdout に出す")
    p.add_argument("--non-interactive", action="store_true", help="確認の入力を待たない")
    p.add_argument("--wait-busy", type=float, metavar="秒", help="別の llmc が動いているとき、その秒数まで待つ")
    p.add_argument("--output-encoding", help="stdout の文字コード（既定はシェルに合わせる）")
    p.add_argument("--input-encoding", help="stdin の文字コード（既定は自動）")
    p.add_argument("--site", help="サイト（既定は config.yaml の default_site）")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--browser", choices=BROWSER_MODES, metavar="形",
                   help="Edge の持ち方: daemon（常駐プロセス）か process（このコマンドで開いて閉じる）。"
                        "既定は環境変数 LLMC_BROWSER、無ければ config.yaml の runtime.browser")


def _convert_opts(p: argparse.ArgumentParser) -> None:
    p.add_argument("--force", action="store_true", help="既存の出力を上書きする")
    p.add_argument("--encoding", choices=["utf-8", "utf-8-sig", "cp932"], help="出力の文字コード")
    p.add_argument("--newline", choices=["lf", "crlf"], help="出力の改行")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="llmc", description="Microsoft 365 Copilot Chat をターミナルから使う")
    ap.add_argument("--version", action="version", version=f"llmc {__version__}")
    # 引数なしの対話のセッション用（サブコマンドでは、各サブコマンドの --browser を使う）
    ap.add_argument("--browser", dest="browser_top", choices=BROWSER_MODES, metavar="形",
                    help="Edge の持ち方（daemon / process）。対話のセッション（引数なしの llmc）で使う")
    sub = ap.add_subparsers(dest="command")

    a = sub.add_parser("ask", help="1 回だけ質問する（stdin とファイルを入力にできる）")
    a.add_argument("request", nargs="?", help="要求の文（- なら stdin の 1 行目）")
    a.add_argument("-i", "--input", action="append", metavar="パス", help="入力のファイル（複数可）")
    a.add_argument("--run", metavar="コマンド", help="コマンドを実行し、その出力を入力にする")
    a.add_argument("--run-shell", action="store_true", help="--run をシェル（cmd.exe）で実行する")
    a.add_argument("--run-timeout", type=float, default=120)
    a.add_argument("--extract", choices=["code"], help="回答のコードブロックだけを出す")
    a.add_argument("--unmask", action="store_true", help="伏せ字を元の値に戻して出す（パイプの先にも元の値が流れる）")
    a.add_argument("--dry-run", action="store_true", help="送る本文（伏せ字にした後）を示し、送らない")
    a.add_argument("--timeout", type=float, metavar="秒", help="回答の待ちの上限")
    a.add_argument("--ignore-rate-limit", action="store_true", help="利用の上限の記録を無視して送る")
    a.add_argument("--no-stdin", action="store_true", help="stdin を読まない（閉じないパイプから起動するとき）")
    a.add_argument("-o", "--output", metavar="パス", help="回答をファイルに書く（llmc convert と同じ処理。方式 A）")
    _convert_opts(a)
    _common(a)

    c = sub.add_parser("convert", help="ファイルを変換・生成する（M2: 方式 A。テキストの出力）")
    c.add_argument("request", nargs="?", help="要求の文")
    c.add_argument("-i", "--input", action="append", metavar="パス", help="入力のファイル（複数可）")
    c.add_argument("-o", "--output", required=True, metavar="パス", help="出力のファイル（1 つ）")
    c.add_argument("--method", default="auto", choices=["auto", "text", "script", "download"], help="方式（M2 は text だけ）")
    c.add_argument("--dry-run", action="store_true", help="送る本文を示し、送らない")
    c.add_argument("--timeout", type=float, metavar="秒")
    c.add_argument("--ignore-rate-limit", action="store_true")
    c.add_argument("--no-stdin", action="store_true", help="stdin を読まない")
    _convert_opts(c)
    _common(c)

    u = sub.add_parser("undo", help="直前の書き込みを元に戻す")
    u.add_argument("--force", action="store_true", help="書いた後に変わったファイルも戻す")
    u.add_argument("--yes", action="store_true", help="確かめずに戻す（非対話のとき）")
    _common(u)

    lp = sub.add_parser("loop", help="ファイルの出力と実行の結果のループ（UC3）")
    lsub = lp.add_subparsers(dest="loop_command", required=True)
    lr = lsub.add_parser("run", help="ループ定義を実行する")
    lr.add_argument("definition", metavar="定義", help="ループ定義の YAML")
    lr.add_argument("--dry-run", action="store_true", help="1 ラウンド目のプロンプトを示し、送らない（実行もしない）")
    lr.add_argument("--approve-exec", action="store_true", help="承認の記録が無くても実行する（承認を記録する）")
    lr.add_argument("--skip-baseline", action="store_true", help="基準の実行（ラウンド 0）を省く")
    lr.add_argument("--max-rounds", type=int, metavar="N", help="定義の max_rounds より少なく回す")
    lr.add_argument("--timeout", type=float, metavar="秒", help="1 回の回答の待ちの上限")
    lr.add_argument("--ignore-rate-limit", action="store_true", help="利用の上限の記録を無視して送る")
    lr.add_argument("--keep-raw", action="store_true", help="回答の本文を run ディレクトリに残す")
    _common(lr)
    lv = lsub.add_parser("validate", help="ループ定義を確かめる（送信も実行もしない）")
    lv.add_argument("definition", metavar="定義")
    _common(lv)
    la = lsub.add_parser("approve", help="ループ定義の実行を承認する")
    la.add_argument("definition", metavar="定義")
    la.add_argument("--yes", action="store_true", help="確かめずに承認する（非対話のとき）")
    _common(la)

    rs = sub.add_parser("runs", help="実行の記録（run ディレクトリ）を扱う")
    rsub = rs.add_subparsers(dest="runs_command", required=True)
    rp = rsub.add_parser("prune", help="保存の期間を過ぎた run ディレクトリ（と、設定していれば会話の履歴）を消す")
    rp.add_argument("--days", type=int, metavar="日", help="この日数より前の run を消す（既定は config.yaml の retention.runs_days）")
    rp.add_argument("--history-days", type=int, metavar="日",
                    help="この日数より前に最後に使った会話の履歴を消す（既定は retention.history_days。未設定なら消さない）")
    rp.add_argument("--dry-run", action="store_true", help="消すものを示すだけで、消さない")
    rp.add_argument("--yes", action="store_true", help="確かめずに消す（非対話のとき）")
    _common(rp)

    br = sub.add_parser("browser", help="Edge を持ち続ける常駐プロセスを扱う")
    bsub = br.add_subparsers(dest="browser_command", required=True)
    bs = bsub.add_parser("status", help="常駐プロセスが動いているか、Edge を開いているかを示す")
    _common(bs)
    bp = bsub.add_parser("stop", help="常駐プロセスを止める（Edge も閉じる）")
    _common(bp)

    lg = sub.add_parser("login", help="Edge の画面でログインし直す")
    _common(lg)

    d = sub.add_parser("doctor", help="環境と安全の設定を確かめる（送信しない）")
    _common(d)
    return ap


def emit_json(out: console.Out, result: dict, exit_code: E.Exit, command: str, run_id: str, error: dict | None) -> None:
    doc = {"llmc_json": 1, "status": exit_code.status, "exit_code": int(exit_code), "command": command, "run_id": run_id}
    doc.update({k: v for k, v in (result or {}).items() if k not in ("status", "warnings")})
    doc["warnings"] = out.warnings  # エラーで終わっても、それまでの警告を残す
    doc["error"] = error
    out.write_json_bytes((json.dumps(doc, ensure_ascii=True) + "\n").encode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if not args.command:
        args.command = "session"   # 引数なし: 対話のセッション（spec-tui）

    from ..config import Config
    from ..runtime.record import Log

    run_id = new_run_id()
    for k in ("output_encoding", "input_encoding"):
        v = getattr(args, k, None)
        if v:
            import codecs
            try:
                codecs.lookup(v)
            except LookupError:
                console.err(f"llmc: 文字コードの名前が違います: {v}")
                return int(E.Exit.USAGE)
    as_json = getattr(args, "json", False)
    out = console.Out(encoding=None if as_json else console.output_encoding(getattr(args, "output_encoding", None)))
    result: dict = {}
    exit_code = E.Exit.OK
    error = None
    log = None
    try:
        cfg = Config.load()
        import os
        cfg.apply_browser_mode(getattr(args, "browser", None) or getattr(args, "browser_top", None), os.environ)
        if args.command != "doctor":  # doctor は確かめるだけで、何も作らない・変えない
            from ..security.acl import ensure_private_dir
            ensure_private_dir(cfg.paths.root)  # ログや run を書く前に、本人と SYSTEM だけの権限にする（spec-security 5.4）
        if not as_json and getattr(args, "output_encoding", None) is None and cfg.get("io.output_encoding"):
            out.encoding = cfg.get("io.output_encoding")
        log = Log(cfg.paths, run_id) if args.command != "doctor" else (lambda *a, **k: None)
        log("start", command=args.command)
        if args.command == "ask" and getattr(args, "output", None):
            from .convert import run_convert
            if getattr(args, "run", None) or getattr(args, "extract", None):
                raise E.UsageError("-o と --run・--extract は同時に使えません")
            args.method = "text"
            result = run_convert(args, cfg, log, run_id, out)
        elif args.command == "ask":
            from .ask import cleanup_run_dir, run_ask
            try:
                result = run_ask(args, cfg, log, run_id, out)
            finally:
                cleanup_run_dir(cfg, run_id)
        elif args.command == "convert":
            from .convert import run_convert
            result = run_convert(args, cfg, log, run_id, out)
        elif args.command == "undo":
            from .convert import run_undo
            result = run_undo(args, cfg, log)
        elif args.command == "loop":
            from . import loop as L
            if args.loop_command == "run":
                result = L.run_loop(args, cfg, log, run_id, out)
            elif args.loop_command == "validate":
                result = L.run_validate(args, cfg)
            else:
                result = L.run_approve(args, cfg)
        elif args.command == "browser":
            from . import browser as B
            result = B.run_status(args, cfg, log) if args.browser_command == "status" else B.run_stop(args, cfg, log)
        elif args.command == "runs":
            from .runs import run_prune
            result = run_prune(args, cfg, log)
        elif args.command == "login":
            from .login import run_login
            result = run_login(args, cfg, log)
        elif args.command == "session":
            from ..tui.session import run_session
            result = run_session(args, cfg, log, run_id)
        elif args.command == "doctor":
            from .doctor import run_doctor
            result = run_doctor(args, cfg, out)
            if not result.get("ok", True):
                exit_code = E.Exit.ERROR
    except E.LlmcError as e:
        exit_code, error = e.exit, e.to_json()
        result = dict(e.detail.get("partial") or {})  # 取り消したときの途中までの回答
        console.err(f"llmc: {e.message}")
        if log:
            log("end", code=e.code, stage=e.stage)
    except BrokenPipeError:  # 出力の先（| more など）が先に閉じた
        return int(E.Exit.OK)
    except KeyboardInterrupt:
        exit_code, error = E.Exit.CANCELLED, {"code": "Cancelled", "message": "取り消しました"}
        console.err("llmc: 取り消しました")
    except Exception as e:  # noqa: BLE001  想定していないエラー
        exit_code, error = E.Exit.ERROR, {"code": type(e).__name__, "message": "想定していないエラーです"}
        console.err(f"llmc: 想定していないエラーです（{type(e).__name__}）。-v で詳しく出します")
        if getattr(args, "verbose", False):
            import traceback
            traceback.print_exc()
    if getattr(args, "json", False):
        emit_json(out, result, exit_code, args.command, run_id, error)
    return int(exit_code)


if __name__ == "__main__":
    sys.exit(main())
