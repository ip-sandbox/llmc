"""書式 llmc/1 の解析（spec-file-protocol 6 章）。入力は区分付きテキスト（browser.markdown.Segment の列）。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .paths import path_key

ZW = "​‌‍﻿"
DIRECTIVE = re.compile(r"^LLMC-(PLAN|FILE|END|DELETE|READ|DONE)\b(.*)$")
ATTR = re.compile(r"""([A-Za-z_][\w-]*)=(?:"([^"]*)"|'([^']*)'|(\S+))""")
ELIDED_LINE = re.compile(r"^\s*(\.\.\.|…)\s*$")
ELISION_WORDS = re.compile(r"(省略|以下同じ|以下同様|変更なし|変更しない部分|rest of (the )?file|unchanged|existing code)", re.I)


@dataclass
class Issue:
    code: str
    message: str = ""
    path: str | None = None


@dataclass
class FileBlock:
    path: str
    base: str | None
    lines: list = field(default_factory=list)
    complete: bool = False
    segment: int = -1


@dataclass
class ReadReq:
    path: str
    head: int | None = None
    tail: int | None = None
    lines: tuple | None = None
    grep: str | None = None


@dataclass
class Proposal:
    kind: str = "no_protocol"       # no_protocol / invalid / truncated / empty / complete（6.4）
    plan: list = field(default_factory=list)          # [(op, path)] op: write / delete / read
    files: list = field(default_factory=list)         # [FileBlock]（完成したもの）
    unfinished: list = field(default_factory=list)    # [FileBlock]（未完のもの）
    deletes: list = field(default_factory=list)       # [path]
    reads: list = field(default_factory=list)         # [ReadReq]
    done: dict | None = None
    errors: list = field(default_factory=list)        # [Issue]
    warnings: list = field(default_factory=list)      # [Issue]

    def error_codes(self) -> set:
        return {e.code for e in self.errors}


def clean_outer(line: str) -> str:
    """ファイルの外側の行の前処理（6.2 の 2）: 空白・ゼロ幅・囲みのバッククォートと *・行頭の > と箇条書きの記号。"""
    s = line.strip().strip(ZW).strip()
    s = re.sub(r"^(?:>\s*)+", "", s)
    s = re.sub(r"^(?:[-*]\s+)", "", s)
    s = s.strip("`*").strip()
    return s


def clean_inner(line: str) -> str:
    return line.strip().strip(ZW).strip()


def attrs(rest: str) -> dict:
    out = {}
    for m in ATTR.finditer(rest):
        out[m.group(1).lower()] = next(v for v in m.groups()[1:] if v is not None)
    return out


def _directive(s: str):
    m = DIRECTIVE.match(s)
    return (m.group(1), attrs(m.group(2))) if m else (None, None)


