"""対話のセッション（spec-tui）。`llmc` を引数なしで起動したとき。

画面の操作は Chat に、入力は InputBox に、表示は View に任せる（テストでは架空のものに差し替える）。
"""
from __future__ import annotations

import re
import shlex
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from .. import __version__
from .. import errors as E
from ..browser.markdown import Segment, to_markdown
from ..io import console
from ..loop import prompt as P
from ..paths import new_run_id, new_token
from ..protocol import accept as AC
from ..protocol import rules, textfile, writer
from ..protocol.parse import parse
from ..protocol.paths import ALWAYS_DENY, check_path, matches, norm_path, path_key, real_target
from ..security import masking as M
from ..security.secretfiles import is_secret_file
from . import history as H
from .view import diff_lines

LONG_EVERY = 5          # 長い規則を付けるターンの間隔（5.1）
MAX_READ_DEPTH = 3      # 読み取りの返答から続く読み取りの回数の上限
COMMANDS = [
    ("/help", "コマンドとキーの一覧"), ("/new", "新しいチャット"), ("/chats", "会話の履歴の一覧"),
    ("/resume", "履歴の会話を続ける"), ("/run", "コマンドの出力を入力にする（/run <コマンド> -- <要求>）"),
    ("/paste", "クリップボードを入力にする"), ("/undo", "直前の書き出しを戻す"), ("/login", "ログインし直す"),
    ("/browser", "ブラウザを閉じる（/browser close）"), ("/convert", "llmc convert と同じ"), ("/loop", "llmc loop と同じ"),
    ("/quit", "終わる"),
]
SITE_LABELS = {"copilot-m365": "Microsoft 365 Copilot（組織）", "copilot-consumer": "Copilot（個人）"}
MENTION_RE = re.compile(r'(?<!\S)@(?:"([^"\n]+)"|([^\s"]+))')
HINTS = {
    "LoginRequired": "/login でログインし直してください",
    "InputTooLarge": "付けたファイルを減らしてください",
    "BrowserCrashed": "次の送信でブラウザを開き直します",
    "Timeout": "もう一度送るか、/new で新しいチャットにしてください",
    "SelectorMissing": "画面が変わった可能性があります。/browser close のあと、もう一度送ってください",
    "RateLimited": "サイトの利用の上限です。時間をおいてください",
    "LocalLimit": "config.yaml の limits で上限を変えられます",
}


@dataclass
class Attach:
    """次のターンに付ける入力（spec-tui 6.1）。"""
    kind: str            # file / paste / run
    rel: str             # AI に見せる名前（file は作業フォルダからの相対パス）
    raw: bytes
    text: str
    source: str          # 伏せ字の出どころ
    info: object = None
    note: str = ""       # 送ったものの控えに出す名前（「書き出した」など）

    @property
    def n_lines(self) -> int:
        t = self.text.rstrip("\n")
        return t.count("\n") + 1 if t else 0


@dataclass
class ChatAnswer:
    text: str
    segments: list
    filler: str | None
    conversation_url: str | None
    cancelled: bool = False
    seconds: float = 0.0
    method: str = ""
    warnings: list = field(default_factory=list)


class BrowserChat:
    """Session の Chat を、画面の操作（Driver）でつなぐ。"""

    def __init__(self, rt, site: str, keys, sends, run_id: str):
        self.rt, self.site, self.sends, self.run_id = rt, site, sends, run_id
        self.drv = rt.browser(site)
        self.drv.keys = keys
        self.relogin = bool(self.drv.open().get("relogin"))

    def new_chat(self) -> None:
        self.drv.new_chat()

    def open_conversation(self, url: str) -> None:
        self.drv.open_conversation(url)

    def recheck(self, url: str | None) -> None:
        """しばらく使っていなかったら、ページを読み直してログインを確かめる（spec-auth）。"""
        self.drv.open()
        if url:
            self.drv.open_conversation(url)

    def ask(self, prompt: str, tid: str, on_progress=None) -> ChatAnswer:
        from ..browser.markdown import segments
        filler = self.drv.put(prompt)
        self.drv.send(tid, before_click=lambda: self.sends.record(self.site, self.run_id))
        try:
            res = self.drv.wait(tid, on_progress=on_progress)
        except E.RateLimited:
            self.sends.mark_rate_limited(self.site)
            raise
        segs = segments(res.html) if res.html else []
        if not segs and res.text:
            segs = [Segment("text", res.text)]
        return ChatAnswer(text=res.text or "", segments=segs, filler=filler, conversation_url=res.conversation_url,
                          cancelled=res.cancelled, seconds=res.seconds, method=res.extract_method, warnings=res.warnings)


