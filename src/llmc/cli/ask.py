"""`llmc ask`（spec-shell-integration 6 章）。M1: 単発の往復。ファイルは書かない。"""
from __future__ import annotations

import hashlib
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .. import errors as E
from ..io import console
from ..paths import new_token
from ..security import masking as M
from ..security.secretfiles import is_secret_file

UNMASK_SOURCES = ("request", "file:")   # --unmask で戻す出どころ（spec-security 4.6。exec は戻さない）


@dataclass
class Item:
    name: str            # AI に見せる名前（input1.txt など。利用者のパスは送らない）
    text: str
    raw: bytes
    source: str          # マスクの出どころ（spec-security 4.5）


@dataclass
class Prompt:
    text: str
    tid: str
    masked: int
    rules: dict = field(default_factory=dict)


def decode_file(b: bytes) -> str:
    """spec-file-protocol 9.1 の判定（BOM → NUL → UTF-8 → cp932。厳密に復号できなければ送らない）。"""
    try:
        return console.decode_bytes(b, 932, strict=True)[0]
    except console.UndecodableInput as e:
        if str(e) == "バイナリ":
            raise E.UsageError("バイナリのファイルは送れません") from None
        raise E.UsageError("文字コードを判定できないファイルは送れません（UTF-8・UTF-16・cp932 に対応）") from None
    except UnicodeDecodeError:
        raise E.UsageError("BOM の文字コードとして読めないファイルは送れません") from None


def read_files(paths: list[str], cfg) -> list[Item]:
    items: list[Item] = []
    allow = cfg.get("security.secret_files_allow") or []
    for i, p in enumerate(paths or [], 1):
        path = Path(p)
        if is_secret_file(path.resolve(), allow):
            raise E.NotAllowed(f"{path.name} は秘密の置き場所らしいファイルなので送りません（spec-security 4.7。"
                               "送る場合は config.yaml の security.secret_files_allow に書いてください）")
        try:
            b = path.read_bytes()
        except OSError as e:
            raise E.UsageError(f"{path.name} を読めません: {e.strerror}") from None
        items.append(Item(name=f"input{i}{path.suffix or '.txt'}", text=decode_file(b), raw=b, source=f"file:{path.name}"))
    return items


def run_command(cmd: str, args, keys) -> Item:
    """`--run`: コマンドを専用のジョブで実行し、その出力を入力にする（spec-shell-integration 6 章）。"""
    from ..runtime.execjob import run
    console.err(f"実行します: {cmd}")
    try:
        r = run(cmd, shell=bool(args.run_shell), timeout=args.run_timeout, keys=keys)
    except FileNotFoundError:
        raise E.UsageError(f"コマンドが見つかりません: {cmd}") from None
    if r.cancelled:
        raise E.Cancelled("取り消しました（まだ送っていません）")
    if r.timed_out:
        raise E.UsageError(f"コマンドが {args.run_timeout:g} 秒で終わりませんでした（--run-timeout で延ばせます）")
    out, _ = console.decode_input(r.stdout)
    err, _ = console.decode_input(r.stderr)
    text = out + (("\n--- stderr ---\n" + err) if err.strip() else "") + f"\n--- 終了コード {r.returncode} ---\n"
    return Item(name="run.txt", text=text, raw=r.stdout + r.stderr, source="exec")


def fence_for(text: str) -> str:
    longest = cur = 0
    for ch in text:
        cur = cur + 1 if ch == "`" else 0
        longest = max(longest, cur)
    return "`" * max(4, longest + 1)


def build_prompt(request: str, items: list[Item], masker: M.Masker) -> Prompt:
    """要求の文と入力を組み立て、最後にマスキングをかける（spec-security 4.1）。
    すべての部分で値を集めてから（collect）伏せる（mask）。後の部分で見つかった値が、先の部分にあっても伏せるため。"""
    tid = new_token()
    parts_src = [(request, "request")] + [(it.text, it.source) for it in items]
    try:
        for text, src in parts_src:
            masker.collect(text, src)
    except M.PlaceholderPresent:
        raise E.UsageError("入力に伏せ字の形（@@LLMC-MASK-）が元からあるので送れません（spec-security 4.4）") from None
    total, rules = 0, {}

    def mask(s: str, source: str) -> str:
        nonlocal total
        r = masker.mask(s, source)
        total += r.count
        for k, v in r.rules.items():
            rules[k] = rules.get(k, 0) + v
        return r.text

    # ターン ID は冒頭と末尾の両方に書く（長いメッセージは画面で折りたたまれるため。spec-browser-driver 5.1）
    parts = [f"このターンの ID: {tid}", "", mask(request, "request")]
    if items:
        parts.append("\n下の LLMC-CTX の行から LLMC-CTX-END の行までが、入力のファイルです。")
        for it in items:
            body = mask(it.text, it.source)
            sha = hashlib.sha256(it.raw).hexdigest()[:8]
            lines = body.count("\n") + (0 if body.endswith("\n") or not body else 1)
            n_masked = len(M.TOKEN_RE.findall(body))
            f = fence_for(body)
            parts.append(f"{f}\nLLMC-CTX path=\"{it.name}\" sha={sha} lines={lines} masked={n_masked}\n"
                         f"{body.rstrip(chr(10))}\nLLMC-CTX-END path=\"{it.name}\"\n{f}")
    parts.append(f"\nこのターンの ID: {tid}")
    return Prompt(text="\n".join(parts), tid=tid, masked=total, rules=rules)


def unmask(text: str, table: M.MaskTable) -> str:
    """`--unmask`: 要求の文と入力のファイルが出どころの伏せ字を戻す（spec-security 4.6。--run の出力は戻さない）。"""
    def rep(m):
        e = table.by_token.get(m.group(0))
        if e and any(s == "request" or s.startswith("file:") for s in e.sources):
            return e.value
        return m.group(0)
    return M.TOKEN_RE.sub(rep, text)


