"""Copilot の画面の操作（spec-browser-driver）。M1 の範囲: 開く、ログインの確かめ、送る、待つ、取り出す。

PoC で確かめた仕組み:
- 入力は貼り付けイベント（OS のクリップボードを使わない）。空行は空白だけの行にする（PoC-3・PoC-6）
- 回答の特定は、ターン ID を含む利用者のメッセージの「後ろ」の要素で行う（数を数えない。PoC-7）
- 完了は「応答のコピー」のボタン。出ないときは本文の安定で判断し、DOM から取る（PoC-7）
- 待ちの間は最下部へスクロールし続ける（操作欄が遅れて描かれるため。PoC-7）
- 最小化したウィンドウではボタンを force で押す（動きの判定が終わらないため。PoC-5）
- 停止の後は、停止ボタンとコピーのボタンを待たない（PoC-5。spec-browser-driver 6.4）
"""
from __future__ import annotations

import functools
import re
import time
from dataclasses import dataclass, field

from .. import errors as E
from .markdown import segments, to_markdown

ZW = "​‌‍﻿"

# 最後の利用者のメッセージ（ターン ID を含むもの。無ければ最後のもの）より後ろの、応答のコピーのボタン
AFTER_JS = r"""([sel, qsel, tid]) => {
  const all = Array.from(document.querySelectorAll(qsel));
  let qs = all.filter(q => !tid || q.textContent.includes(tid));
  const byId = qs.length > 0;
  if (!qs.length) qs = all;
  if (!qs.length) return {q: 0, n: 0, byId, qall: 0};
  const q = qs[qs.length - 1];
  document.querySelectorAll('[data-llmc-copy]').forEach(b => b.removeAttribute('data-llmc-copy'));
  const next = all.find(x => q.compareDocumentPosition(x) & Node.DOCUMENT_POSITION_FOLLOWING);
  const btns = Array.from(document.querySelectorAll(sel)).filter(b => (q.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING)
      && !(next && (next.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING)));
  if (btns.length) btns[0].setAttribute('data-llmc-copy', '1');
  return {q: qs.length, n: btns.length, byId, qall: all.length};
}"""

# 利用者のメッセージの行の後ろから、次の利用者のメッセージの手前までの要素（回答）
TAIL_JS = r"""([qsel, tid, full]) => {
  const all = Array.from(document.querySelectorAll(qsel));
  let qs = all.filter(q => q.textContent.includes(tid));
  const byId = qs.length > 0;
  if (!qs.length) qs = all.slice(-1);   // 長いメッセージで ID が DOM に無いときは、最後のメッセージ（送信は確かめてある）
  if (!qs.length) return {found: false, text_len: 0};
  let row = qs[qs.length - 1];
  while (row.parentElement && row.parentElement.children.length < 2 && row.parentElement !== document.body) row = row.parentElement;
  const sibs = [];
  for (let e = row.nextElementSibling; e; e = e.nextElementSibling) {
    if (e.matches(qsel) || e.querySelector(qsel)) break;
    sibs.push(e);
  }
  const text = sibs.map(e => e.innerText || '').join('\n');
  const r = {found: true, byId, text_len: text.length};
  if (full) { r.text = text; r.html = sibs.map(e => e.outerHTML).join(''); }
  return r;
}"""

SCROLL_JS = r"""(qsel) => {
  const qs = document.querySelectorAll(qsel);
  const last = qs[qs.length - 1];
  for (let e = last; e; e = e.parentElement) {
    if (e.scrollHeight > e.clientHeight + 4 && /(auto|scroll)/.test(getComputedStyle(e).overflowY)) e.scrollTop = e.scrollHeight;
  }
  window.scrollTo(0, document.body.scrollHeight);
}"""

PASTE_JS = r"""([sel, t]) => { const el = document.querySelector(sel); el.focus();
  const dt = new DataTransfer(); dt.setData('text/plain', t);
  el.dispatchEvent(new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true})); }"""