def split_mentions(text: str, is_file=lambda p: True) -> tuple[str, list[str], list[str]]:
    """`@パス` を取り出す。要求の文には、@ を外したパスを残す（「見て src/a.py」と読めるように）。
    is_file(パス) が偽のもの（`@property` など）は、ファイルとして扱わずに文のまま残す。(文, ファイル, 残したもの)"""
    paths: list[str] = []
    kept: list[str] = []

    def rep(m):
        p = m.group(1) or m.group(2)
        if not is_file(p):
            kept.append(m.group(0))
            return m.group(0)
        paths.append(p)
        return p
    return MENTION_RE.sub(rep, text), paths, kept


def split_args(s: str) -> list[str]:
    """/convert・/loop の引数。Windows のパスの \\ をそのまま残す（引用符だけ外す）。"""
    out = []
    for t in shlex.split(s, posix=False):
        if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'":
            t = t[1:-1]
        out.append(t)
    return out


def fence_for(text: str) -> str:
    longest = cur = 0
    for ch in text:
        cur = cur + 1 if ch == "`" else 0
        longest = max(longest, cur)
    return "`" * max(4, longest + 1)


class Session:
    def __init__(self, cfg, log, run_id: str, view, inp, chat_factory, *, workspace: Path, site: str, prof: dict,
                 sends, rt=None, out=None):
        self.cfg, self.log, self.run_id, self.view, self.inp = cfg, log, run_id, view, inp
        self.chat_factory = chat_factory
        self.ws = Path(workspace)
        self.site, self.prof, self.sends, self.rt = site, prof, sends, rt
        self.out = out
        self.masker = M.Masker(M.builtin_rules(workspace=self.ws))
        self.run_dir = cfg.paths.run_dir("session", run_id)
        self.secret_allow = cfg.get("security.secret_files_allow") or []
        self.protect = list(cfg.get("chat.protect") or [])
        self.chat = None
        self.pending: list[Attach] = []
        self.ctrl_c_at = 0.0
        self.last_used = time.time()
        self.turn_no = 0
        self.wrote = False
        self._listing: list = []
        self.write_ids: list[str] = [run_id]   # このセッションの書き込みの run ID の先頭（/undo で戻せるもの）
        self._reset_conversation()

    # ------------------------------------------------------------ 会話の状態

    def _reset_conversation(self) -> None:
        self.conv: H.Conversation | None = None
        self.rules_on = False        # 書式の規則を付けるか（5.1）
        self.rules_turns = 0
        self.seen: dict = {}         # path_key → full（この会話で AI に全文を見せたファイル）
        self.dirty: set = set()      # 書き出した・戻したファイル（次のターンに付け直す）
        self.reopen_url: str | None = None
        self.need_new = self.chat is not None   # ブラウザが開いていれば、次の送信で新しいチャットを開く

    def _page_moved(self) -> None:
        """/convert・/loop・/login がページを動かしたので、次の送信の前に会話を開き直す。"""
        if self.conv is not None and self.conv.url:
            self.reopen_url = self.conv.url
        elif self.chat is not None:
            self.need_new = True

    def _browser_lost(self) -> None:
        if self.rt is not None:
            self.rt.close_browser()
        self.chat = None
        self.need_new = False
        self.reopen_url = self.conv.url if self.conv is not None else None

    # ------------------------------------------------------------ 繰り返し（2 章）

    def status(self) -> str:
        if self.conv is None or not self.conv.turns:
            conv = "新しいチャット" if self.reopen_url is None else "続き（開き直します）"
        else:
            conv = f"続き {len(self.conv.turns)} ターン"
        now = time.time()
        lt = time.localtime(now)
        midnight = now - (lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec)
        try:
            day = len(self.sends._times(midnight))
            hour = len(self.sends._times(now - 3600))
        except Exception:  # noqa: BLE001
            day = hour = 0
        lim = self.cfg.get("limits.sends_per_hour")
        s = f"{conv} · 送信 今日 {day}・1 時間 {hour}" + (f"/{lim}" if lim else "")
        s += " · ブラウザ " + ("開" if self.chat is not None else "閉")
        if len(self.masker.table):
            s += f" · 伏せ字 {len(self.masker.table)}"
        if self.pending:
            s += f" · 付けたもの {len(self.pending)}"
        return s

    def run(self) -> None:
        self.view.banner(__version__, SITE_LABELS.get(self.site, self.site), str(self.ws))
        while True:
            try:
                text = self.inp.read(self.status())
            except KeyboardInterrupt:
                if time.time() - self.ctrl_c_at < 2:
                    break
                self.ctrl_c_at = time.time()
                self.view.info("もう一度 Ctrl+C で終わります")
                continue
            except EOFError:
                break
            if not text.strip():
                continue
            if self.handle(text) == "quit":
                break

    def handle(self, text: str) -> str | None:
        """1 つの入力を処理する。エラーは示して続ける（2.2）。"""
        try:
            if text.startswith("/"):
                return self.command(text)
            self.turn(text)
        except E.LlmcError as e:
            self.show_error(e)
        except KeyboardInterrupt:
            self.view.info("取り消しました")
        except Exception as e:  # noqa: BLE001
            self.view.error(f"想定していないエラーです（{type(e).__name__}）", hint="セッションは続けます")
            self.log("session_error", kind=type(e).__name__)
        return None

    def show_error(self, e: E.LlmcError) -> None:
        if isinstance(e, (E.BrowserCrashed, E.DaemonError)):   # 常駐プロセスを失ったときも、次の送信でつなぎ直す
            self._browser_lost()
        if isinstance(e, E.Cancelled):
            self.view.info(e.message)
            return
        self.view.error(e.message, e.code, HINTS.get(e.code))

    # ------------------------------------------------------------ 入力のファイル（6.1）

    def _mention_is_file(self, given: str) -> bool:
        """`@` の後ろが作業フォルダの中にある（ものらしい）か。`@property` や `@types/node` を文のまま送るため。
        秘密の置き場所らしいファイルなどは真にして、load_file で理由を示して断る。"""
        rel = norm_path(given)
        if check_path(rel):
            return "/" in rel or "\\" in given or ".." in rel   # ../x などは、断る理由を示す
        try:
            return (self.ws / rel).exists()
        except OSError:
            return False

    def load_file(self, given: str) -> Attach:
        rel = norm_path(given)
        why = check_path(rel)
        if why:
            raise E.UsageError(f"{given}: 作業フォルダの中のファイルを、相対パスで書いてください（{why}）")
        if matches(rel, ALWAYS_DENY) or is_secret_file(rel, self.secret_allow):
            raise E.NotAllowed(f"{given} は秘密の置き場所らしいファイルなので送りません（spec-security 4.7）")
        try:
            p = real_target(self.ws, rel, for_write=False)
        except ValueError as e:
            raise E.UsageError(f"{given}: {e}") from None
        if not p.is_file():
            raise E.UsageError(f"{given} が見つかりません")
        root = self.cfg.paths.root.resolve()
        if root == p.resolve() or root in p.resolve().parents:
            raise E.NotAllowed(f"{given} は llmc のデータの中のファイルなので送りません")
        try:
            raw = p.read_bytes()
        except OSError as e:
            raise E.UsageError(f"{given} を読めません: {e.strerror}") from None
        info = textfile.detect(raw, rel)
        if info.kind != "text":
            raise E.UsageError(f"{given} はテキストのファイルではないので送れません")
        return Attach("file", rel, raw, info.text or "", P.source_of(rel), info)

    # ------------------------------------------------------------ 送るもの（6 章）

    def build(self, request: str, attaches: list[Attach], tid: str, denied: list | None = None) -> tuple[str, str]:
        """(送る本文, 履歴に残す本文（規則を除く）)"""
        long = self.rules_turns % LONG_EVERY == 0
        head = []
        if self.rules_on:
            head = [P.Part(rules.header(tid) + "\n\n" + rules.text("chat", long=long) + "\n\n# 依頼\n", None)]
        else:
            head = [P.Part(f"このターンの ID: {tid}\n\n", None)]
        body = [P.Part(request, "request")]
        if attaches or denied:
            body.append(P.Part("\n\n下の LLMC-CTX の行から LLMC-CTX-END の行までが、送ったファイルです"
                               "（path は作業フォルダからの相対パス）。\n", None))
        for a in attaches:
            if a.kind == "file":
                body += P.ctx_parts(P.CtxFile(a.rel, a.raw, a.info))
            else:
                f = fence_for(a.text)
                body += [P.Part(f"{f}\nLLMC-CTX path=\"{a.rel}\" sha={P.sha8(a.raw)} lines={a.n_lines} masked={{MASKED}}\n", None),
                         P.Part(a.text.rstrip("\n"), a.source),
                         P.Part(f"\nLLMC-CTX-END path=\"{a.rel}\"\n{f}\n", None)]
        for rel, reason in denied or []:
            body.append(P.denied_part(rel, reason))
        tail = [P.Part(f"\nこのターンの ID: {tid}", None)]
        asm = P.Assembler(self.masker)
        whole = P.finalize_masked_counts(asm.build(head + body + tail))
        kept = P.finalize_masked_counts(asm.build(body))
        return whole, kept

    def _check_limits(self) -> None:
        self.sends.check_rate_limited(self.site)
        self.sends.check(self.cfg.get("limits.sends_per_hour"), self.cfg.get("limits.sends_per_day"))

    def turn(self, text: str, extra: list[Attach] | None = None, denied: list | None = None, depth: int = 0,
             note: str = "") -> None:
        request, mentions, kept = split_mentions(text, self._mention_is_file)
        for k in kept:
            self.view.info(f"{k} はファイルとして見つからないので、文のまま送ります")
        attaches = [self.load_file(m) for m in mentions] + list(extra or []) + self.pending
        if not request.strip():
            raise E.UsageError("要求の文がありません（ファイルだけでなく、頼みたいことも書いてください）")
        self.pending = []
        names = {a.rel for a in attaches}
        for rel in sorted(self.dirty):  # 書き出したファイルを付け直す（AI が新しい sha を知るため）
            if rel not in names:
                try:
                    a = self.load_file(rel)
                    a.note = "書き出した"
                    attaches.append(a)
                except E.LlmcError:
                    pass
        if any(a.kind == "file" for a in attaches):
            self.rules_on = True
        parts = []
        for a in attaches:
            parts.append(f"{a.note + ' ' if a.note else ''}{Path(a.rel).name} {a.n_lines} 行")
        tid = new_token()
        prompt, kept = self.build(request, attaches, tid, denied)
        n_masked = len(M.TOKEN_RE.findall(prompt))
        if n_masked:
            parts.append(f"伏せ字 {n_masked}")
        self.view.user(text if not note else note, ("+ " + " · ".join(parts)) if parts else "")
        limit = int(self.prof["limits"]["max_input_chars"])
        if len(prompt) > limit:
            raise E.InputTooLarge(f"送る本文が {len(prompt):,} 文字で、上限 {limit:,} 文字を超えます")
        self._check_limits()
        if len(self.masker.table):  # 送る前に保存する。保存できなければ送らない（spec-security 4.5）
            self.masker.table.save(self.run_dir / "masks.json")
        ans = self._send(prompt, tid)
        self.turn_no += 1
        self.last_used = time.time()
        for a in attaches:
            if a.kind == "file":
                self.seen[path_key(a.rel)] = "full"
                self.dirty.discard(a.rel)
        if self.rules_on:
            self.rules_turns += 1
        if self.conv is None:
            self.conv = H.Conversation.new(self.cfg.paths.history, self.site)
        masked_req = self.masker.mask(request, "request").text
        self.conv.add(masked_req, kept, ans.text, [a.rel for a in attaches if a.kind == "file"], ans.conversation_url)
        self.log("chat_turn", chars=len(prompt), inputs=len(attaches), masked=n_masked, seconds=ans.seconds,
                 method=ans.method, cancelled=ans.cancelled)
        footer = f"{ans.seconds:.1f} 秒 · {len(ans.text):,} 字 · {ans.method}"
        self.view.answer(self.display(ans), footer, ans.warnings, stopped=ans.cancelled)
        if ans.cancelled or not self.rules_on:
            return
        self._proposal(ans, tid, depth)

    def _send(self, prompt: str, tid: str) -> ChatAnswer:
        with self.view.progress("送っています") as pg:
            if self.chat is None:
                pg.update(phase="Edge を開いています")
                self.chat = self.chat_factory()
                self.need_new = False
                if getattr(self.chat, "relogin", False):
                    self.view.info("サインインのボタンを押しました")
            elif time.time() - self.last_used > float(self.cfg.get("auth.recheck_idle_min") or 60) * 60:
                pg.update(phase="ログインを確かめています")
                self.chat.recheck(self.conv.url if self.conv is not None and self.reopen_url is None else None)
            if self.reopen_url:
                pg.update(phase="会話を開いています")
                self.chat.open_conversation(self.reopen_url)
                self.reopen_url = None
            elif self.need_new:
                pg.update(phase="新しいチャットを開いています")
                self.chat.new_chat()
                self.need_new = False
            pg.update(phase="送っています")
            return self.chat.ask(prompt, tid, on_progress=lambda text, s: pg.update("生成中", text, s))

    # ------------------------------------------------------------ 回答の表示（3.4）

    def unmask(self, text: str) -> str:
        """要求の文と、付けたファイルが出どころの伏せ字だけ戻す（`exec` は戻さない。spec-security 4.6）。"""
        def rep(m):
            e = self.masker.table.by_token.get(m.group(0))
            if e and any(s == "request" or s.startswith("file:") for s in e.sources):
                return e.value
            return m.group(0)
        return M.TOKEN_RE.sub(rep, text)

    def display(self, ans: ChatAnswer) -> str:
        if not self.rules_on:
            return self.unmask(ans.text)
        segs = []
        changed = False
        for s in ans.segments:
            first = next((x.strip() for x in s.text.split("\n") if x.strip()), "") if s.kind == "code" else ""
            if first.startswith("LLMC-FILE"):
                m = re.search(r'path="([^"]*)"', first)
                n = max(0, len([x for x in s.text.rstrip("\n").split("\n")]) - 2)
                segs.append(Segment("text", f"（ファイルの提案: {m.group(1) if m else '?'} · {n} 行。下で確かめます）"))
                changed = True
            elif first.startswith(("LLMC-PLAN", "LLMC-DONE", "LLMC-READ", "LLMC-DELETE")):
                changed = True
            else:
                segs.append(s)
        return self.unmask(to_markdown(segs) if changed else ans.text)

    # ------------------------------------------------------------ 提案（5 章）

    def _proposal(self, ans: ChatAnswer, tid: str, depth: int) -> None:
        prop = parse(ans.segments, tid, rev=rules.rev())
        if prop.kind in ("no_protocol", "empty"):
            return
        if prop.kind == "truncated":
            self.view.warn("回答が途中で切れていたので、ファイルの提案は使いません（もう一度頼んでください）")
            return
        if prop.kind == "invalid":
            msgs = "、".join(f"{i.code}" for i in prop.errors[:3])
            self.view.warn(f"回答の書式に誤りがあるので、ファイルの提案は使いません（{msgs}）")
            return
        if prop.reads:
            if prop.files:
                self.view.info("読み取りの要求と同じ回答にあるファイルの提案は使いません（spec-file-protocol 7.3）")
            self._reads(prop.reads, depth)
            return
        if prop.files or prop.deletes:
            self._writes(prop, ans.filler)

    def _writes(self, prop, filler) -> None:
        r = AC.Rules(workspace=self.ws, data_root=self.cfg.paths.root, allow=["**"], protect=self.protect,
                     secret_allow=self.secret_allow, seen=self.seen, resend_before_edit=True,
                     limit_out=int(self.prof["limits"]["max_output_chars"]))
        ok, rejected = [], []
        for fb in prop.files:
            try:
                ch, _n = AC.check_file(fb, r, self.masker, filler)
            except AC.Reject as e:
                hint = "（@ で付け直してから頼んでください）" if e.code in ("E_EXISTS_UNSEEN", "E_STALE_BASE", "E_PARTIAL_BASE") else ""
                rejected.append(f"{e.code}: {e.message}{hint}")
                continue
            if ch is not None:
                ok.append(ch)
        for x in prop.deletes:
            rejected.append(f"{x}: 対話ではファイルの削除を扱いません")
        for msg in rejected:
            self.view.error("書き出さないもの: " + msg)
        if not ok:
            if prop.files and not rejected:
                self.view.info("提案のファイルは、いまの中身と同じでした")
            return
        rows, diffs = [], []
        for c in ok:
            before = textfile.detect(c.orig, c.rel).text if c.orig is not None else None
            after = textfile.detect(c.new, c.rel).text or ""
            lines, plus, minus = diff_lines(c.rel, before, after)
            rows.append(("M" if c.existed else "A", c.rel, plus, minus))
            diffs.append((c.rel, lines))
        self.view.heading(f"書き出しの提案があります（{len(ok)} ファイル）")
        self.view.changes(rows)
        cur, pos = 0, self.view.diff(diffs[0][0], diffs[0][1], 0)
        choices = [("y", "はい"), ("n", "いいえ"), ("d", "次の差分"), ("e", "ファイルごとに選ぶ")]
        while True:
            k = self.inp.choose("書き出しますか？", choices)
            if k == "n":
                self.view.info("書き出しませんでした")
                return
            if k == "d":
                if pos >= len(diffs[cur][1]):
                    cur, pos = cur + 1, 0
                    if cur >= len(diffs):
                        cur = 0
                pos = self.view.diff(diffs[cur][0], diffs[cur][1], pos)
                continue
            if k == "e":
                sel = []
                for c, (rel, lines) in zip(ok, diffs):
                    self.view.diff(rel, lines, 0)
                    if self.inp.choose(f"{rel} を書きますか？", [("y", "はい"), ("n", "いいえ")]) == "y":
                        sel.append(c)
                ok = sel
            break
        if not ok:
            self.view.info("書き出しませんでした")
            return
        n = self.turn_no
        try:
            writer.apply(ok, journal_dir=self.cfg.paths.journal, run_dir=self.run_dir / f"t{n:03d}",
                         run_id=f"{self.run_id}-t{n:03d}", workspace=self.ws)
        except writer.WriteFailed as e:
            raise E.WriteError(f"書き込みに失敗しました（すべて元に戻しました）: {e}") from None
        self.wrote = True
        rels = [c.rel for c in ok]
        self.dirty |= set(rels)
        if self.conv is not None:
            self.conv.mark_written(rels)
        self.log("chat_write", inputs=len(rels))
        self.view.ok(f"{len(rels)} ファイルを書きました（/undo で戻せます）: " + ", ".join(rels))

    def _reads(self, reqs, depth: int) -> None:
        allowed: list[Attach] = []
        denied: list[tuple[str, str]] = []
        rows = []
        for q in reqs:
            rel = norm_path(q.path)
            if check_path(rel) or matches(rel, ALWAYS_DENY) or is_secret_file(rel, self.secret_allow) \
                    or (self.protect and matches(rel, self.protect)):
                denied.append((q.path, "not_allowed"))
                rows.append(f"✗ {q.path}  送らないファイルなので断ります")
                continue
            try:
                a = self.load_file(rel)
            except E.NotAllowed:     # llmc のデータの中など
                denied.append((q.path, "not_allowed"))
                rows.append(f"✗ {q.path}  送らないファイルなので断ります")
                continue
            except E.LlmcError:
                denied.append((q.path, "not_found"))
                rows.append(f"✗ {q.path}  見つからないか、読めません")
                continue
            if any(x.rel == a.rel for x in allowed):
                continue
            allowed.append(a)
            rows.append(f"{a.rel}  {a.n_lines} 行")
        self.view.heading("AI がファイルを読みたがっています")
        self.view.table(rows)
        if not allowed:
            self.view.info("送れるファイルがありません")
            return
        if depth >= MAX_READ_DEPTH:
            self.view.info("読み取りの要求が続いたので、ここで止めます（続けるなら @ で付けて頼んでください）")
            return
        k = self.inp.choose("送りますか？", [("y", "はい"), ("n", "いいえ"), ("e", "ファイルごとに選ぶ")])
        if k == "n":
            self.view.info("送りませんでした")
            return
        if k == "e":
            sel = []
            for a in allowed:
                if self.inp.choose(f"{a.rel} を送りますか？", [("y", "はい"), ("n", "いいえ")]) == "y":
                    sel.append(a)
                else:
                    denied.append((a.rel, "declined"))
            allowed = sel
        if not allowed:
            self.view.info("送りませんでした")
            return
        self.turn("読み取りの要求への返答です。これを踏まえて、もとの依頼に答えてください。", extra=allowed, denied=denied,
                  depth=depth + 1, note="（読み取りの返答: " + ", ".join(a.rel for a in allowed) + "）")

    # ------------------------------------------------------------ スラッシュコマンド（4 章）

    def command(self, text: str) -> str | None:
        name, _, rest = text.strip().partition(" ")
        rest = rest.strip()
        if name == "/quit":
            return "quit"
        fn = {"/help": self.c_help, "/new": self.c_new, "/chats": self.c_chats, "/resume": self.c_resume,
              "/run": self.c_run, "/paste": self.c_paste, "/undo": self.c_undo, "/login": self.c_login,
              "/browser": self.c_browser, "/convert": self.c_convert, "/loop": self.c_loop}.get(name)
        if fn is None:
            self.view.error(f"知らないコマンドです: {name}", hint="/help で一覧を出します。/ で始まる文を送るときは、先頭に空白を入れてください")
            return None
        fn(rest)
        return None

    def c_help(self, rest: str) -> None:
        self.view.table([f"{c:<10} {d}" for c, d in COMMANDS] + [
            "", "Enter 送信 · Ctrl+Enter（Ctrl+J）改行 · Tab 補完 · ↑ 前の入力",
            "生成中は Esc か Ctrl+C で止める · 空の入力欄で Ctrl+C を 2 回か Ctrl+D で終わる",
            "@パス でファイルを付ける（作業フォルダの中。空白を含むなら @\"a b.txt\"）"])

    def c_new(self, rest: str) -> None:
        self._reset_conversation()
        self.view.ok("新しいチャットにします")

    def c_chats(self, rest: str) -> None:
        self._listing = H.listing(self.cfg.paths.history)
        if not self._listing:
            self.view.info("会話の履歴はまだありません")
            return
        rows = []
        for i, c in enumerate(self._listing, 1):
            when = time.strftime("%m/%d %H:%M", time.localtime(c.updated))
            rows.append(f"{i:>2}  {when}  {len(c.turns):>2} ターン  {c.first_request()}")
        self.view.table(rows)

    def c_resume(self, rest: str) -> None:
        if not rest:
            self.c_chats("")
            if not self._listing:
                return
            rest = self.inp.line("  番号: ").strip()
            if not rest:
                return
        if not self._listing:
            self._listing = H.listing(self.cfg.paths.history)
        try:
            c = self._listing[int(rest) - 1]
        except (ValueError, IndexError):
            raise E.UsageError(f"番号が違います: {rest}") from None
        if not c.url:
            raise E.UsageError("この会話の URL が記録されていないので、開き直せません")
        if c.site != self.site:
            raise E.UsageError(f"この会話は別のサイト（{c.site}）のものです")
        self._reset_conversation()
        self._fresh_masks(c)
        self.conv = c
        self.reopen_url = c.url
        self.rules_on = any(t.get("files") for t in c.turns)
        self.rules_turns = 0
        self.view.ok(f"会話を続けます（{len(c.turns)} ターン。次の送信で開きます）")
        for t in c.turns[-2:]:
            self.view.user(t.get("request") or "")
            self.view.markdown(t.get("answer") or "")
        if self.rules_on:
            self.view.info("ファイルを書き換えてもらうときは、@ でファイルを付け直してください")

    def _fresh_masks(self, c: H.Conversation) -> None:
        """履歴の会話の AI は、前のセッションの伏せ字の番号を覚えている。同じ番号に別の値を振らないよう、
        新しい対応表を、履歴とこれまでの対応表のどちらにも出てこない番号から始める。"""
        nums = [int(m.group(1)) for t in c.turns for k in ("sent", "answer", "request")
                for m in M.TOKEN_RE.finditer(t.get(k) or "")]
        nums += [int(M.TOKEN_RE.fullmatch(t).group(1)) for t in self.masker.table.by_token]
        old = self.masker.table
        if len(old):   # これまでの対応表は別の名前で残す（masks.json は新しい表で書き直すため）
            old.save(self.run_dir / f"masks-{self.turn_no:03d}.json")
        table = M.MaskTable()
        table.start = max(nums, default=0)
        self.masker = M.Masker(self.masker.rules, table)

    def c_run(self, rest: str) -> None:
        shell = rest.startswith("!")
        if shell:
            rest = rest[1:].strip()
        cmd, sep, req = rest.partition(" -- ")
        if not sep or not cmd.strip() or not req.strip():
            raise E.UsageError("/run <コマンド> -- <要求> の形で書いてください")
        from ..cli.ask import run_command
        keys = getattr(self.rt, "_keys", None)
        item = run_command(cmd.strip(), SimpleNamespace(run_shell=shell, run_timeout=120), keys)
        a = Attach("run", "run.txt", item.raw, item.text, "exec")
        self.turn(req.strip(), extra=[a], note=f"/run {cmd.strip()} -- {req.strip()}")

    def c_paste(self, rest: str) -> None:
        from .clip import read_text
        t = read_text()
        if not t or not t.strip():
            raise E.UsageError("クリップボードにテキストがありません")
        a = Attach("paste", "paste.txt", t.encode("utf-8"), t, "request")
        self.view.info(f"クリップボードの {len(t):,} 字・{a.n_lines} 行を付けます")
        if rest:
            self.turn(rest, extra=[a])
        else:
            self.pending.append(a)

    def c_undo(self, rest: str) -> None:
        from ..cli.convert import run_undo
        j = writer.last_done(self.cfg.paths.journal)
        if j is None or not any(str(j.run_id) == p or str(j.run_id).startswith(p + "-") for p in self.write_ids):   # このセッションの書き込みだけ（4 章）
            raise E.UsageError("このセッションで戻せる書き出しはありません（前の書き込みは llmc undo で戻せます）")
        self.view.heading("戻す書き出し: " + ", ".join(i["rel"] for i in j.items))
        if self.inp.choose("戻しますか？", [("y", "はい"), ("n", "いいえ")]) != "y":
            self.view.info("戻しませんでした")
            return
        r = run_undo(SimpleNamespace(non_interactive=True, yes=True, force="--force" in rest, wait_busy=0),
                     self.cfg, self.log)
        self.view.ok("戻しました: " + ", ".join(r.get("undone") or []))
        for rel in r.get("undone") or []:
            if path_key(rel) in self.seen:
                self.dirty.add(rel)

    def c_login(self, rest: str) -> None:
        from ..cli.login import run_login
        try:
            run_login(SimpleNamespace(site=self.site, wait_busy=0), self.cfg, self.log)
        finally:   # 取り消し・失敗でも、ページはサイトの先頭に移っている
            if self.rt is not None:
                self.rt.minimize()
            self._after_subcommand()

    def c_browser(self, rest: str) -> None:
        if rest != "close":
            raise E.UsageError("/browser close と書いてください")
        self._browser_lost()
        self.view.ok("ブラウザを閉じました（次の送信で開き直します）")

    def _subcommand(self, argv: list[str]):
        from ..cli.main import build_parser
        try:
            args, extra = build_parser().parse_known_args(argv)
        except SystemExit:
            raise E.UsageError("引数が違います（llmc " + argv[0] + " --help）") from None
        # /convert -i a.csv -o a.json JSON にして のように、要求の文を引用符で囲まずに書いたら、余った語を要求の文に足す
        if extra and hasattr(args, "request") and not any(x.startswith("-") for x in extra):
            args.request = " ".join([args.request or "", *extra]).strip()
        elif extra:
            raise E.UsageError("引数が違います: " + " ".join(extra) + "（llmc " + argv[0] + " --help）")
        return args

    def c_convert(self, rest: str) -> None:
        from ..cli.convert import run_convert
        args = self._subcommand(["convert", *split_args(rest)])
        if not args.site:            # 既定のサイトではなく、セッションのサイトを使う（ブラウザを共有するため）
            args.site = self.site
        elif args.site != self.site:
            raise E.UsageError(f"--site {args.site} は、セッションのサイト（{self.site}）と違うので使えません")
        rid = new_run_id()
        self.write_ids.append(rid)
        try:
            run_convert(args, self.cfg, self.log, rid, self.out or console.Out())
        finally:
            self._after_subcommand()

    def c_loop(self, rest: str) -> None:
        from ..cli import loop as L
        args = self._subcommand(["loop", *split_args(rest)])
        if args.loop_command == "validate":
            L.run_validate(args, self.cfg)
            return
        if not args.site:            # 定義の backend、無ければセッションのサイト（既定のサイトではなく）
            from ..loop import definition as D
            args.site = D.load(args.definition).backend or self.site
        if args.loop_command == "run" and not args.dry_run and args.site != self.site:
            raise E.UsageError(f"このループ定義のサイト（{args.site}）は、セッションのサイト（{self.site}）と違います")
        # 承認は、ここで入力欄の確認を使って取る（セッションの中では input() が使えない。Enter で行が終わらないため）
        if not getattr(args, "dry_run", False) and not self._loop_approved(args):   # --dry-run は実行しないので要らない
            return
        if args.loop_command == "approve":
            return
        rid = new_run_id()
        self.write_ids.append(rid)
        # 承認は記録済み。run_loop が定義を読み直して、示したものと違えば（間に変わった）NeedsApproval で止まる
        args.non_interactive = True
        try:
            L.run_loop(args, self.cfg, self.log, rid, self.out or console.Out())
        finally:
            self._after_subcommand()

    def _loop_approved(self, args) -> bool:
        from ..loop import definition as D
        from ..cli import loop as L
        defn, _site, _prof, notes = L._load(args, self.cfg)
        if D.is_approved(defn, self.cfg):
            if args.loop_command == "approve":
                self.view.ok("承認の記録があります")
            return True
        self.view.plain(D.describe(defn))
        for n in notes:
            self.view.warn(n)
        k = self.inp.choose("このループ定義のコマンドを実行し、上のパスに AI の書いたものを書き込みます。承認しますか？",
                            [("y", "はい"), ("n", "いいえ")])
        if k != "y":
            self.view.info("承認しませんでした")
            return False
        D.record_approval(defn, self.cfg)
        self.view.ok("承認を記録しました")
        return True

    def _after_subcommand(self) -> None:
        if self.rt is not None and self.rt.driver is not None and self.chat is None:
            self.chat = _Attached(self.rt.driver, self.sends, self.site, self.run_id)
        self._page_moved()

    def finish(self) -> None:
        """終わるとき。書き出しも伏せ字も無かった run ディレクトリは消す（2.2）。"""
        import shutil
        if not self.wrote and not len(self.masker.table) and self.run_dir.exists():
            shutil.rmtree(self.run_dir, ignore_errors=True)


