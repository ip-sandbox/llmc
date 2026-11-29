"""`llmc ask`（spec-shell-integration 6 章）。M1: 単発の往復。ファイルは書かない。"""
from __future__ import annotations

import hashlib
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .. import errors as E
from ..io import console
from ..paths import new_token
from ..security import masking as M
from ..security.secretfiles import is_secret_file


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
    """spec-file-protocol 9.1 の判定（BOM、UTF-8、cp932）。"""
    if b"\x00" in b[:8192]:
        raise E.UsageError("バイナリのファイルは送れません")
    if b.startswith(b"\xef\xbb\xbf"):
        return b[3:].decode("utf-8")
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        return b.decode("cp932", errors="replace")


def read_inputs(args, cfg) -> list[Item]:
    items: list[Item] = []
    allow = cfg.get("security.secret_files_allow") or []
    for i, p in enumerate(args.input or [], 1):
        path = Path(p)
        if is_secret_file(path.resolve(), allow):
            raise E.NotAllowed(f"{path.name} は秘密の置き場所らしいファイルなので送りません（spec-security 4.7。"
                               "送る場合は config.yaml の security.secret_files_allow に書いてください）")
        try:
            b = path.read_bytes()
        except OSError as e:
            raise E.UsageError(f"{path} を読めません: {e.strerror}") from None
        items.append(Item(name=f"input{i}{path.suffix or '.txt'}", text=decode_file(b), raw=b, source=f"file:{path.name}"))
    if args.run:
        items.append(run_command(args.run, args))
    return items