# 入力欄の中身を段落ごとに読む（spec-browser-driver 4.1 の readback: paragraphs）
READBACK_JS = r"""(sel) => { const el = document.querySelector(sel); if (!el) return null;
  const ps = el.querySelectorAll('p');
  return ps.length ? Array.from(ps).map(p => p.textContent).join('\n') : el.textContent; }"""

# 通知の要素（エラーの表示、上限の表示）。会話（利用者のメッセージや回答）を含む要素は除く（spec-browser-driver 3.2）
NOTICE_JS = r"""([nsel, qsel, csel]) => {
  const out = [];
  for (const e of document.querySelectorAll(nsel)) {
    if (e.closest('nav, aside') || e.closest(qsel) || e.querySelector(qsel) || e.querySelector(csel)) continue;
    const t = (e.innerText || '').trim().replace(/\s+/g, ' ');
    if (t && t.length <= 300 && !out.includes(t)) out.push(t);
  }
  return out.slice(0, 10);
}"""

# 送信のボタンは、入力欄の枠（祖先）の中で探す
SEND_BTN_JS = r"""([isel, ssel]) => { const box = document.querySelector(isel); if (!box) return 0;
  document.querySelectorAll('[data-llmc-send]').forEach(b => b.removeAttribute('data-llmc-send'));
  for (let e = box.parentElement, k = 0; e && k < 8; e = e.parentElement, k++) {
    const b = e.querySelector(ssel);
    if (b) { b.setAttribute('data-llmc-send', '1'); return b.disabled || b.getAttribute('aria-disabled') === 'true' ? 2 : 1; }
  }
  return 0; }"""


@dataclass
class TurnResult:
    text: str                    # Markdown（コピーの HTML から）。取れなければ text/plain か画面の文字
    html: str | None
    extract_method: str          # copy_html / copy_text / dom
    seconds: float
    conversation_url: str | None
    complete: bool = True
    cancelled: bool = False
    code_blocks: list = field(default_factory=list)
    warnings: list = field(default_factory=list)


def choose_filler(text: str) -> str:
    """本文に「その行そのもの」として現れない、最短の空白だけの行（spec-file-protocol 9.6）。"""
    lines = text.replace("\r\n", "\n").split("\n")
    for n in range(1, 17):
        f = " " * n
        if f not in lines:
            return f
    raise E.InputRejected("空行の代わりの行を選べません")


def apply_filler(text: str, filler: str) -> str:
    return "\n".join(filler if line == "" else line for line in text.replace("\r\n", "\n").split("\n"))


def _norm_lines(s: str) -> list[str]:
    """読み戻しの比較: NBSP を空白に、ゼロ幅の文字を除き、行末の空白だけを無視する（行頭の空白は比べる）。"""
    s = s.replace(" ", " ").translate({ord(c): None for c in ZW}).replace("\r\n", "\n")
    return [line.rstrip() for line in s.split("\n")]


def readback_matches(sent: str, got: str | None) -> bool:
    if got is None:
        return False
    a, b = _norm_lines(sent), _norm_lines(got)
    while a and a[-1] == "":
        a.pop()
    while b and b[-1] == "":
        b.pop()
    return a == b


class LoginWatch:
    """ログインの画面の URL を、wait_ready_s の間ずっと見ていたときだけ login_required とする（spec-auth 5 章の 3）。
    サインインのボタンを押した後の転送の途中で、一瞬だけログインの画面を通ることがあるため（PoC-1）。"""

    def __init__(self, wait_s: float, now=time.time):
        self.wait_s, self.now, self.since = wait_s, now, None

    def update(self, on_login_page: bool, credential_asked: bool) -> str | None:
        if credential_asked:
            return "login_required"
        if not on_login_page:
            self.since = None
            return None
        if self.since is None:
            self.since = self.now()
        return "login_required" if self.now() - self.since >= self.wait_s else None


