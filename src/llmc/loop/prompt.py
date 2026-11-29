"""ループのプロンプトの組み立て（spec-loop 5 章）。

順番: 部分ごとに値を集め（collect）、伏せ字にし（mask）、代わりの記号をかける（spec-file-protocol 9.7）。
空行の代わりの行は、ドライバが貼り付けるときにかける（9.6）。予算は、かけた後の文字数で数える（5.1）。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from .. import errors as E
from ..protocol import chars, rules
from ..protocol.paths import path_key
from ..protocol.textfile import TextInfo
from ..security import masking as M
from .definition import LoopDef

HISTORY_MAX = 1500
LONG_LINE = 2000


def fence_for(text: str) -> str:
    longest = cur = 0
    for ch in text:
        cur = cur + 1 if ch == "`" else 0
        longest = max(longest, cur)
    return "`" * max(4, longest + 1)


def sha8(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()[:8]


@dataclass
class CtxFile:
    rel: str                 # AI に見せる相対パス（/ 区切り）
    raw: bytes
    info: TextInfo

    @property
    def sha(self) -> str:
        return sha8(self.raw)

    @property
    def text(self) -> str:
        return self.info.text or ""


@dataclass
class Part:
    text: str
    source: str | None       # None: llmc の文（伏せない）。それ以外は出どころ（spec-security 4.5）
    encode: bool = False     # 代わりの記号をかける


@dataclass
class Sent:
    """1 つのターンで送ったもの（回答の検証に使う）。"""
    text: str
    full: dict = field(default_factory=dict)        # path_key → 全文を送ったときの sha
    omitted: dict = field(default_factory=dict)     # path_key → state=unchanged で省いたときの sha
    partial: set = field(default_factory=set)       # 一部だけ送った path_key
    bodies: dict = field(default_factory=dict)      # path_key → 送った中身（省略の検出に使う）


class Assembler:
    """部分の並びを、伏せ字と代わりの記号をかけた 1 つの本文にする。"""

    def __init__(self, masker: M.Masker):
        self.masker = masker

    def build(self, parts: list[Part]) -> str:
        """source が "done:" で始まる部分は伏せ終わったもの（一部だけ送る文脈・ログ・履歴）なので、伏せ直さない。"""
        for p in parts:
            if p.source is not None and not p.source.startswith("done:"):
                try:
                    self.masker.collect(p.text, p.source)
                except M.PlaceholderPresent:
                    raise E.UsageError(f"送る中身に伏せ字の形（@@LLMC-MASK-）が元からあります（{p.source}）。送れません") from None
        out = []
        for p in parts:
            t = p.text
            if p.source is not None and not p.source.startswith("done:"):
                t = self.masker.mask(t, p.source).text
            if p.encode:
                try:
                    t = chars.encode(t)
                except chars.PlaceholderInSource:
                    src = (p.source or "").removeprefix("done:")
                    if src.startswith("file:"):
                        raise E.UsageError(f"{src[5:]} に ⟦U+ の形が元からあるので送れません（spec-file-protocol 9.7）") from None
            out.append(t)
        return "".join(out)


def source_of(rel: str) -> str:
    return "file:" + path_key(rel)   # 伏せ字の出どころ（書き戻せるファイル。spec-file-protocol 9.5）


def mask_whole(masker: M.Masker, text: str, source: str) -> str:
    """一部だけ送るときは、先に全体を伏せてから切る（切ってから伏せると、鍵の BEGIN 行や閉じる引用符が欠けて当たらない）。"""
    try:
        return masker.mask(text, source).text
    except M.PlaceholderPresent:
        raise E.UsageError(f"送る中身に伏せ字の形（@@LLMC-MASK-）が元からあります（{source}）。送れません") from None


def ctx_parts(f: CtxFile, state: str | None = None, head: int | None = None, *, masker: M.Masker | None = None,
              masked_body: str | None = None, rng: str | None = None) -> list[Part]:
    """LLMC-CTX の 1 ブロック（spec-file-protocol 5 章）。中身は伏せ字と代わりの記号をかける。
    masked_body: 伏せた後の一部（読み取りの返答の範囲など）。rng: その範囲の書き方。"""
    src = source_of(f.rel)
    if state == "unchanged":
        fence = "````"
        return [Part(f"{fence}\nLLMC-CTX path=\"{f.rel}\" sha={f.sha} state=unchanged\n{fence}\n", None)]
    body, source = f.text, src
    rng_attr = f" range={rng}" if rng else ""
    if masked_body is not None:
        body, source = masked_body, "done:" + src
    elif head is not None and len(body.split("\n")) > head:
        whole = mask_whole(masker, body, src) if masker is not None else body
        body, source = "\n".join(whole.split("\n")[:head]), ("done:" + src if masker is not None else src)
        rng_attr = f" range=head={head}"
    body = body.rstrip("\n")
    n_lines = body.count("\n") + 1 if body else 0
    fence = fence_for(body)
    st = f" state={state}" if state else ""
    n_masked_hint = "{MASKED}"
    return [Part(f"{fence}\nLLMC-CTX path=\"{f.rel}\" sha={f.sha} lines={n_lines} masked={n_masked_hint}{rng_attr}{st}\n", None),
            Part(body, source, encode=True),
            Part(f"\nLLMC-CTX-END path=\"{f.rel}\"\n{fence}\n", None)]


def denied_part(rel: str, reason: str) -> Part:
    return Part(f"````\nLLMC-CTX-DENIED path=\"{rel}\" reason=\"{reason}\"\n````\n", None)


def finalize_masked_counts(text: str) -> str:
    """masked={MASKED} を、そのブロックの伏せ字の数にする（伏せた後でないと数えられないため）。"""
    out, pos = [], 0
    while True:
        i = text.find("masked={MASKED}", pos)
        if i < 0:
            out.append(text[pos:])
            return "".join(out)
        end = text.find("\nLLMC-CTX-END", i)
        n = len(M.TOKEN_RE.findall(text[i:end if end > 0 else len(text)]))
        out.append(text[pos:i] + f"masked={n}")
        pos = i + len("masked={MASKED}")


# ---------------------------------------------------------------- 実行結果（5.3）

def _trim_lines(text: str, head: int, tail: int) -> str:
    lines = text.replace("\r\n", "\n").split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    lines = [x if len(x) <= LONG_LINE else x[:LONG_LINE // 2] + f"（{len(x) - LONG_LINE:,} 文字を省略）" + x[-LONG_LINE // 2:]
             for x in lines]
    lines = ["> " + x if x.lstrip().startswith("LLMC-") else x for x in lines]  # 指示行と取り違えない（5.3）
    if len(lines) > head + tail:
        lines = lines[:head] + [f"（{len(lines) - head - tail} 行を省略）"] + (lines[-tail:] if tail else [])
    return "\n".join(lines)


def safe_mask(masker: M.Masker | None, text: str, source: str) -> str:
    """ログ・履歴など llmc が組み立てる部分の伏せ方。元からある伏せ字の形は崩してから伏せる（AI や実行の出力に現れうる）。"""
    text = text.replace(M.PLACEHOLDER_PREFIX, "@@LLMC-MASK_")
    return masker.mask(text, source).text if masker is not None else text


def cut(text: str, n: int) -> str:
    return text if len(text) <= n else text[:n] + "…"


def result_text(n: int, ev, er_list, defn: LoopDef, ws_change: dict | None, scale: float = 1.0,
                baseline: bool = False, protect_note: str | None = None, masker: M.Masker | None = None) -> str:
    """前のラウンドの結果。ログは全体を伏せてから切る（切ってから伏せると秘密の一部が残る）。戻り値は伏せた後の文。"""
    head = max(2, int(defn.feedback["log"]["head_lines"] * scale))
    tail = max(2, int(defn.feedback["log"]["tail_lines"] * scale))
    max_chars = int(defn.feedback["log"]["max_chars"] * scale)
    title = "基準（ラウンド 0。元の状態）" if baseline else f"ラウンド {n}"
    lines = [f"## 前の実行の結果: {title}"]
    checks = "、".join(f"{k} {'OK' if ok else 'NG'}" for k, ok in ev.checks)
    lines.append(f"- 成功の条件: {'満たした' if ev.success else '満たさない'}（{checks}）")
    if defn.metric:
        vals = ", ".join("取れず" if v is None else f"{v:g}" for v in ev.values)
        m = "取り出せませんでした" if ev.metric is None else f"{ev.metric:g}"
        lines.append(f"- 指標 {defn.metric['name']}（{'大きいほど良い' if defn.metric['direction'] == 'maximize' else '小さいほど良い'}）: {m}"
                     + (f"（{len(ev.values)} 回: {vals}）" if len(ev.values) > 1 else ""))
    lines.append(f"- 終了コード: {ev.returncode}、時間 {ev.seconds:g} 秒")
    if protect_note:
        lines.append(f"- {protect_note}")
    er = er_list[-1]
    logs = []
    for i, r in enumerate(er.results, 1):
        if r.skipped:
            logs.append(f"### コマンド {i}: {safe_mask(masker, r.label, 'exec')}\n（前のコマンドが失敗したので実行していません）")
            continue
        extra = "（時間切れで止めました）" if r.timed_out else ""
        block = [f"### コマンド {i}: {safe_mask(masker, r.label, 'exec')}{extra}（終了コード {r.returncode}）"]
        for name, s in (("stdout", r.stdout), ("stderr", r.stderr)):
            if not s.strip():
                block.append(f"{name}: なし")
                continue
            t = _trim_lines(safe_mask(masker, s, "exec"), head, tail)
            f = fence_for(t)
            block.append(f"{name}:\n{f}\n{t}\n{f}")
        logs.append("\n".join(block))
    log_text = "\n".join(logs)
    if len(log_text) > max_chars:
        log_text = log_text[:max_chars // 2] + f"\n（ログの {len(log_text) - max_chars:,} 文字を省略）\n" + log_text[-max_chars // 2:]
    lines.append(log_text)
    if ws_change and any(ws_change.values()):
        def j(xs):
            return ", ".join(xs[:20]) + (f" ほか {len(xs) - 20} 件" if len(xs) > 20 else "")
        ch = [f"{lab} {j(ws_change[k])}" for k, lab in (("added", "追加"), ("changed", "変更"), ("removed", "削除")) if ws_change.get(k)]
        lines.append("- 実行による変化（llmc が書いたもの以外）: " + safe_mask(masker, " / ".join(ch), "exec"))
    return "\n".join(lines)


# ---------------------------------------------------------------- 試行の履歴の要約（5.4）

def history_text(recs: list, best_n: int | None, defn: LoopDef, limit_rounds: int | None = None,
                 masker: M.Masker | None = None) -> str:
    """戻り値は伏せた後の文（説明と失敗の理由は、伏せてから 80 文字に切る）。"""
    if not recs:
        return ""
    items = []
    for r in recs:
        if r.kind == "baseline":
            s = f"- 基準（元の状態）: {_outcome(r, defn, masker)}"
        elif r.kind == "protocol_error":
            s = f"- ラウンド {r.n}: 形式違反（{r.code}）。書き込みも実行もしていません"
        elif r.kind == "no_write":
            s = f"- ラウンド {r.n}: 書き込みがありませんでした（{r.code or '変更なし'}）"
        else:
            desc = f"「{cut(safe_mask(masker, r.description, 'history'), 80)}」" if r.description else ""
            s = f"- ラウンド {r.n}: {', '.join(r.changed) or '変更なし'} を変更{desc} → {_outcome(r, defn, masker)}"
        if best_n is not None and r.n == best_n:
            s += "（最良）"
        items.append((r, s))
    if limit_rounds:
        items = [x for x in items if x[0].kind == "baseline"] + [x for x in items if x[0].kind != "baseline"][-limit_rounds:]
    # 長さを超えたら、成功したラウンドを古いものから省き、その後で失敗したラウンドを省く（失敗の理由を残すため）
    total = lambda xs: sum(len(s) + 1 for _, s in xs)  # noqa: E731
    for want_ok in (True, False):
        while total(items) > HISTORY_MAX:
            idx = next((i for i, (r, _) in enumerate(items) if r.kind != "baseline" and r.n != best_n
                        and ((r.evaluation is not None and r.evaluation.success) == want_ok)), None)
            if idx is None:
                break
            items.pop(idx)
    head = ["## 試行の履歴の要約",
            "（最良のラウンドの状態に戻してから依頼しているわけではありません。いまのファイルは下の文脈のとおりです）"]
    return "\n".join(head + [s for _, s in items])


def _outcome(r, defn: LoopDef, masker: M.Masker | None = None) -> str:
    ev = r.evaluation
    if ev is None:
        return "評価なし"
    m = ""
    if defn.metric:
        m = f" {defn.metric['name']}=" + ("取れず" if ev.metric is None else f"{ev.metric:g}")
    if ev.success:
        return "成功" + m
    note = f"「{cut(safe_mask(masker, ev.note, 'exec'), 80)}」" if ev.note else ""
    return f"失敗（終了コード {ev.returncode}）{m}{note}"


# ---------------------------------------------------------------- 依頼の文（5.1）

def task_text(defn: LoopDef, rnd: int, max_out: int) -> str:
    lines = ["## 依頼", defn.goal.strip()]
    if defn.constraints:
        lines.append("制約:")
        lines += [f"- {c}" for c in defn.constraints]
    left = defn.stop["max_rounds"] - rnd
    lines.append(f"\nいまはラウンド {rnd} / {defn.stop['max_rounds']} です（このあと残り {left} 回）。")
    lines.append("前の実行の結果と履歴を見て、良くなりそうな変更を提案してください。"
                 "これ以上の改善案が無ければ、ファイルを書かずに LLMC-DONE だけを書いてください。")
    return "\n".join(lines)


def paths_text(defn: LoopDef, max_out: int, budget_low: bool) -> str:
    lines = ["## パス", "- 書き込みを許可するパス: " + ", ".join(defn.write_allow)]
    if defn.write_protect:
        lines.append("- 変更禁止のパス: " + ", ".join(defn.write_protect))
    lines.append("- 削除: " + ("してよい（LLMC-DELETE）" if defn.write_delete else "しない"))
    if defn.read_allow and not budget_low:
        lines.append("- 読み取りできるパス: " + ", ".join(defn.read_allow)
                     + "。足りない情報は、書き込みの前に LLMC-READ で求めてよい（読み取りと書き込みを同じ回答に混ぜない）")
    lines.append(f"- 1 回の回答で書き換えるファイルの中身は、合計 {max_out:,} 文字以内にしてください")
    return "\n".join(lines)


def rules_text(defn: LoopDef, long: bool) -> str:
    return rules.text("loop", long=long, extra=("loop_read",) if defn.read_allow else ())
