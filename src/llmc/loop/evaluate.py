"""評価と判定（spec-loop 8 章）。どれもブラウザを使わない純粋な関数。"""
from __future__ import annotations

import json
import re
import statistics
from dataclasses import dataclass, field
from pathlib import Path

from ..protocol.paths import norm_path
from .definition import LoopDef
from .execute import ExecRun

ERROR_WORDS = re.compile(r"(error|exception|traceback|fail|エラー|例外|失敗)", re.I)
_SIG_SUBS = [
    (re.compile(r"[A-Za-z]:[\\/][^\s\"'<>|]*"), "#"),           # Windows のパス
    (re.compile(r"(?<![\w])/(?:[\w.\-]+/)+[\w.\-]*"), "#"),      # / のパス
    (re.compile(r"\b0x[0-9a-fA-F]+\b"), "#"),
    (re.compile(r"\b\d{1,4}[-/:]\d{1,2}[-/:]\d{1,4}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?\b"), "#"),
    (re.compile(r"\d+(?:\.\d+)?"), "#"),
]


@dataclass
class Evaluation:
    success: bool
    checks: list = field(default_factory=list)      # [(名前, 合否)]
    metric: float | None = None
    values: list = field(default_factory=list)       # repeat の全回
    spread: float | None = None
    signature: str | None = None
    returncode: int | None = None
    seconds: float = 0.0
    note: str = ""                                   # 失敗の理由（出力の末尾の 1 行）

    def to_json(self) -> dict:
        return {"success": self.success, "checks": self.checks, "metric": self.metric, "values": self.values,
                "spread": self.spread, "signature": self.signature, "returncode": self.returncode, "seconds": self.seconds,
                "note": self.note}


def _regex_ok(spec: str, text: str) -> bool:
    neg = spec.startswith("!")
    hit = re.search(spec[1:] if neg else spec, text, re.M) is not None
    return not hit if neg else hit


def _threshold_ok(spec: str, v: float | None) -> bool:
    if v is None:
        return False
    m = re.fullmatch(r"\s*(<=|>=|<|>|==)\s*(-?[0-9.]+)\s*", spec)
    op, x = m.group(1), float(m.group(2))
    return {"<=": v <= x, ">=": v >= x, "<": v < x, ">": v > x, "==": v == x}[op]


def extract_metric(defn: LoopDef, er: ExecRun) -> float | None:
    m = defn.metric
    if not m:
        return None
    ex = m.get("extract") or {}
    text = None
    if "regex" in ex:
        hits = list(re.finditer(str(ex["regex"]), er.stdout, re.M))
        text = hits[-1].group(1) if hits else None           # 最後に一致したもの
    elif "json" in ex:
        spec = ex["json"]
        src, key = (spec.get("file"), spec.get("path")) if isinstance(spec, dict) else (None, str(spec))
        try:
            doc = json.loads((defn.workspace / norm_path(src)).read_text(encoding="utf-8-sig") if src else er.stdout.strip().splitlines()[-1])
        except (OSError, ValueError, IndexError):
            return None
        for k in str(key).strip("$.").split("."):
            if isinstance(doc, list) and k.isdigit() and int(k) < len(doc):
                doc = doc[int(k)]
            elif isinstance(doc, dict) and k in doc:
                doc = doc[k]
            else:
                return None
        text = str(doc)
    elif "file_regex" in ex:
        fr = ex["file_regex"]
        try:
            body = (defn.workspace / norm_path(fr["path"])).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        hits = list(re.finditer(str(fr["regex"]), body, re.M))
        text = hits[-1].group(1) if hits else None
    try:
        return float(text) if text is not None else None
    except ValueError:
        return None


def error_signature(er: ExecRun) -> str:
    """stderr（無ければ stdout）の末尾から、エラーらしい最初の行を探し、数字・パス・16 進・時刻を # にする（8.4）。"""
    for text in (er.stderr, er.stdout):
        lines = [x for x in text.splitlines() if x.strip()]
        for line in reversed(lines[-50:]):
            if ERROR_WORDS.search(line):
                s = line.strip()
                for rx, rep in _SIG_SUBS:
                    s = rx.sub(rep, s)
                return s[:200]
    return ""


def last_line(er: ExecRun) -> str:
    for text in (er.stderr, er.stdout):
        lines = [x.strip() for x in text.splitlines() if x.strip()]
        if lines:
            return lines[-1][:300]   # 伏せてから 80 文字に切る（prompt.history_text）
    return ""