def _guard(stage: str):
    """Playwright の例外を、llmc のエラーに置き換える（spec-browser-driver 2.4）。"""
    def deco(fn):
        @functools.wraps(fn)
        def wrap(self, *a, **k):
            try:
                return fn(self, *a, **k)
            except E.LlmcError:
                raise
            except Exception as e:  # noqa: BLE001
                from playwright.sync_api import Error as PwError
                from playwright.sync_api import TimeoutError as PwTimeout
                if self._closed:
                    raise E.BrowserCrashed("ブラウザが閉じられたか、落ちました（送ったかどうか分かりません）", stage=stage) from None
                if isinstance(e, PwTimeout):
                    raise E.TimeoutError_(f"画面の操作が時間切れになりました（{stage}）", stage=stage) from None
                if isinstance(e, PwError):
                    raise E.SiteError(f"画面の操作に失敗しました（{stage}）", stage=stage) from None
                raise
        return wrap
    return deco


class Driver:
    def __init__(self, ctx, page, profile: dict, log=None, keys=None):
        self.ctx, self.page, self.p = ctx, page, profile
        self.sel = profile["selectors"]
        self.log = log or (lambda *a, **k: None)
        self.keys = keys            # Ctrl+C をキーとして読むもの（runtime.keys.CtrlCAsKey）。None なら見ない
        self._closed = False
        self._signin_re = re.compile(r"^\s*(?:" + profile["login"]["resume_button"] + r")(?:する)?\s*$", re.I)
        page.on("close", lambda *_: setattr(self, "_closed", True))
        page.on("crash", lambda *_: setattr(self, "_closed", True))

    def _cancelled(self) -> bool:
        return self.keys is not None and self.keys.pressed()

    # ------------------------------------------------------------ 開く・ログイン（spec-auth）

    def _safe_count(self, locator) -> int:
        try:
            return locator.count()
        except Exception:  # noqa: BLE001  遷移中
            return 0

    def _signin_visible(self) -> bool:
        b = self.page.get_by_role("button", name=self._signin_re)
        try:
            return any(b.nth(i).is_visible() for i in range(min(b.count(), 5)))
        except Exception:  # noqa: BLE001
            return False

    def _href(self) -> str:
        try:
            return self.page.evaluate("location.href") or ""
        except Exception:  # noqa: BLE001
            return ""

    def _on_login_page(self) -> bool:
        href = self._href()
        return any(re.search(p, href) for p in self.p["login"]["url_patterns"])

    def _credential_asked(self) -> bool:
        for s in self.p["login"]["credential_selectors"]:
            try:
                loc = self.page.locator(s)
                if any(loc.nth(i).is_visible() for i in range(min(loc.count(), 3))):
                    return True
            except Exception:  # noqa: BLE001
                pass
        return False

    @_guard("state")
    def state(self) -> str:
        """logged_in / resumable / login_page / credential / unknown（その瞬間の画面。判定は open() が時間をかけて行う）。"""
        if self._credential_asked():
            return "credential"
        if self._on_login_page():
            return "login_page"
        if self._signin_visible():
            return "resumable"
        if self._safe_count(self.page.locator(self.sel["input"])) > 0:
            return "logged_in"
        return "unknown"

    @_guard("state")
    def logged_in(self) -> bool:
        """使える状態か（llmc login の待ちで使う）。"""
        return self.state() == "logged_in" and not self._signin_visible()

    def responsive(self) -> bool:
        """ブラウザが生きていて、ページが応えるか（常駐プロセスが使い回す前に確かめる。spec-runtime 12.1）。
        同期 API は、呼んでいない間に閉じられたことを知らないので、ここで一度ページに問い合わせる。"""
        if self._closed:
            return False
        try:
            self.page.evaluate("1")
            return True
        except Exception:  # noqa: BLE001  閉じられた・落ちた
            self._closed = True
            return False

    def pause(self, ms: int) -> None:
        """待つ（同期 API では、待ちの間もイベントを処理させるため wait_for_timeout を使う。spec-runtime 5 章）。"""
        self.page.wait_for_timeout(ms)

    @_guard("open")
    def open(self, resume: bool = True) -> dict:
        """サイトを開き、使える状態にする。資格情報の入力が出たら LoginRequired（何も入力しない）。"""
        info = {"relogin": False}
        self.page.goto(self.p["url"], timeout=60000)
        t0 = time.time()
        clicked = False
        wait = float(self.p["login"]["wait_ready_s"])
        watch = LoginWatch(wait)
        while time.time() - t0 < 15 + wait:
            if self._cancelled():
                raise E.Cancelled("取り消しました（まだ送っていません）")
            st = self.state()
            if watch.update(st == "login_page", st == "credential") == "login_required":
                raise E.LoginRequired("ログインが要ります。llmc login を実行してください", stage="open")
            if st == "logged_in" and not self._signin_visible():
                info["seconds"] = round(time.time() - t0, 1)
                return info
            if st == "resumable" and resume and not clicked and time.time() - t0 > 2:
                b = self.page.get_by_role("button", name=self._signin_re)
                vis = [b.nth(i) for i in range(min(b.count(), 5)) if b.nth(i).is_visible()]
                if vis:
                    vis[0].click(timeout=15000, force=True)
                    clicked = info["relogin"] = True
                    self.log("relogin_clicked")
            self.page.wait_for_timeout(500)
        st = self.state()
        if st in ("credential", "login_page", "resumable"):
            raise E.LoginRequired("ログインが要ります。llmc login を実行してください", stage="open")
        raise E.SelectorMissing("入力欄が見つかりません（画面が変わった可能性があります）", stage="open")

    @_guard("open_conversation")
    def open_conversation(self, url: str) -> None:
        """履歴の会話を開き直す（spec-tui 4 章の /resume）。サイトの外の URL は開かない。"""
        from urllib.parse import urlparse
        host = (urlparse(url).hostname or "").lower()
        if urlparse(url).scheme != "https" or host != (urlparse(self.p["url"]).hostname or "").lower():
            raise E.UsageError("履歴の会話の URL が、このサイトのものではありません")
        self.page.goto(url, timeout=60000)
        self.page.wait_for_selector(self.sel["input"], timeout=60000)
        self.page.wait_for_timeout(1500)

    @_guard("new_chat")
    def new_chat(self) -> None:
        self.page.goto(self.p["url"], timeout=60000)
        self.page.wait_for_selector(self.sel["input"], timeout=60000)
        self.page.wait_for_timeout(1500)

    def ready_to_send(self) -> None:
        """送信の前の軽い確かめ（spec-auth 3 章）: ログインの画面でなく、入力欄がある。"""
        if self._on_login_page() or self._credential_asked():
            raise E.LoginRequired("ログインが切れました。llmc login を実行してください", stage="send")
        if self._safe_count(self.page.locator(self.sel["input"])) == 0:
            raise E.SelectorMissing("入力欄が見つかりません", stage="input")

    # ------------------------------------------------------------ 送る

    @_guard("input")
    def put(self, text: str) -> str | None:
        """入力欄に貼り付ける。戻り値は空行の代わりに使った行（解析器が空行に戻すのに使う。None は使っていない）。"""
        p, sel = self.page, self.sel["input"]
        self.ready_to_send()
        cur = p.evaluate(READBACK_JS, sel) or ""
        if "".join(_norm_lines(cur)).strip():
            raise E.InputBusy("入力欄に文字が入っています（画面を操作していませんか）", stage="input")
        filler = choose_filler(text) if self.p["input"].get("blank_lines") == "filler" else None
        sent = apply_filler(text, filler) if filler is not None else text
        p.locator(sel).first.click(timeout=10000, force=True)
        p.evaluate(PASTE_JS, [sel, sent])
        t0 = time.time()
        got = None
        while time.time() - t0 < 5:  # 長い貼り付けは、エディタの処理が遅れることがある
            p.wait_for_timeout(300)
            got = p.evaluate(READBACK_JS, sel)
            if readback_matches(sent, got):
                return filler
        a, b = _norm_lines(sent), _norm_lines(got or "")
        raise E.InputRejected("入力欄に入った内容が、送る内容と一致しません", stage="input",
                              detail={"sent_lines": len(a), "got_lines": len(b)})

    @_guard("send")
    def send(self, tid: str, before_click=None) -> dict:
        """送信のボタンが押せるようになるのを待って（最大 10 秒）押し、送ったことを確かめる。
        before_click は押す直前に呼ぶ（送信の記録。spec-runtime 6 章）。"""
        p = self.page
        if self._cancelled():
            raise E.Cancelled("取り消しました（まだ送っていません）")
        t0 = time.time()
        state = 0
        while time.time() - t0 < 10:
            state = p.evaluate(SEND_BTN_JS, [self.sel["input"], self.sel["send"]])
            if state == 1:
                break
            p.wait_for_timeout(300)
        if state == 0:
            raise E.SelectorMissing("送信のボタンが見つかりません", stage="send")
        if state == 2:
            raise E.NotSent("送信のボタンが押せる状態になりません", stage="send")
        q_before = p.locator(self.sel["question"]).count()
        if before_click:
            before_click()
        p.locator("[data-llmc-send]").first.click(timeout=10000, force=True)
        t0 = time.time()
        while time.time() - t0 < 20:
            r = p.evaluate(AFTER_JS, [self.sel["copy"], self.sel["question"], tid])
            empty = not "".join(_norm_lines(p.evaluate(READBACK_JS, self.sel["input"]) or "")).strip()
            if r.get("byId"):
                return {"by_id": True}
            if r.get("qall", 0) > q_before and empty:
                return {"by_id": False}  # 長いメッセージで ID が DOM に出ない。最後のメッセージを自分のものとして扱う
            p.wait_for_timeout(300)
        raise E.NotSent("送信を確かめられません（利用者のメッセージが現れない）", stage="send")

    # ------------------------------------------------------------ 待つ・取り出す

    def _scroll(self):
        try:
            self.page.evaluate(SCROLL_JS, self.sel["question"])
        except Exception:  # noqa: BLE001
            pass

    def _stop_visible(self) -> bool:
        return self._safe_count(self.page.locator(self.sel["stop"])) > 0

    def notices(self) -> list[str]:
        try:
            return self.page.evaluate(NOTICE_JS, [self.sel["notice"], self.sel["question"], self.sel["copy"]])
        except Exception:  # noqa: BLE001
            return []

    def _check_notices(self) -> None:
        for t in self.notices():
            if any(re.search(x, t, re.I) for x in self.p.get("rate_limit_patterns", [])):
                raise E.RateLimited("利用の上限に達しました", stage="wait")
            if any(x in t for x in self.p.get("error_patterns", [])):
                raise E.GenerationFailed("画面にエラーが表示されました", stage="wait")

    def _check_short_answer(self, text: str) -> None:
        """回答の位置に出る、短いエラーの文（本文に同じ語が入っているだけの長い回答には当てない）。"""
        t = text.strip()
        if len(t) > 200:
            return
        if any(x in t for x in self.p.get("error_patterns", [])):
            raise E.GenerationFailed("画面にエラーが表示されました", stage="wait")
        if any(re.search(x, t, re.I) for x in self.p.get("rate_limit_patterns", [])) and len(t) <= 120:
            raise E.RateLimited("利用の上限に達しました", stage="wait")

    @_guard("wait")
    def wait(self, tid: str, timeout: float | None = None, on_progress=None) -> TurnResult:
        """on_progress(画面の回答の文, 経過の秒): 生成中の表示のため（spec-tui 3.3）。文が変わったときだけ読み直す。"""
        p, c = self.page, self.p["completion"]
        shown = ""
        total = float(timeout or c["total_s"])
        t0 = time.time()
        last_len, since = -1, time.time()
        first_seen = False
        while True:
            if self._closed:
                raise E.BrowserCrashed("ブラウザが閉じられたか、落ちました（送ったかどうか分かりません）", stage="wait")
            now = time.time()
            if self._cancelled():
                return self._cancel(tid, t0)
            try:
                self._scroll()
                t = p.evaluate(TAIL_JS, [self.sel["question"], tid, False])
                if t["text_len"] != last_len:
                    last_len, since = t["text_len"], now
                    if on_progress is not None and t["text_len"] > 0:
                        shown = self._tail_text(tid)
                if on_progress is not None:
                    on_progress(shown, now - t0)
                if t["text_len"] > 0:
                    first_seen = True
                r = p.evaluate(AFTER_JS, [self.sel["copy"], self.sel["question"], tid])
                if r["n"] > 0:  # 応答のコピーのボタンは完了の後にだけ出る（PoC-2）
                    p.wait_for_timeout(1500)  # 操作欄が出そろうのを待つ
                    return self._extract(tid, t0)
                self._check_notices()
                quiet = now - since
                stop = self._stop_visible()
                if first_seen and not stop and quiet >= 3:
                    self._check_short_answer(self._tail_text(tid))
                if first_seen and quiet >= c["stable_s"] and not stop and (
                        quiet >= c["stable_no_done_s"] or "LLMC-DONE" in self._tail_text(tid)):
                    for _ in range(6):  # 操作欄が遅れて描かれることがある（PoC-7）
                        self._scroll()
                        p.wait_for_timeout(500)
                    if p.evaluate(AFTER_JS, [self.sel["copy"], self.sel["question"], tid])["n"] > 0:
                        return self._extract(tid, t0)
                    return self._extract_dom(tid, t0, complete=True)
                if stop and first_seen and quiet >= float(c.get("stall_s", 180)):
                    self._press_stop()
                    raise E.TimeoutError_(f"回答が {int(quiet)} 秒止まったままです", stage="stall")
            except E.LlmcError:
                raise
            except Exception:  # noqa: BLE001  遷移中は問い合わせが失敗する
                if self._closed:
                    raise E.BrowserCrashed("ブラウザが閉じられたか、落ちました（送ったかどうか分かりません）", stage="wait") from None
            if not first_seen and now - t0 > float(c["first_token_s"]):
                self._press_stop()
                raise E.TimeoutError_("回答が始まりませんでした", stage="first_token")
            if now - t0 > total:
                self._press_stop()
                raise E.TimeoutError_(f"{int(total)} 秒で回答が終わりませんでした", stage="total")
            p.wait_for_timeout(500)

    def _tail_text(self, tid: str) -> str:
        try:
            return self.page.evaluate(TAIL_JS, [self.sel["question"], tid, True]).get("text") or ""
        except Exception:  # noqa: BLE001
            return ""

    def _press_stop(self) -> bool:
        loc = self.page.locator(self.sel["stop"])
        try:
            if loc.count() > 0:
                loc.first.click(timeout=5000, force=True)
                return True
        except Exception:  # noqa: BLE001
            pass
        return False

    def _cancel(self, tid: str, t0: float) -> TurnResult:
        """停止ボタンを押し、本文が 3 秒変わらなくなるまで待って（上限 10 秒）、途中までを DOM から取る（6.4）。"""
        self._press_stop()
        last, since, s0 = -1, time.time(), time.time()
        while time.time() - s0 < 10:
            try:
                n = self.page.evaluate(TAIL_JS, [self.sel["question"], tid, False])["text_len"]
            except Exception:  # noqa: BLE001
                break
            if n != last:
                last, since = n, time.time()
            elif time.time() - since >= 3:
                break
            self.page.wait_for_timeout(300)
        try:
            r = self._extract_dom(tid, t0, complete=False)
        except E.LlmcError:
            r = TurnResult(text="", html=None, extract_method="dom", seconds=round(time.time() - t0, 1),
                           conversation_url=None, complete=False)
        r.cancelled = True
        return r

    def _extract(self, tid: str, t0: float) -> TurnResult:
        p = self.page
        p.evaluate("window.__llmc.armed = true; window.__llmc.got = []")
        got = []
        try:
            if p.evaluate(AFTER_JS, [self.sel["copy"], self.sel["question"], tid])["n"] > 0:
                p.locator("[data-llmc-copy]").first.click(timeout=10000, force=True)
            for _ in range(20):
                p.wait_for_timeout(200)
                got = p.evaluate("window.__llmc.got")
                if got:
                    p.wait_for_timeout(500)
                    got = p.evaluate("window.__llmc.got")
                    break
        finally:
            p.evaluate("window.__llmc.armed = false")
        plain = next((g["v"] for g in got if g["kind"].endswith("text/plain") or g["kind"] == "writeText"), None)
        html = next((g["v"] for g in got if g["kind"].endswith("text/html")), None)
        secs, url = round(time.time() - t0, 1), self._conversation_url()
        if html:
            segs = segments(html)
            # 言語名つきのフェンスでは、コピーの HTML が <pre> にならない（PoC-3）。画面の DOM のほうがコードブロックを
            # 多く持っていれば、DOM から作る
            dom_segs = self._dom_segments(tid)
            n_copy = sum(1 for s in segs if s.kind == "code")
            n_dom = sum(1 for s in dom_segs if s.kind == "code")
            if n_dom > n_copy:
                res = TurnResult(text=to_markdown(dom_segs), html=html, extract_method="dom", seconds=secs,
                                 conversation_url=url, code_blocks=[s.text for s in dom_segs if s.kind == "code"])
                res.warnings.append({"code": "W_LANG_FENCE", "message": "コピーの HTML でコードブロックが崩れていたので、画面から取りました"})
                return res
            md = to_markdown(segs)
            # コピーの HTML と text/plain の長さが大きく違えば、HTML の読み違いとみなす（spec-browser-driver 7.1）
            if md.strip() and (not plain or len(md) >= 0.5 * len(plain.strip())):
                return TurnResult(text=md, html=html, extract_method="copy_html", seconds=secs, conversation_url=url,
                                  code_blocks=[s.text for s in segs if s.kind == "code"])
        if plain is None:
            return self._extract_dom(tid, t0, complete=True)
        res = TurnResult(text=plain, html=html, extract_method="copy_text", seconds=secs, conversation_url=url)
        res.warnings.append({"code": "W_COPY_TEXT_ONLY", "message": "コピーの HTML が使えず、text/plain を使いました（コードブロックの境目が崩れることがある）"})
        return res

    def _dom_segments(self, tid: str):
        try:
            r = self.page.evaluate(TAIL_JS, [self.sel["question"], tid, True])
            return segments(r.get("html") or "") if r.get("found") else []
        except Exception:  # noqa: BLE001
            return []

    def _extract_dom(self, tid: str, t0: float, complete: bool) -> TurnResult:
        r = self.page.evaluate(TAIL_JS, [self.sel["question"], tid, True])
        if not r.get("found"):
            raise E.SelectorMissing("回答を見つけられません", stage="extract")
        html = r.get("html") or ""
        segs = segments(html) if html else []
        text = to_markdown(segs) if segs else (r.get("text") or "")
        res = TurnResult(text=text, html=html, extract_method="dom", seconds=round(time.time() - t0, 1),
                         conversation_url=self._conversation_url(), complete=complete,
                         code_blocks=[s.text for s in segs if s.kind == "code"])
        res.warnings.append({"code": E.W.NO_COPY_BUTTON.value, "message": "応答のコピーのボタンが無く、画面から取りました"})
        return res

    def _conversation_url(self) -> str | None:
        u = self._href()
        return u if u and u != self.p["url"] else None