def _read_stdin(args, cfg, out: console.Out):
    if args.no_stdin:
        return None
    return console.read_stdin(args.input_encoding or cfg.get("io.input_encoding"))


def run_ask(args, cfg, log, run_id: str, out: console.Out) -> dict:
    from ..config import load_profile
    from ..runtime.keys import CtrlCAsKey
    from ..runtime.record import Sends
    from ..runtime.session import Runtime

    site = args.site or cfg.get("default_site")
    cfg.check_site_allowed(site)
    prof = load_profile(site, cfg.paths)
    is_tty = console.interactive(args.non_interactive)

    request = args.request
    items = read_files(args.input, cfg)
    stdin = _read_stdin(args, cfg, out)
    if stdin is not None:
        text, _enc, raw = stdin
        if request == "-":
            first, _, rest = text.partition("\n")
            request, text = first, rest
        if text.strip():
            if console.looks_lossy(text):
                out.warnings.append({"code": E.W.STDIN_LOSSY.value, "message": "PowerShell 5.1 のパイプで日本語が失われた可能性"})
                console.err("PowerShell 5.1 のパイプで日本語が失われた可能性があります。-i でファイルを渡すか、"
                            "$OutputEncoding を UTF-8 にしてください")
            items.insert(0, Item(name="stdin.txt", text=text, raw=raw, source="request"))
    if not request or request == "-":
        raise E.UsageError("要求の文がありません（llmc ask \"質問\"）")

    masker = M.Masker(M.builtin_rules(workspace=Path.cwd()))
    sends = Sends(cfg.paths)
    run_dir = cfg.paths.run_dir("ask", run_id)
    # 起動から終わりまで Ctrl+C をキーとして読む（Playwright のドライバに OS の Ctrl+C を届かせない。spec-runtime 5 章）
    with CtrlCAsKey() as keys, Runtime(cfg, "ask", log, wait_busy=args.wait_busy or 0) as rt:
        if args.run:
            items.append(run_command(args.run, args, keys))  # ロックとジョブの中で動かす
        req = request
        if args.extract == "code":  # 言語名つきのフェンスはコピーの HTML が崩れる（PoC-3）
            req = request + "\n\nコードは、言語名を書かないフェンス（``` だけの行）で囲んでください。"
        prompt = build_prompt(req, items, masker)
        limit = int(prof["limits"]["max_input_chars"])
        if len(prompt.text) > limit:
            raise E.InputTooLarge(f"送る本文が {len(prompt.text):,} 文字で、上限 {limit:,} 文字を超えます")
        log("prompt_built", chars=len(prompt.text), inputs=len(items), masked=prompt.masked)
        if prompt.masked:
            console.err(f"{prompt.masked} か所を伏せ字にしました（" + "、".join(f"{k} {v}" for k, v in sorted(prompt.rules.items())) + "）")
        if args.dry_run:
            if not args.json:
                out.write(prompt.text + "\n")
            return {"dry_run": True, "prompt": prompt.text, "chars": len(prompt.text), "masked": prompt.masked}

        if not args.ignore_rate_limit:
            sends.check_rate_limited(site)
        sends.check(cfg.get("limits.sends_per_hour"), cfg.get("limits.sends_per_day"))
        if len(masker.table):  # 送る前に保存する。保存できなければ送らない（spec-security 4.5）
            run_dir.mkdir(parents=True, exist_ok=True)
            masker.table.save(run_dir / "masks.json")

        console.err("Edge を開いています…")
        drv = rt.browser(site)
        drv.keys = keys
        info = drv.open()
        if info.get("relogin"):
            out.warnings.append({"code": E.W.RELOGIN.value, "message": "サインインのボタンを押しました"})
        drv.put(prompt.text)
        sent = drv.send(prompt.tid, before_click=lambda: sends.record(site, run_id))  # 押す前に記録（spec-runtime 6 章）
        if not sent["by_id"]:
            out.warnings.append({"code": E.W.TID_NOT_FOUND.value, "message": "画面にターン ID が見えず、最後のメッセージを使いました"})
        log("sent", chars=len(prompt.text), by_id=sent["by_id"])
        console.err("回答を待っています…（Ctrl+C で取り消し）" if is_tty else "回答を待っています…")
        try:
            res = drv.wait(prompt.tid, timeout=args.timeout)
        except E.RateLimited:
            sends.mark_rate_limited(site)
            raise
        log("answer", method=res.extract_method, seconds=res.seconds, chars=len(res.text), cancelled=res.cancelled)

    out.warnings.extend(res.warnings)
    if args.extract == "code":
        if not res.code_blocks:
            raise E.NoCodeBlock("回答にコードブロックがありません")
        text = "\n----\n".join(res.code_blocks)
    else:
        text = res.text
    if args.unmask:  # 取り出した後に戻す
        text = unmask(text, masker.table)
    if res.cancelled:
        if not args.json:
            out.write(text.rstrip("\n") + "\n")
        raise E.Cancelled("取り消しました（途中までの回答を出しました）",
                          detail={"partial": {"answer": text, "complete": False, "extract_method": res.extract_method}})
    if not args.json:
        out.write(text.rstrip("\n") + "\n")
    return {"answer": text, "conversation_url": res.conversation_url, "extract_method": res.extract_method,
            "seconds": res.seconds, "sends": 1, "site": site}


def cleanup_run_dir(cfg, run_id: str) -> None:
    d = cfg.paths.run_dir("ask", run_id)
    if d.exists() and not any(d.iterdir()):
        shutil.rmtree(d, ignore_errors=True)