def failure_key(defn: LoopDef, ev: Evaluation, er: ExecRun) -> str:
    parts = []
    for k in defn.same_failure_by:
        if k == "exit_code":
            parts.append(f"rc={ev.returncode}")
        elif k == "error_signature":
            parts.append(ev.signature or "")
        elif k == "regex":
            m = re.search(str(defn.raw["evaluate"]["same_failure"]["regex"]), er.stderr + "\n" + er.stdout, re.M)
            parts.append(((m.group(1) if m.groups() else m.group(0)) or "") if m else "")
    return " | ".join(parts)


def judge(defn: LoopDef, runs: list[ExecRun]) -> Evaluation:
    """repeat 回の実行をまとめて判定する。全回が成功したときだけ成功（8.1）。指標は中央値（8.2）。"""
    s = defn.success
    checks: list = []
    values = []
    ok_all = True
    for er in runs:
        ok = True
        if er.cancelled:
            ok = False
        if "exit_code" in s:
            want = s["exit_code"] if isinstance(s["exit_code"], list) else [s["exit_code"]]
            c = er.returncode in want and all(not r.timed_out for r in er.results)
            checks.append(("exit_code", c))
            ok &= c
        for k, src in (("stdout_regex", er.stdout), ("stderr_regex", er.stderr)):
            if k in s:
                c = _regex_ok(str(s[k]), src)
                checks.append((k, c))
                ok &= c
        for f in s.get("files_exist") or []:
            c = (defn.workspace / norm_path(f)).exists()
            checks.append((f"files_exist:{f}", c))
            ok &= c
        v = extract_metric(defn, er)
        if defn.metric is not None:
            if v is None:
                checks.append(("metric", False))
                ok = False
            values.append(v)
        ok_all &= ok
    metric = None
    spread = None
    got = [v for v in values if v is not None]
    if got and len(got) == len(values):
        metric = statistics.median(got)
        spread = max(got) - min(got)
    if "metric_threshold" in s:
        c = _threshold_ok(str(s["metric_threshold"]), metric)
        checks.append(("metric_threshold", c))
        ok_all &= c
    if defn.metric is not None and metric is None:
        ok_all = False
    last = runs[-1]
    ev = Evaluation(success=ok_all, checks=_dedupe(checks), metric=metric, values=values, spread=spread,
                    returncode=last.returncode, seconds=round(sum(r.seconds for r in runs), 3))
    if not ok_all:
        ev.signature = error_signature(last)
        ev.note = last_line(last)
    return ev


def _dedupe(checks: list) -> list:
    out: dict = {}
    for name, ok in checks:
        out[name] = out.get(name, True) and ok
    return list(out.items())


def delta_ok(new: float, old: float, direction: str, min_delta) -> bool:
    """min_delta 以上良くなったか。数は割合（0.02 は 2%）、"0.5s" や "0.5" の文字列は絶対値（8.2）。"""
    better = new - old if direction == "maximize" else old - new
    if min_delta in (None, 0):
        return better > 0
    if isinstance(min_delta, str):
        x = float(re.sub(r"[^\d.\-]", "", min_delta) or 0)
        return better >= x
    return better >= abs(old) * float(min_delta) if old else better > 0


@dataclass
class RoundRec:
    n: int
    kind: str                         # baseline / ok / failed / protocol_error / no_write
    evaluation: Evaluation | None = None
    changed: list = field(default_factory=list)
    lines_changed: int = 0
    description: str = ""
    code: str | None = None           # 形式違反などのコード
    turns: int = 0
    failure_key: str | None = None


def is_better(a: RoundRec, b: RoundRec | None, direction: str | None) -> bool:
    """a が b より良いか（8.3）。指標 → 変更の少なさ → 早さ。"""
    if b is None:
        return True
    if direction is None:
        return False   # 指標の無いループは、最初に成功したラウンド
    ma, mb = a.evaluation.metric, b.evaluation.metric
    if ma != mb:
        return ma > mb if direction == "maximize" else ma < mb
    return a.lines_changed < b.lines_changed


def changed_lines(old: bytes | None, new: bytes | None) -> int:
    import difflib
    a = (old or b"").decode("utf-8", "replace").splitlines()
    b = (new or b"").decode("utf-8", "replace").splitlines()
    return sum(1 for x in difflib.ndiff(a, b) if x[:1] in "+-")


def write_json(p: Path, d) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