def run_command(cmd: str, args) -> Item:
    """`--run`: シェルを通さずにコマンドを実行し、その出力を入力にする（spec-shell-integration 6 章）。"""
    console.err(f"実行します: {cmd}")
    try:
        r = subprocess.run(cmd, shell=bool(args.run_shell), capture_output=True, timeout=args.run_timeout, stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        raise E.UsageError(f"コマンドが見つかりません: {cmd}") from None
    except subprocess.TimeoutExpired:
        raise E.UsageError(f"コマンドが {args.run_timeout} 秒で終わりませんでした") from None
    out, _ = console.decode_input(r.stdout)
    err, _ = console.decode_input(r.stderr)
    text = out + (("\n--- stderr ---\n" + err) if err.strip() else "") + f"\n--- 終了コード {r.returncode} ---\n"
    return Item(name="run.txt", text=text, raw=r.stdout + r.stderr, source="exec")


def fence_for(text: str) -> str:
    longest = 0
    cur = 0
    for ch in text:
        cur = cur + 1 if ch == "`" else 0
        longest = max(longest, cur)
    return "`" * max(4, longest + 1)


def build_prompt(request: str, items: list[Item], masker: M.Masker) -> Prompt:
    """要求の文と入力を組み立て、最後にマスキングをかける（spec-security 4.1）。"""
    tid = new_token()
    total, rules = 0, {}

    def mask(s: str, source: str) -> str:
        nonlocal total
        try:
            r = masker.mask(s, source)
        except M.PlaceholderPresent:
            raise E.UsageError("入力に伏せ字の形（@@LLMC-MASK-）が元からあるので送れません（spec-security 4.4）") from None
        total += r.count
        for k, v in r.rules.items():
            rules[k] = rules.get(k, 0) + v
        return r.text

    parts = [mask(request, "request")]
    if items:
        parts.append("\n下の LLMC-CTX の行から LLMC-CTX-END の行までが、入力のファイルです。")
        for it in items:
            body = mask(it.text, it.source)
            sha = hashlib.sha256(it.raw).hexdigest()[:8]
            lines = body.count("\n") + (0 if body.endswith("\n") or not body else 1)
            n_masked = sum(1 for _ in M.TOKEN_RE.finditer(body))
            f = fence_for(body)
            parts.append(f"{f}\nLLMC-CTX path=\"{it.name}\" sha={sha} lines={lines} masked={n_masked}\n"
                         f"{body.rstrip(chr(10))}\nLLMC-CTX-END path=\"{it.name}\"\n{f}")
    parts.append(f"\n（llmc のターン ID: {tid}）")
    return Prompt(text="\n".join(parts), tid=tid, masked=total, rules=rules)


def unmask(text: str, table: M.MaskTable) -> str:
    """`--unmask`: 要求の文と入力が出どころの伏せ字を戻す（spec-security 4.6）。"""
    def rep(m):
        e = table.by_token.get(m.group(0))
        return e.value if e else m.group(0)
    return M.TOKEN_RE.sub(rep, text)


def run_ask(args, cfg, log, run_id: str, out: console.Out) -> dict:
    from ..runtime.keys import CtrlCAsKey
    from ..runtime.record import Sends
    from ..runtime.session import Runtime

    site = args.site or cfg.get("default_site")
    cfg.check_site_allowed(site)
    is_tty = console.interactive(args.non_interactive)

    request = args.request
    stdin = console.read_stdin(args.input_encoding or cfg.get("io.input_encoding"))
    items = read_inputs(args, cfg)
    warnings: list = []
    if stdin is not None:
        text, enc = stdin
        if request == "-":
            first, _, rest = text.partition("\n")
            request, text = first, rest
        if text.strip():
            if console.looks_lossy(text):
                warnings.append({"code": E.W.STDIN_LOSSY.value, "message": "PowerShell 5.1 のパイプで日本語が失われた可能性"})
                console.err("PowerShell 5.1 のパイプで日本語が失われた可能性があります。-i でファイルを渡すか、"
                            "$OutputEncoding を UTF-8 にしてください（llmc setup-shell で手順を示します）")
            items.insert(0, Item(name="stdin.txt", text=text, raw=text.encode("utf-8"), source="request"))
    if not request or request == "-":
        raise E.UsageError("要求の文がありません（llmc ask \"質問\"）")

    from ..config import load_profile
    prof = load_profile(site, cfg.paths)
    masker = M.Masker(M.builtin_rules(workspace=Path.cwd()))
    prompt = build_prompt(request, items, masker)
    limit = int(prof["limits"]["max_input_chars"])
    if len(prompt.text) > limit:
        raise E.InputTooLarge(f"送る本文が {len(prompt.text):,} 文字で、上限 {limit:,} 文字を超えます")
    log("prompt_built", chars=len(prompt.text), inputs=len(items), masked=prompt.masked)
    if prompt.masked:
        console.err(f"{prompt.masked} か所を伏せ字にしました（" + "、".join(f"{k} {v}" for k, v in sorted(prompt.rules.items())) + "）")

    run_dir = cfg.paths.run_dir("ask", run_id)
    if args.dry_run:
        if not args.json:
            out.write(prompt.text + "\n")
        return {"status": "ok", "dry_run": True, "prompt": prompt.text, "chars": len(prompt.text), "masked": prompt.masked,
                "warnings": warnings}

    sends = Sends(cfg.paths)
    if not args.ignore_rate_limit:
        sends.check_rate_limited(site)
    sends.check(cfg.get("limits.sends_per_hour"), cfg.get("limits.sends_per_day"))

    with Runtime(cfg, "ask", log, wait_busy=args.wait_busy or 0) as rt:
        console.err("Edge を開いています…")
        drv = rt.browser(site)
        info = drv.open()
        if info.get("relogin"):
            warnings.append({"code": E.W.RELOGIN.value, "message": "サインインのボタンを押しました"})
        drv.new_chat()
        drv.put(prompt.text)
        sends.record(site, run_id)  # 送信のボタンを押す前に記録する（spec-runtime 6 章）
        drv.send(prompt.tid)
        log("sent", chars=len(prompt.text))
        console.err("回答を待っています…（Ctrl+C で取り消し）" if is_tty else "回答を待っています…")
        try:
            with CtrlCAsKey() as keys:
                res = drv.wait(prompt.tid, keys=keys, timeout=args.timeout)
        except E.RateLimited:
            sends.mark_rate_limited(site)
            raise
        log("answer", method=res.extract_method, seconds=res.seconds, chars=len(res.text), cancelled=res.cancelled)
    if prompt.masked:
        run_dir.mkdir(parents=True, exist_ok=True)
        masker.table.save(run_dir / "masks.json")
    text = res.text
    if args.unmask:
        text = unmask(text, masker.table)
    if args.extract == "code":
        text = extract_code(res.html, text)
    warnings += res.warnings
    if res.cancelled:
        out.write(text.rstrip("\n") + "\n")
        raise E.Cancelled("取り消しました（途中までの回答を出しました）")
    if not args.json:
        out.write(text.rstrip("\n") + "\n")
    return {"status": "ok", "answer": text, "conversation_url": res.conversation_url, "extract_method": res.extract_method,
            "seconds": res.seconds, "sends": 1, "warnings": warnings, "site": site}


def extract_code(html: str | None, text: str) -> str:
    """回答のコードブロックだけ（FR-UC2-08）。コピーの HTML の <pre> を優先し、無ければ Markdown のフェンス。"""
    import html as H
    import re
    blocks = []
    if html:
        for m in re.finditer(r"<pre[^>]*>(.*?)</pre>", html, re.S | re.I):
            inner = re.sub(r"<br\s*/?>", "\n", m.group(1), flags=re.I)
            blocks.append(H.unescape(re.sub(r"<[^>]+>", "", inner)).strip("\n"))
    if not blocks:
        blocks = [m.group(1).strip("\n") for m in re.finditer(r"^```[^\n]*\n(.*?)^```", text, re.S | re.M)]
    return "\n----\n".join(blocks)


def cleanup_run_dir(cfg, run_id: str) -> None:
    d = cfg.paths.run_dir("ask", run_id)
    if d.exists() and not any(d.iterdir()):
        shutil.rmtree(d, ignore_errors=True)