class _Attached(BrowserChat):
    """ほかのコマンドが開いたブラウザを、セッションの Chat として使う（開き直さない）。"""

    def __init__(self, drv, sends, site, run_id):
        self.rt, self.site, self.sends, self.run_id = None, site, sends, run_id
        self.drv = drv
        self.relogin = False


def run_session(args, cfg, log, run_id: str) -> dict:
    """`llmc`（引数なし）。"""
    from ..config import load_profile
    from ..runtime.keys import CtrlCAsKey
    from ..runtime.record import Sends
    from ..runtime.session import Runtime, share
    from .input import InputBox
    from .view import View

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise E.UsageError("対話のセッションはターミナルから起動してください。パイプでは llmc ask を使ってください")
    site = getattr(args, "site", None) or cfg.get("default_site")
    cfg.check_site_allowed(site)
    prof = load_profile(site, cfg.paths)
    if prof.get("automation") != "auto":
        raise E.UsageError(f"サイト {site} は人が送信する方式です（M6 で作ります）")
    ws = Path.cwd()
    sends = Sends(cfg.paths)
    with CtrlCAsKey() as keys, Runtime(cfg, "session", log, wait_busy=getattr(args, "wait_busy", None) or 0) as rt:
        keys.stop_chars = {"\x03", "\x1b"}   # 生成中は Esc でも止める（3.3）
        rt._keys = keys
        share(keys, rt)
        sess = None
        try:
            writer.recover(cfg.paths.journal, console.err)
            view = View()
            inp = InputBox(ws, COMMANDS, cfg.get("security.secret_files_allow") or [])
            sess = Session(cfg, log, run_id, view, inp, lambda: BrowserChat(rt, site, keys, sends, run_id),
                           workspace=ws, site=site, prof=prof, sends=sends, rt=rt)
            sess.run()
        finally:
            share(None, None)
            if sess is not None:
                sess.finish()
    return {"site": site}
