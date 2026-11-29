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

import re
import time
from dataclasses import dataclass, field

from .. import errors as E

ZW = "​‌‍﻿"

AFTER_JS = r"""([sel, qsel, tid]) => {
  const all = Array.from(document.querySelectorAll(qsel));
  let qs = all.filter(q => !tid || q.textContent.includes(tid));
  const byId = qs.length > 0;
  if (!qs.length) qs = all;
  if (!qs.length) return {q: 0, n: 0, byId, qall: 0};
  const q = qs[qs.length - 1];
  document.querySelectorAll('[data-llmc-copy]').forEach(b => b.removeAttribute('data-llmc-copy'));
  const btns = Array.from(document.querySelectorAll(sel)).filter(b => q.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
  if (btns.length) btns[0].setAttribute('data-llmc-copy', '1');
  return {q: qs.length, n: btns.length, byId, qall: all.length};
}"""

TAIL_JS = r"""([qsel, tid, full]) => {
  const all = Array.from(document.querySelectorAll(qsel));
  let qs = all.filter(q => q.textContent.includes(tid));
  if (!qs.length) return {found: false, text_len: 0};
  let row = qs[qs.length - 1];
  while (row.parentElement && row.parentElement.children.length < 2 && row.parentElement !== document.body) row = row.parentElement;
  const sibs = [];
  for (let e = row.nextElementSibling; e; e = e.nextElementSibling) sibs.push(e);
  const text = sibs.map(e => e.innerText || '').join('\n');
  const r = {found: true, text_len: text.length};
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

NOTICE_JS = r"""() => {
  const sel = '[role=alert], [role=status], [aria-live], [class*=MessageBar i], [class*=banner i], [class*=error i]';
  const out = [];
  for (const e of document.querySelectorAll(sel)) {
    if (e.closest('nav, aside, [data-testid=chatQuestion]')) continue;
    const t = (e.innerText || '').trim().replace(/\s+/g, ' ');
    if (t && t.length <= 300 && !out.includes(t)) out.push(t);
  }
  return out.slice(0, 10);
}"""


@dataclass
class TurnResult:
    text: str
    html: str | None
    extract_method: str          # copy_text / dom
    seconds: float
    conversation_url: str | None
    complete: bool = True
    cancelled: bool = False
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


def _squash(s: str) -> str:
    return re.sub(r"\s+", "", s.translate({ord(c): None for c in ZW}))


class Driver:
    def __init__(self, ctx, page, profile: dict, log=None):
        self.ctx, self.page, self.p = ctx, page, profile
        self.sel = profile["selectors"]
        self.log = log or (lambda *a, **k: None)
        self._closed = False
        page.on("close", lambda *_: setattr(self, "_closed", True))

    # ------------------------------------------------------------ 開く・ログイン（spec-auth）

    def _signin_visible(self) -> bool:
        b = self.page.get_by_role("button", name=re.compile(self.p["login"]["resume_button"], re.I))
        try:
            return any(b.nth(i).is_visible() for i in range(min(b.count(), 5)))
        except Exception:  # noqa: BLE001
            return False

    def _host(self) -> str:
        try:
            return self.page.evaluate("location.href") or ""
        except Exception:  # noqa: BLE001
            return ""

    def _on_login_page(self) -> bool:
        href = self._host()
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

    def state(self) -> str:
        """logged_in / resumable / login_required（spec-auth 3 章）。"""
        if self._on_login_page() or self._credential_asked():
            return "login_required"
        if self._signin_visible():
            return "resumable"
        if self.page.locator(self.sel["input"]).count() > 0:
            return "logged_in"
        return "unknown"

    def open(self, resume: bool = True) -> dict:
        """サイトを開き、使える状態にする。資格情報の入力が出たら LoginRequired（何も入力しない）。"""
        info = {"relogin": False}
        self.page.goto(self.p["url"], timeout=60000)
        t0 = time.time()
        clicked = False
        wait = float(self.p["login"]["wait_ready_s"])
        while time.time() - t0 < 10 + wait:
            st = self.state()
            if st == "logged_in" and not self._signin_visible():
                info["seconds"] = round(time.time() - t0, 1)
                return info
            if st == "login_required":
                raise E.LoginRequired("ログインが要ります。llmc login を実行してください", stage="open")
            if st == "resumable" and resume and not clicked and time.time() - t0 > 2:
                b = self.page.get_by_role("button", name=re.compile(self.p["login"]["resume_button"], re.I))
                vis = [b.nth(i) for i in range(min(b.count(), 5)) if b.nth(i).is_visible()]
                if vis:
                    vis[0].click(timeout=15000, force=True)
                    clicked = info["relogin"] = True
                    self.log("relogin_clicked")
            self.page.wait_for_timeout(500)
        if self.state() == "logged_in":
            return info
        raise E.LoginRequired("ログインの状態を確かめられません。llmc login を実行してください", stage="open")

    def new_chat(self) -> None:
        self.page.goto(self.p["url"], timeout=60000)
        self.page.wait_for_selector(self.sel["input"], timeout=60000)
        self.page.wait_for_timeout(1500)

    # ------------------------------------------------------------ 送る

    def put(self, text: str) -> None:
        p, sel = self.page, self.sel["input"]
        if p.locator(sel).count() == 0:
            raise E.SelectorMissing("入力欄が見つかりません", stage="input")
        cur = p.evaluate("(s) => document.querySelector(s).textContent", sel) or ""
        if _squash(cur):
            raise E.SiteError("入力欄に文字が入っています（画面を操作していませんか）", stage="input")
        sent = apply_filler(text, choose_filler(text)) if self.p["input"].get("blank_lines") == "filler" else text
        p.locator(sel).first.click(timeout=10000, force=True)
        p.evaluate(PASTE_JS, [sel, sent])
        p.wait_for_timeout(800)
        got = p.evaluate("(s) => document.querySelector(s).textContent", sel) or ""
        if _squash(got) != _squash(sent):
            raise E.InputRejected("入力欄に入った内容が、送る内容と一致しません", stage="input",
                                  detail={"sent": len(_squash(sent)), "got": len(_squash(got))})

    def send(self, tid: str) -> None:
        p = self.page
        q_before = p.locator(self.sel["question"]).count()
        btn = p.locator(self.sel["send"])
        if btn.count() == 0:
            raise E.SelectorMissing("送信のボタンが見つかりません", stage="send")
        btn.first.click(timeout=10000, force=True)
        t0 = time.time()
        while time.time() - t0 < 20:
            r = p.evaluate(AFTER_JS, [self.sel["copy"], self.sel["question"], tid])
            if r.get("byId") or r.get("qall", 0) > q_before:
                return
            p.wait_for_timeout(300)
        raise E.NotSent("送信を確かめられません（利用者のメッセージが現れない）", stage="send")

    # ------------------------------------------------------------ 待つ・取り出す

    def _scroll(self):
        try:
            self.page.evaluate(SCROLL_JS, self.sel["question"])
        except Exception:  # noqa: BLE001
            pass

    def _stop_visible(self) -> bool:
        try:
            return self.page.locator(self.sel["stop"]).count() > 0
        except Exception:  # noqa: BLE001
            return False

    def notices(self) -> list[str]:
        try:
            return self.page.evaluate(NOTICE_JS)
        except Exception:  # noqa: BLE001
            return []

    def _check_page_errors(self) -> None:
        for t in self.notices():
            if any(re.search(x, t, re.I) for x in self.p.get("rate_limit_patterns", [])):
                raise E.RateLimited("利用の上限に達しました", stage="wait", detail={"notice": t[:200]})
        for x in self.p.get("error_patterns", []):
            if self.page.get_by_text(x).count():
                raise E.GenerationFailed("画面にエラーが表示されました", stage="wait")

    def wait(self, tid: str, keys=None, timeout: float | None = None) -> TurnResult:
        p, c = self.page, self.p["completion"]
        total = float(timeout or c["total_s"])
        t0 = time.time()
        last_len, since = -1, time.time()
        first_seen = False
        while True:
            if self._closed:
                raise E.BrowserCrashed("ブラウザが閉じられました（送ったかどうか分かりません）", stage="wait")
            now = time.time()
            if keys is not None and keys.pressed():
                return self._cancel(tid, t0)
            try:
                self._scroll()
                t = p.evaluate(TAIL_JS, [self.sel["question"], tid, False])
                if t["text_len"] != last_len:
                    last_len, since = t["text_len"], now
                if t["text_len"] > 0:
                    first_seen = True
                # send() で、自分のメッセージが最後の利用者のメッセージになったことを確かめてある
                r = p.evaluate(AFTER_JS, [self.sel["copy"], self.sel["question"], tid])
                if r["n"] > 0:
                    p.wait_for_timeout(1500)  # 操作欄が出そろうのを待つ
                    return self._extract(tid, t0)
                quiet = now - since
                if first_seen and quiet >= c["stable_s"] and not self._stop_visible() and (
                        quiet >= c["stable_no_done_s"] or "LLMC-DONE" in self._tail_text(tid)):
                    for _ in range(6):  # 操作欄が遅れて描かれることがある（PoC-7）
                        self._scroll()
                        p.wait_for_timeout(500)
                    if p.evaluate(AFTER_JS, [self.sel["copy"], self.sel["question"], tid])["n"] > 0:
                        return self._extract(tid, t0)
                    return self._extract_dom(tid, t0, complete=True)
                self._check_page_errors()
            except E.LlmcError:
                raise
            except Exception:  # noqa: BLE001  遷移中は問い合わせが失敗する
                if self._closed:
                    raise E.BrowserCrashed("ブラウザが閉じられました（送ったかどうか分かりません）", stage="wait") from None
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
            n = self.page.evaluate(TAIL_JS, [self.sel["question"], tid, False])["text_len"]
            if n != last:
                last, since = n, time.time()
            elif time.time() - since >= 3:
                break
            self.page.wait_for_timeout(300)
        r = self._extract_dom(tid, t0, complete=False)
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
        text = next((g["v"] for g in got if g["kind"].endswith("text/plain") or g["kind"] == "writeText"), None)
        html = next((g["v"] for g in got if g["kind"].endswith("text/html")), None)
        if text is None:
            return self._extract_dom(tid, t0, complete=True)
        return TurnResult(text=text, html=html, extract_method="copy_text", seconds=round(time.time() - t0, 1),
                          conversation_url=self._conversation_url())

    def _extract_dom(self, tid: str, t0: float, complete: bool) -> TurnResult:
        r = self.page.evaluate(TAIL_JS, [self.sel["question"], tid, True])
        if not r.get("found"):
            raise E.SelectorMissing("回答を見つけられません", stage="extract")
        res = TurnResult(text=r.get("text") or "", html=r.get("html"), extract_method="dom",
                         seconds=round(time.time() - t0, 1), conversation_url=self._conversation_url(), complete=complete)
        res.warnings.append({"code": E.W.NO_COPY_BUTTON.value, "message": "応答のコピーのボタンが無く、画面から取りました"})
        return res

    def _conversation_url(self) -> str | None:
        u = self._host()
        return u if u and u != self.p["url"] else None