def parse(segments: list, tid: str, *, rev: str | None = None, base_texts: dict | None = None) -> Proposal:
    """segments: kind が text / code の区分の列。base_texts: {path_key: 送った元の中身（LF）}（省略の検出に使う）。"""
    tid_u = tid.upper()
    p = Proposal()
    any_directive = False
    after_done = False
    open_paths_by_seg: dict = {}       # 未完で区分が終わったブロック（分断の検出）

    def same_id(a: dict) -> bool:
        return str(a.get("id", "")).upper() == tid_u

    def note_after_done(kind: str):
        nonlocal after_done
        if p.done is not None and kind not in ("DONE", "END"):
            after_done = True

    for si, seg in enumerate(segments):
        lines = seg.text.replace("\r\n", "\n").split("\n")
        if seg.kind != "code":
            for raw in lines:
                kind, a = _directive(clean_outer(raw))
                if not kind:
                    if clean_outer(raw).startswith("LLMC-CTX"):
                        p.warnings.append(Issue("W_ECHOED_CONTEXT"))
                    continue
                any_directive = True
                note_after_done(kind)
                if not same_id(a):
                    p.errors.append(Issue("E_ID_MISMATCH", f"ID が違う: {a.get('id')}"))
                    continue
                if kind == "PLAN":
                    _plan(p, a)
                    p.warnings.append(Issue("W_PLAN_IN_TEXT"))
                elif kind == "DONE":
                    _done(p, a, rev)
                elif kind in ("FILE", "DELETE", "READ"):
                    p.errors.append(Issue("E_RENDERED_DIRECTIVE", f"{kind} がコードブロックの外にある", a.get("path")))
                    if kind == "FILE":
                        open_paths_by_seg[path_key(a.get("path", ""))] = si
                elif kind == "END":
                    p.warnings.append(Issue("W_STRAY_END"))
            continue

        cur: FileBlock | None = None
        for raw in lines:
            if cur is not None:
                s = clean_inner(raw)
                kind, a = _directive(s)
                if kind and same_id(a):
                    if kind == "END":
                        if path_key(a.get("path", "")) == path_key(cur.path):
                            cur.complete = True
                            p.files.append(cur)
                            cur = None
                            continue
                        p.warnings.append(Issue("W_FOREIGN_END", path=a.get("path")))
                        cur.lines.append(raw)
                        continue
                    if kind == "FILE":
                        p.errors.append(Issue("E_UNTERMINATED", "終了行が無い", cur.path))
                        p.unfinished.append(cur)
                        cur = FileBlock(path=a.get("path", ""), base=a.get("base"), segment=si)
                        continue
                    if kind == "DONE":
                        p.errors.append(Issue("E_UNTERMINATED", "終了行が無い", cur.path))
                        p.unfinished.append(cur)
                        cur = None
                        any_directive = True
                        _done(p, a, rev)
                        continue
                if kind == "END":
                    p.warnings.append(Issue("W_FOREIGN_END", path=a.get("path")))
                elif s.startswith("LLMC-"):
                    p.warnings.append(Issue("W_DIRECTIVE_IN_CONTENT", path=cur.path))
                cur.lines.append(raw)
                continue
            kind, a = _directive(clean_outer(raw))
            if not kind:
                if clean_outer(raw).startswith("LLMC-CTX"):
                    p.warnings.append(Issue("W_ECHOED_CONTEXT"))
                continue
            any_directive = True
            note_after_done(kind)
            if not same_id(a):
                if kind == "END":
                    p.warnings.append(Issue("W_STRAY_END", path=a.get("path")))
                else:
                    p.errors.append(Issue("E_ID_MISMATCH", f"ID が違う: {a.get('id')}"))
                continue
            if kind == "FILE":
                key = path_key(a.get("path", ""))
                if key in open_paths_by_seg:
                    p.errors.append(Issue("E_SPLIT_BLOCK", "ブロックが描画で分断された", a.get("path")))
                cur = FileBlock(path=a.get("path", ""), base=a.get("base"), segment=si)
            elif kind == "PLAN":
                _plan(p, a)
            elif kind == "DELETE":
                p.deletes.append(a.get("path", ""))
            elif kind == "READ":
                p.reads.append(_read(a))
            elif kind == "DONE":
                _done(p, a, rev)
            elif kind == "END":
                key = path_key(a.get("path", ""))
                if key in open_paths_by_seg:
                    p.errors.append(Issue("E_SPLIT_BLOCK", "ブロックが描画で分断された", a.get("path")))
                else:
                    p.warnings.append(Issue("W_STRAY_END"))
        if cur is not None:
            p.errors.append(Issue("E_UNTERMINATED", "終了行が無い", cur.path))
            p.unfinished.append(cur)
            open_paths_by_seg[path_key(cur.path)] = si

    if after_done:
        p.errors.append(Issue("E_AFTER_DONE", "終了行の後に指示行がある"))
    _delete_in_file(p)
    _check_plan(p)
    _check_elision(p, base_texts or {})
    p.kind = _classify(p, any_directive)
    return p


def _plan(p: Proposal, a: dict) -> None:
    for op in ("write", "delete", "read"):
        if op in a:
            p.plan.append((op, a[op]))


def _done(p: Proposal, a: dict, rev: str | None) -> None:
    if p.done is not None:
        p.errors.append(Issue("E_MULTIPLE_DONE", "終了行が 2 つ以上ある"))
        return
    p.done = a
    if a.get("v") is None:
        p.warnings.append(Issue("W_VERSION_MISMATCH"))
    elif a.get("v") != "1":
        p.errors.append(Issue("E_UNSUPPORTED_VERSION", f"書式の版 v={a.get('v')} には対応していない（v=1 だけ）"))
    if rev and a.get("rev") and a.get("rev") != rev:
        p.warnings.append(Issue("W_REV_MISMATCH"))


