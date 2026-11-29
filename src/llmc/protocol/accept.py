"""ファイルの提案の検査（spec-file-protocol 8・9 章）。ループ（spec-loop 6 章）と対話（spec-tui 5.2）で使う。

1 つのファイルの提案を確かめて、書き込みの変更（writer.Change）にする。問題があれば Reject。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ..security import masking as M
from . import chars, textfile, writer
from .paths import allow_write, norm_path, path_key, real_target


class Reject(Exception):
    def __init__(self, code: str, message: str, resend: set | None = None, stop: str | None = None):
        super().__init__(message)
        self.code, self.message, self.resend, self.stop = code, message, resend or set(), stop


def sha8(b: bytes) -> str:
    import hashlib
    return hashlib.sha256(b).hexdigest()[:8]


@dataclass
class Rules:
    workspace: Path
    data_root: Path                       # llmc のデータ（書かせない）
    allow: list
    protect: list = field(default_factory=list)
    secret_allow: list = field(default_factory=list)
    seen: dict = field(default_factory=dict)        # path_key -> full / omitted / partial（この会話で AI にどう見せたか）
    resend_before_edit: bool = True
    content_deny: list = field(default_factory=list)  # [(名前, 正規表現)]
    limit_out: int = 10**9
    allow_hint: str = ""                   # 拒否の文に添える「書けるのは …」
    extra_check: Callable[[Path, str], None] | None = None   # (実パス, 提案のパス) → 問題なら Reject


def _target(r: Rules, path: str) -> tuple[str, Path]:
    rel = norm_path(path)
    dec = allow_write(rel, r.allow, r.protect, r.secret_allow)
    if not dec.ok:
        raise Reject(dec.code, f"{path}: {dec.reason}" + (f"。書けるのは {r.allow_hint}" if r.allow_hint else ""))
    try:
        target = real_target(r.workspace, rel)
    except ValueError as e:
        raise Reject("E_PATH_DENIED", f"{path}: {e}") from None
    root = r.data_root.resolve()
    if target.resolve() == root or root in target.resolve().parents:
        raise Reject("E_PATH_DENIED", f"{path}: llmc のデータの中には書けません")
    if r.extra_check:
        r.extra_check(target, path)
    return rel, target


def check_file(fb, r: Rules, masker: M.Masker, filler: str | None) -> tuple[writer.Change | None, int]:
    """1 つの LLMC-FILE を確かめる。(変更, 文字数)。中身が今と同じなら変更は None。"""
    rel, target = _target(r, fb.path)
    k = path_key(rel)
    cur = target.read_bytes() if target.exists() else None
    info = None
    if cur is not None:
        info = textfile.detect(cur, rel)
        if info.kind != "text":
            raise Reject("E_BINARY_TARGET", f"{fb.path} はテキストのファイルではないので書けません")
        # この会話で AI にどう見せたかを、base の値によらず確かめる（一部だけ見せたファイルを全文で上書きさせない）
        seen = r.seen.get(k)
        base = (fb.base or "").lower()
        if seen is None:
            raise Reject("E_EXISTS_UNSEEN", f"{fb.path} は既にあり、まだ中身を送っていません。最新の全文を送るので、"
                         "それを踏まえて base に sha を書いて書き換えてください", {rel})
        if seen == "partial":
            raise Reject("E_PARTIAL_BASE", f"{fb.path} は一部だけを送ったファイルです。全文を送るので、それを踏まえて書き換えてください", {rel})
        if base in ("", "new") or base != sha8(cur):
            raise Reject("E_STALE_BASE", f"{fb.path} の base が最新の sha と違います（既にあるファイルは、送られた sha を base に書く）", {rel})
        if seen == "omitted" and r.resend_before_edit:
            raise Reject("E_STALE_CONTEXT", f"{fb.path} は中身を省いて送ったファイルです。全文を送り直します", {rel})
    lines, rw = chars.restore_lines(fb.lines, filler)
    unknown = next((w["codes"] for w in rw if w["code"] == "W_UNKNOWN_PLACEHOLDER"), None)
    if unknown:
        raise Reject("E_UNKNOWN_PLACEHOLDER", f"{fb.path} に知らない代わりの記号 ⟦U+{unknown[0]}⟧ があります。"
                     "⟦U+ の記号は、送られたものだけを1文字も変えずに書き返してください")
    text = "\n".join(lines)
    loose_ok = {m.group(0) for m in M.LOOSE_TOKEN_RE.finditer(info.text or "")} if info else set()
    good, bad = M.find_tokens(text)
    bad = [b for b in bad if b not in loose_ok]
    if bad:
        raise Reject("E_MASK_MALFORMED", f"形の崩れた伏せ字があります: {bad[0]}。@@LLMC-MASK-NNNN@@ の形のまま書き写してください")
    for t in good:
        e = masker.table.by_token.get(t)
        if e is None:
            raise Reject("E_UNKNOWN_MASK", f"存在しない伏せ字 {t} があります")
        if "file:" + k not in e.sources:
            raise Reject("E_MASK_MOVED", f"伏せ字 {t} は {fb.path} のものではありません。ほかのファイルに書かないでください")
        text = text.replace(t, e.value)
    if chars.suspect_link_html(text):
        raise Reject("E_LINK_HTML", "URL がリンクの HTML になっています。URL はそのまま書いてください")
    if len(text) > r.limit_out:
        raise Reject("E_TOO_LARGE", f"{fb.path} が {len(text):,} 文字で、上限 {r.limit_out:,} 文字を超えます", stop="too_large")
    for name, rx in r.content_deny:
        m = re.search(rx, text, re.M)
        if m:
            line = text[: m.start()].count("\n") + 1
            raise Reject("E_CONTENT_DENIED", f"{fb.path} の {line} 行目が書き込みの禁止の規則（{name}）に当たります")
    try:
        data = textfile.render(text.split("\n"), rel, info)
    except textfile.Utf16NotSupported:
        raise Reject("E_BINARY_TARGET", f"{fb.path} は UTF-16 です。v1 は書けません") from None
    except textfile.EncodeError as e:   # 文字そのものは示さない（伏せ字を戻した後の、秘密の値の 1 文字でありうる）
        raise Reject("E_ENCODING", f"{fb.path} の {e.line} 行目に、このファイルの文字コードで表せない文字"
                     f"（U+{ord(e.ch):04X}）があります") from None
    if cur == data:
        return None, len(text)
    return writer.Change(rel, target, data, orig=cur, existed=cur is not None), len(text)


def check_delete(path: str, r: Rules) -> writer.Change:
    rel, target = _target(r, path)
    if not target.is_file():
        raise Reject("E_PATH_DENIED", f"{path} はありません")
    return writer.Change(rel, target, None, orig=target.read_bytes(), existed=True)
