"""`llmc convert`（UC5 の方式 A）と `llmc ask -o`（spec-convert 2〜8 章）。M2 の範囲: 方式 A（テキストの出力）だけ。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .. import errors as E
from ..io import console
from ..paths import new_token
from ..protocol import chars, rules, textfile, validate, writer
from ..protocol.parse import parse
from ..protocol.paths import check_path, real_target
from ..security import masking as M
from ..security.secretfiles import is_secret_file
from .ask import Item, fence_for, read_files

MAX_SENDS = 6     # convert.max_sends（spec-convert 12 章）
RETRIES = 2       # convert.retries（spec-convert 5 章）
PREVIEW_LINES = 20


def _output_target(args, cfg) -> tuple[Path, str, Path]:
    """(ワークスペース, 出力の名前, 実パス)。出力は 1 つのファイルだけ（spec-convert 8.1）。"""
    out = Path(args.output)
    if not out.name or out.name in (".", ".."):
        raise E.UsageError("-o にはファイルの名前を指定してください")
    ws = out.parent.resolve() if str(out.parent) not in ("", ".") else Path.cwd().resolve()
    why = check_path(out.name)
    if why:
        raise E.UsageError(f"-o の名前が使えません: {why}")
    if is_secret_file(out.name, cfg.get("security.secret_files_allow") or []):
        raise E.NotAllowed(f"{out.name} は秘密の置き場所らしい名前なので書きません（spec-security 4.7）")
    if not ws.is_dir():
        raise E.UsageError(f"-o のフォルダがありません: {ws.name}")
    try:
        target = real_target(ws, out.name)
    except ValueError as e:
        raise E.UsageError(f"-o に書けません: {e}") from None
    return ws, out.name, target


def build_convert_prompt(request: str, items: list[Item], masker: M.Masker, out_name: str, tid: str,
                         problem: str | None = None) -> tuple[str, dict]:
    """方式 A の依頼（spec-convert 6.1）。戻り値は (本文, {AI に見せた名前: 送った中身（LF）})。"""
    for t, src in [(request, "request")] + [(it.text, it.source) for it in items]:
        try:
            masker.collect(t, src)
        except M.PlaceholderPresent:
            raise E.UsageError("入力に伏せ字の形（@@LLMC-MASK-）が元からあるので送れません（spec-security 4.4）") from None
    parts = [rules.header(tid), "", rules.text("convert", long=True), "", masker.mask(request, "request").text, ""]
    if problem:
        parts += [f"前の回答には次の問題がありました: {problem}", "同じ依頼について、出力のファイル全体をもう一度、書式を守って書いてください。", ""]
    names = ", ".join(it.name for it in items)
    if items:
        parts.append(f"入力: {names}（下の LLMC-CTX）")
    parts += [f"出力: {out_name} を 1 つだけ、base=new の全文で書いてください。",
              "- 出力のファイル以外は書かないでください（読み取り要求もしません）",
              "- ファイルをツールで作らず、テキストで書いてください", ""]
    sent = {}
    for it in items:
        body = masker.mask(it.text, it.source).text
        try:
            body = chars.encode(body)
        except chars.PlaceholderInSource:
            raise E.UsageError(f"{it.name} に ⟦U+ の形が元からあるので送れません（spec-file-protocol 9.7）") from None
        lines = body.count("\n") + (0 if body.endswith("\n") or not body else 1)
        f = fence_for(body)
        parts.append(f"{f}\nLLMC-CTX path=\"{it.name}\" sha={hashlib.sha256(it.raw).hexdigest()[:8]} "
                     f"lines={lines} masked={len(M.TOKEN_RE.findall(body))}\n{body.rstrip(chr(10))}\nLLMC-CTX-END path=\"{it.name}\"\n{f}")
        sent[it.name] = body
    parts += ["", rules.header(tid)]
    return "\n".join(parts), sent


def restore_output(lines: list[str], filler: str | None, masker: M.Masker, input_sources: set) -> tuple[str, list]:
    """受け取る側の戻し（spec-security 4.6 の順番）。伏せ字は、変換の入力が出どころのものだけ戻す（変換の例外）。"""
    restored, warns = chars.restore_lines(lines, filler)
    text = "\n".join(restored)
    good, bad = M.find_tokens(text)
    if bad:
        raise _Retry("E_MASK_MALFORMED", f"形の崩れた伏せ字があります: {bad[0]}。@@LLMC-MASK-NNNN@@ の形のまま書き写してください")
    for t in good:
        e = masker.table.by_token.get(t)
        if e is None:
            raise _Retry("E_UNKNOWN_MASK", f"存在しない伏せ字 {t} があります")
        if not (e.sources & input_sources):
            raise _Retry("E_MASK_MOVED", f"伏せ字 {t} は入力のファイルのものではありません。出力に書かないでください")
        text = text.replace(t, e.value)
    if chars.suspect_link_html(text):
        raise _Retry("E_LINK_HTML", "URL がリンクの HTML になっています。URL はそのまま書いてください")
    return text, warns


class _Retry(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def run_convert(args, cfg, log, run_id: str, out: console.Out) -> dict:
    from ..browser.markdown import segments
    from ..config import load_profile
    from ..runtime.keys import CtrlCAsKey
    from ..runtime.record import Sends
    from ..runtime.session import Runtime

    if getattr(args, "method", "text") not in ("text", "auto"):
        raise E.UsageError("M2 では方式 A（--method text）だけを使えます。script・download は M5 で作ります")
    site = args.site or cfg.get("default_site")
    cfg.check_site_allowed(site)
    prof = load_profile(site, cfg.paths)
    ws, out_name_user, target = _output_target(args, cfg)
    ext = Path(out_name_user).suffix.lower()
    if not validate.is_text_target(ext):
        raise E.UsageError(f"{ext or '拡張子の無い'} の出力は方式 A では作れません（バイナリは M5 の方式 C で作ります。spec-convert 3.2）")
    if target.exists() and not args.force:
        raise E.Exists(f"{out_name_user} が既にあります。上書きするなら --force を付けてください")  # 送る前に確かめる（8.1）
    items = read_files(args.input, cfg)
    request = args.request
    if not request:
        raise E.UsageError("要求の文がありません（llmc convert -i 入力 -o 出力 \"要求\"）")
    out_name = "output" + ext
    masker = M.Masker(M.builtin_rules(workspace=Path.cwd()))
    sends = Sends(cfg.paths)
    run_dir = cfg.paths.run_dir("convert", run_id)
    limit_out = int(prof["limits"]["max_output_chars"])
    input_sources = {it.source for it in items}

    with CtrlCAsKey() as keys, Runtime(cfg, "convert", log, wait_busy=args.wait_busy or 0) as rt:
        writer.recover(cfg.paths.journal, console.err)
        problem = None
        drv = None
        n_sends = 0
        for attempt in range(RETRIES + 1):
            tid = new_token()
            prompt, sent = build_convert_prompt(request, items, masker, out_name, tid, problem)
            if len(prompt) > int(prof["limits"]["max_input_chars"]):
                raise E.InputTooLarge(f"送る本文が {len(prompt):,} 文字で、上限を超えます")
            if args.dry_run:
                if not args.json:
                    out.write(prompt + "\n")
                return {"dry_run": True, "prompt": prompt, "chars": len(prompt)}
            if n_sends >= MAX_SENDS:
                break
            if drv is None:
                if not args.ignore_rate_limit:
                    sends.check_rate_limited(site)
                sends.check(cfg.get("limits.sends_per_hour"), cfg.get("limits.sends_per_day"))
                run_dir.mkdir(parents=True, exist_ok=True)
                if len(masker.table):
                    masker.table.save(run_dir / "masks.json")
                console.err("Edge を開いています…")
                drv = rt.browser(site)
                drv.keys = keys
                drv.open()
            elif len(masker.table):
                masker.table.save(run_dir / "masks.json")
            turn = run_dir / "turns" / f"{n_sends + 1:02d}"
            turn.mkdir(parents=True, exist_ok=True)
            (turn / "sent.txt").write_text(prompt, encoding="utf-8")  # 伏せ字にした後の本文（spec-convert 10.1）
            filler = drv.put(prompt)
            drv.send(tid, before_click=lambda: sends.record(site, run_id))
            n_sends += 1
            console.err(f"回答を待っています…（{n_sends} 回目）")
            res = drv.wait(tid, timeout=args.timeout)
            if res.cancelled:
                raise E.Cancelled("取り消しました（何も書いていません）")
            (turn / "answer.html").write_text(res.html or "", encoding="utf-8")
            prop = parse(segments(res.html or ""), tid, rev=rules.rev())
            log("parsed", kind=prop.kind, code=",".join(sorted(prop.error_codes()))[:80])
            try:
                text = _accept(prop, out_name, filler, masker, input_sources, ext, limit_out)
            except _Retry as r:
                # 省略が 2 回続いたら、出力の上限を超えたとみなして止める（spec-file-protocol 6.6）
                if r.code == "E_TOO_LARGE" or (r.code == "E_ELIDED" and problem and problem.startswith("E_ELIDED")):
                    raise E.TooLarge("出力が 1 回の回答の上限を超えたと見られます。入力を分けるか、M5 の方式 C を使ってください") from None
                problem = f"{r.code}: {r.message}"
                console.err(f"回答に問題がありました（{r.code}）。作り直しを頼みます")
                continue
            return _save(args, cfg, run_id, run_dir, ws, out_name_user, target, text, out, n_sends, res)
        raise E.ConvertFailed(f"作り直しを {RETRIES} 回頼んでも、使える出力になりませんでした（最後の問題: {problem}）")


def _accept(prop, out_name: str, filler, masker, input_sources: set, ext: str, limit_out: int) -> str:
    if prop.kind == "no_protocol":
        raise _Retry("E_NO_PROTOCOL", "書式（LLMC-PLAN・LLMC-FILE・LLMC-DONE）が見つかりません")
    if prop.kind == "truncated":
        raise _Retry("E_NO_DONE", "回答が途中で切れています。出力のファイル全体を最後まで書いてください")
    if prop.kind == "empty":
        raise _Retry("E_EMPTY", "出力のファイルがありません")
    if prop.kind == "invalid":
        if "E_ELIDED" in prop.error_codes():
            raise _Retry("E_ELIDED", "「...」で省略した行があります。省略せずに全体を書いてください")
        e = prop.errors[0]
        raise _Retry(e.code, e.message + (f"（{e.path}）" if e.path else ""))
    if prop.deletes or prop.reads or len(prop.files) != 1 or prop.files[0].path.lower() != out_name.lower():
        raise _Retry("E_PATH_DENIED", f"書けるのは {out_name} の 1 つだけです")
    f = prop.files[0]
    if f.base not in ("new", None):
        raise _Retry("E_STALE_BASE", f"{out_name} は新しいファイルなので base=new と書いてください")
    text, _warns = restore_output(f.lines, filler, masker, input_sources)
    if len(text) > limit_out:
        raise _Retry("E_TOO_LARGE", f"出力が {len(text):,} 文字で、上限 {limit_out:,} 文字を超えます")
    why = validate.check(text, ext)
    if why:
        raise _Retry("E_INVALID_OUTPUT", why)
    return text


def _save(args, cfg, run_id, run_dir, ws: Path, name: str, target: Path, text: str, out, n_sends: int, res) -> dict:
    orig_bytes = target.read_bytes() if target.exists() else None
    if orig_bytes is not None and not args.force:
        raise E.Exists(f"{name} が送信の後にできていました。上書きするなら --force を付けてください")
    info = textfile.detect(orig_bytes, name) if orig_bytes is not None else None
    if args.encoding or args.newline:
        enc = args.encoding or (info.encoding if info and info.kind == "text" else textfile.new_file_format(name)[0])
        nl = {"lf": "\n", "crlf": "\r\n"}.get(args.newline or "", None) or (info.newline if info else None) \
            or textfile.new_file_format(name)[1]
        info = textfile.TextInfo("text", enc, nl, True, None)
    try:
        data = textfile.render(text.split("\n"), name, info)
    except textfile.EncodeError as e:
        raise E.UsageError(f"出力を書く文字コードで表せない文字があります（{e}）。--encoding utf-8 を指定してください") from None
    if console.interactive(args.non_interactive):
        head = text.split("\n")[:PREVIEW_LINES]
        console.err("---- 出力の先頭 ----\n" + "\n".join(head) + ("\n…" if text.count("\n") >= PREVIEW_LINES else "") + "\n----")
    if orig_bytes == data:
        console.err(f"{name} は変わりませんでした")
        return {"output": str(target), "changed": False, "sends": n_sends}
    ch = writer.Change(name, target, data, orig=orig_bytes, existed=orig_bytes is not None)
    try:
        writer.apply([ch], journal_dir=cfg.paths.journal, run_dir=run_dir, run_id=run_id, workspace=ws)
    except writer.WriteFailed as e:
        raise E.WriteError(str(e)) from None
    (run_dir / "result.json").write_text(json.dumps({"output": name, "bytes": len(data), "sends": n_sends}), encoding="utf-8")
    console.err(f"{name} に書きました（{len(data):,} バイト。llmc undo で戻せます）")
    return {"output": str(target), "output_bytes": len(data), "method": "text", "sends": n_sends,
            "conversation": res.conversation_url, "changed": True}


def run_undo(args, cfg, log) -> dict:
    from ..runtime.session import Runtime
    with Runtime(cfg, "undo", log, wait_busy=args.wait_busy or 0):
        writer.recover(cfg.paths.journal, console.err)
        j = writer.last_done(cfg.paths.journal)
        if j is None:
            raise E.UsageError("戻せる書き込みがありません")
        try:
            files = writer.undo(j, force=args.force)
        except writer.WriteFailed as e:
            raise E.WriteError(str(e)) from None
        console.err("戻しました: " + ", ".join(files))
        return {"undone": files, "run": j.run_id}