def _read(a: dict) -> ReadReq:
    r = ReadReq(path=a.get("path", ""), grep=a.get("grep"))
    for k in ("head", "tail"):
        if a.get(k, "").isdigit():
            setattr(r, k, int(a[k]))
    m = re.fullmatch(r"(\d+)-(\d+)", a.get("lines", ""))
    if m:
        r.lines = (int(m.group(1)), int(m.group(2)))
    return r


def _delete_in_file(p: Proposal) -> None:
    """LLMC-DELETE を LLMC-FILE〜LLMC-END で囲んだ形（6.3）。条件をすべて満たすときだけ削除として受け付ける。"""
    planned_del = {path_key(x) for op, x in p.plan if op == "delete"}
    keep = []
    for f in p.files:
        body = [line for line in f.lines if clean_inner(line)]
        if len(body) == 1:
            kind, a = _directive(clean_inner(body[0]))
            if kind == "DELETE" and path_key(a.get("path", "")) == path_key(f.path) and path_key(f.path) in planned_del:
                p.deletes.append(f.path)
                p.warnings.append(Issue("W_DELETE_IN_FILE", path=f.path))
                continue
        keep.append(f)
    p.files = keep


def _check_plan(p: Proposal) -> None:
    items = [("write", f.path) for f in p.files] + [("delete", d) for d in p.deletes] + [("read", r.path) for r in p.reads]
    keys = [path_key(x) for _, x in items]
    dup = {k for k in keys if keys.count(k) > 1}
    for k in sorted(dup):
        p.errors.append(Issue("E_DUPLICATE_PATH", "同じパスの項目が 2 つ以上ある", k))
    if items and not p.plan:
        p.errors.append(Issue("E_NO_PLAN", "計画が無い"))
        return
    planned = {(op, path_key(x)) for op, x in p.plan}
    actual = {(op, path_key(x)) for op, x in items}
    unfinished = {("write", path_key(f.path)) for f in p.unfinished}
    missing = planned - actual - unfinished
    extra = actual - planned
    if p.plan and (missing or extra):
        p.errors.append(Issue("E_PLAN_MISMATCH", "計画と実際の項目が違う: "
                              + ", ".join([f"足りない {o} {k}" for o, k in sorted(missing)] + [f"計画に無い {o} {k}" for o, k in sorted(extra)])))
    if p.reads and (p.files or p.deletes):
        p.warnings.append(Issue("W_MIXED_READ_WRITE"))


def _check_elision(p: Proposal, base_texts: dict) -> None:
    for f in p.files:
        orig = base_texts.get(path_key(f.path))
        orig_lines = orig.split("\n") if orig is not None else []
        is_py = f.path.lower().endswith((".py", ".pyi"))

        def elided(x: str) -> bool:  # Python の字下げした ...（スタブ・Protocol）は省略ではない
            return bool(ELIDED_LINE.match(x)) and not (is_py and x[:1] in (" ", "	"))
        n_dots = sum(1 for x in f.lines if elided(x))
        if n_dots > sum(1 for x in orig_lines if elided(x)):
            p.errors.append(Issue("E_ELIDED", "「...」だけの行がある（省略）", f.path))
        orig_text = "\n".join(orig_lines)
        new_words = [x for x in f.lines if ELISION_WORDS.search(x) and x not in orig_text]
        if new_words:
            p.warnings.append(Issue("W_SUSPECT_ELISION", "省略を示す語がある", f.path))
        if orig_lines and len(f.lines) < len(orig_lines) * 0.5:
            p.warnings.append(Issue("W_SUSPECT_ELISION", "行数が半分以下に減った", f.path))


INVALID_FIRST = {"E_ID_MISMATCH", "E_HEADER_IN_INFO", "E_MULTIPLE_DONE", "E_AFTER_DONE", "E_RENDERED_DIRECTIVE", "E_UNSUPPORTED_VERSION"}  # E_SPLIT_BLOCK は未完（truncated）


def _classify(p: Proposal, any_directive: bool) -> str:
    codes = p.error_codes()
    if not any_directive:
        return "no_protocol"
    if codes & INVALID_FIRST:
        return "invalid"
    if p.done is None or p.unfinished:
        if p.done is None:
            p.errors.append(Issue("E_NO_DONE", "終了行が無い（途中切れ）"))
        return "truncated"
    if codes:
        return "invalid"
    if not p.plan and not p.files and not p.deletes and not p.reads:
        return "empty"
    return "complete"
