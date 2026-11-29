"""ループの本体（spec-loop 4〜6・8・10・11 章）。画面の操作は Chat に、コマンドの実行は runner に任せる。

テストでは Chat を架空の応答に差し替える（ブラウザを使わない）。
"""
from __future__ import annotations

import json
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .. import errors as E
from ..io import console
from ..paths import new_token
from ..protocol import chars, rules, textfile, writer
from ..protocol.parse import FileBlock, parse
from ..protocol.paths import ALWAYS_DENY, allow_write, check_path, matches, norm_path, path_key, real_target
from ..runtime import execjob
from ..security import masking as M
from ..security.secretfiles import is_secret_file
from . import evaluate as EV
from . import prompt as P
from . import scan as S
from .definition import LoopDef, approval_hash
from .execute import ExecRun, run_all

LONG_EVERY = 5               # 長い版の規則を送るターンの間隔（spec-agent 3.1）
ELIDED_NEAR = 0.8            # 省略が出力の上限の 8 割を超えるファイルで起きたら、上限を超えたとみなす（6.4）
RETRY_CODES_RESEND = {"E_STALE_BASE", "E_STALE_CONTEXT", "E_EXISTS_UNSEEN"}

REASON_TEXT = {
    "success": "目標を達成しました", "max_rounds": "最大ラウンド数に達しました", "no_improve": "改善が止まりました",
    "same_failure": "同じ失敗が続きました", "protocol_error": "回答の書式の誤りが続きました", "no_proposal": "AI から改善案が出なくなりました",
    "too_large": "1 回の回答で書き換えられる大きさを超えました", "budget": "送信の予算か時間の上限に達しました",
    "rate_limited": "サイトの利用の上限に達しました", "login_required": "ログインが要ります", "selector_missing": "画面の操作に失敗しました",
    "interrupted": "取り消しました", "safety": "安全のために止めました", "write_failed": "書き込みに失敗しました",
    "input_too_large": "送る本文が上限を超えました", "timeout": "回答の待ちが時間切れになりました",
    "browser_crashed": "ブラウザが異常終了しました", "baseline_failed": "基準の実行ができませんでした",
    "error": "エラーで止めました",
}


@dataclass
class Answer:
    segments: list
    text: str
    filler: str | None = None
    conversation_url: str | None = None


@dataclass
class Turn:
    kind: str                       # proposal / protocol_error / stop / no_write
    changes: list = field(default_factory=list)
    description: str = ""
    code: str | None = None
    reason: str | None = None
    message: str = ""


class _Issue(Exception):
    def __init__(self, code: str, message: str, resend: set | None = None, stop: str | None = None):
        super().__init__(message)
        self.code, self.message, self.resend, self.stop = code, message, resend or set(), stop


class _Stop(Exception):
    def __init__(self, reason: str, message: str = ""):
        super().__init__(message or REASON_TEXT.get(reason, reason))
        self.reason, self.message = reason, message or REASON_TEXT.get(reason, reason)


def build_masker(defn: LoopDef, cfg) -> M.Masker:
    """masking: default / <名前>（手元の masking\\<名前>.yaml）/ {add: [...]}（spec-security 4.2）。"""
    base = M.builtin_rules(workspace=defn.workspace)
    extra: list = []
    m = defn.masking
    if isinstance(m, str) and m != "default":
        p = cfg.paths.masking / f"{m}.yaml"
        try:
            d = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as e:
            raise E.UsageError(f"マスキングの規則 {m} を読めません: {e}") from None
        if d.get("base") == "none":
            base = []
        extra = M.rules_from_yaml(d, trusted=True)
    elif isinstance(m, dict):
        items = m.get("add") or []
        extra = M.rules_from_yaml({"rules": [x for x in items if isinstance(x, dict)],
                                   "literals": [x for x in items if isinstance(x, str)]}, trusted=False)
    return M.Masker(base + extra)


def describe_change(segments: list) -> str:
    for s in segments:
        if s.kind != "text":
            continue
        for line in s.text.split("\n"):
            t = line.strip().strip("*#>- ").strip()
            if t and not t.startswith("LLMC-") and not t.startswith("`"):
                return t[:300]   # 伏せてから切る（prompt.history_text）
    return ""


def no_protocol_hint(text: str) -> str | None:
    t = text.lower()
    if re.search(r"(上限|長すぎ|too long|大きすぎ|出力できません|対応できません|お応えできません)", t):
        return "limit"
    if re.search(r"(blob:|sandbox:|ダウンロード|download)", t):
        return "tool"
    if text.rstrip().endswith(("？", "?")):
        return "question"
    return None


class Loop:
    def __init__(self, defn: LoopDef, cfg, prof: dict, chat_factory, *, run_id: str, run_dir: Path, log=None,
                 keys=None, runner=execjob.run, sends=None, site: str | None = None, err=console.err,
                 skip_baseline: bool = False, keep_raw: bool = False, now=time.time, sleep=time.sleep):
        self.defn, self.cfg, self.prof = defn, cfg, prof
        self.chat_factory, self.chat = chat_factory, None
        self.run_id, self.run_dir = run_id, run_dir
        self.log = log or (lambda *a, **k: None)
        self.keys, self.runner, self.sends, self.site = keys, runner, sends, site
        self.err, self.skip_baseline, self.keep_raw = err, skip_baseline, keep_raw
        self.now, self.sleep = now, sleep
        self.ws = defn.workspace
        self.masker = build_masker(defn, cfg)
        self.asm = P.Assembler(self.masker)
        self.limit_out = int(prof["limits"]["max_output_chars"])
        self.limit_in = int(prof["limits"]["max_input_chars"])
        self.recs: list[EV.RoundRec] = []
        self.best: EV.RoundRec | None = None
        self.n_sends = 0
        self.send_times: list[float] = []
        self.chat_chars = 0
        self.conv_turns = 0
        self.conv_url: str | None = None
        self.sent_sha: dict = {}          # この会話で全文を送ったファイルの sha
        self.seen: dict = {}              # この会話で AI にどう見せたか（full / omitted / partial。最後の見せ方）
        self.force_new_chat = False
        self.retried_new_chat = False
        self.file_hist: dict = {}         # path_key → {"rel", "target", "orig", "after": {n: bytes|None}, "last"}
        self.t0 = now()
        self._interrupted = False
        self.last = None                  # (RoundRec, [ExecRun], ws_change, protect_note)

    # ------------------------------------------------------------ 共通

    def _check_cancel(self) -> None:
        if self.keys is not None and (self._interrupted or self.keys.pressed()):
            self._interrupted = True
            raise E.Cancelled("取り消しました")

    def _state(self, **kw) -> None:
        d = {"run_id": self.run_id, "definition": str(self.defn.path), "name": self.defn.name,
             "approval": approval_hash(self.defn, self.cfg), "round": len([r for r in self.recs if r.kind != "baseline"]),
             "conversation_url": self.conv_url, "sends": self.n_sends,
             "best": self.best.n if self.best else None, "at": self.now()}
        d.update(kw)
        EV.write_json(self.run_dir / "state.json", d)

    def _rdir(self, n: int) -> Path:
        return self.run_dir / "rounds" / f"{n:03d}"

    # ------------------------------------------------------------ 実行と評価

    def _exec(self, n: int) -> tuple[EV.Evaluation, list, dict, str | None]:
        rd = self._rdir(n)
        before = S.scan(self.ws, self.defn.scan_exclude)
        guard = S.ProtectGuard(self.ws, self.defn.write_protect, self.defn.scan_exclude)
        prot = list(before)
        if getattr(before, "truncated", False):
            self.err(f"ワークスペースのファイルが多いので、走査を {S.SCAN_MAX_FILES:,} 件で打ち切りました（変更禁止のパスは全部調べます）")
            prot = sorted(set(prot) | set(S.protected_files(self.ws, self.defn.write_protect, self.defn.scan_exclude)))
        guard.before(prot)
        fp0 = S.fingerprint(S.llmc_data_targets(self.cfg.paths))
        repeat = int(self.defn.metric["repeat"]) if self.defn.metric else 1
        runs = []
        for k in range(repeat):
            self._check_cancel()
            er = run_all(self.defn, rd / "exec" / f"r{k + 1}", keys=self.keys, runner=self.runner)
            runs.append(er)
            if er.cancelled:
                raise E.Cancelled("実行を取り消しました")
            if not er.started:
                break
        after = S.scan(self.ws, self.defn.scan_exclude)
        prot_after = list(after)
        if getattr(after, "truncated", False):
            prot_after = sorted(set(prot_after) | set(S.protected_files(self.ws, self.defn.write_protect, self.defn.scan_exclude)))
        restored, failed = guard.after(prot_after)   # 止める場合も、変更禁止のファイルは先に戻す
        fp1 = S.fingerprint(S.llmc_data_targets(self.cfg.paths))
        bad = S.changed_targets(fp0, fp1)
        if bad:
            raise E.SafetyStop("実行の間に llmc のデータか llmc 自身が変わったので止めます（E_LLMC_DATA_CHANGED）: "
                               + ", ".join(bad[:5]))
        change = S.diff(before, after)
        ev = EV.judge(self.defn, runs)
        note = None
        if restored or failed:
            ev.success = False
            ev.checks.append(("E_PROTECTED_CHANGED", False))
            parts = []
            if restored:
                parts.append("写しから戻した: " + ", ".join(restored))
            if failed:
                parts.append("戻せなかった: " + ", ".join(failed))
            note = "実行の間に変更禁止のファイルが変わりました（" + "。".join(parts) + "）"
            self.err(note)
        EV.write_json(rd / "metrics.json", ev.to_json())
        EV.write_json(rd / "scan.json", change)
        return ev, runs, change, note

    # ------------------------------------------------------------ 本体

    def run(self) -> dict:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self.defn.path, self.run_dir / "loop.yaml")
        writer.recover(self.cfg.paths.journal, self.err)
        self._state(phase="prepare")
        reason, message = None, ""
        try:
            if not self.skip_baseline:
                self.err("基準の実行（ラウンド 0）…")
                ev, runs, change, note = self._exec(0)
                first = runs[0].results[0] if runs and runs[0].results else None
                if not runs[0].started or (first is not None and first.timed_out):
                    raise _Stop("baseline_failed", "基準の実行のコマンドを起動できないか、時間切れになりました。送信せずに止めます"
                                + (f"（{first.stderr.strip()[:200]}）" if first is not None and first.stderr.strip() else ""))
                rec = EV.RoundRec(0, "baseline", evaluation=ev)
                self.recs.append(rec)
                if ev.success:
                    self.best = rec
                self.last = (rec, runs, change, note)
                self._report(rec)
            reason = self._rounds()
        except _Stop as s:
            reason, message = s.reason, s.message
        except E.Cancelled:
            reason = "interrupted"
        except E.RateLimited as e:
            if self.sends is not None and self.site:
                self.sends.mark_rate_limited(self.site)
            reason, message = "rate_limited", e.message
        except E.LoginRequired as e:
            reason, message = "login_required", e.message
        except E.LocalLimit as e:
            reason, message = "budget", e.message
        except E.InputTooLarge as e:
            reason, message = "input_too_large", e.message
        except E.SafetyStop as e:
            reason, message = "safety", e.message
        except E.SiteError as e:
            reason, message = "selector_missing", e.message
        except E.BrowserCrashed as e:
            reason, message = "browser_crashed", e.message
        except E.TimeoutError_ as e:
            reason, message = "timeout", e.message
        except E.WriteError as e:
            reason, message = "write_failed", e.message
        except E.LlmcError as e:   # 途中で何が起きても、後始末（最良への戻し・記録）を通す
            reason, message = "error", e.message
        except Exception as e:  # noqa: BLE001
            self.log("loop_crash", kind=type(e).__name__)
            reason, message = "error", f"想定していないエラーで止めました（{type(e).__name__}）"
        return self._finish(reason, message)

    def _budget(self) -> None:
        st = self.defn.stop
        if self.n_sends >= int(st["max_sends"]):
            raise _Stop("budget", f"送信の予算（{st['max_sends']} 回）を使い切りました")
        if st.get("max_minutes") and self.now() - self.t0 > float(st["max_minutes"]) * 60:
            raise _Stop("budget", f"時間の上限（{st['max_minutes']} 分）に達しました")

    def _budget_low(self) -> bool:
        """残りの送信が少ないか（11 章。読み取り要求を受け付けず、1 ターンで終えてもらう）。予算そのものが小さいときは使わない。"""
        total = int(self.defn.stop["max_sends"])
        return total > 6 and total - self.n_sends <= 3

    def _wait_hourly(self) -> None:
        per_hour = int(self.defn.stop.get("max_sends_per_hour") or 0)
        if not per_hour:
            return
        last_msg = 0.0
        while True:
            now = self.now()
            # run をまたいで数える（state\sends.jsonl。送信のボタンを押す前に記録している。11 章）
            times = self.sends._times(now - 3600) if self.sends is not None else self.send_times
            recent = sorted(t for t in times if t > now - 3600)
            if len(recent) < per_hour:
                return
            wait = recent[0] + 3600 - now
            if now - last_msg > 60:
                self.err(f"利用量の上限（1 時間に {per_hour} 回）で待機中です（あと {max(1, int(wait // 60))} 分）")
                last_msg = now
            self._check_cancel()
            self.sleep(min(5.0, max(0.1, wait)))

    def _rounds(self) -> str:
        st = self.defn.stop
        no_improve = 0
        same_key, same_n = None, 0
        proto = 0
        for n in range(1, st["max_rounds"] + 1):
            self._budget()
            self._check_cancel()
            self._state(phase="request", current=n)
            t = self._round_turns(n)
            if t.kind == "stop":
                raise _Stop(t.reason, t.message)
            if t.kind == "protocol_error":
                rec = EV.RoundRec(n, "protocol_error", code=t.code)
                self.recs.append(rec)
                self._report(rec)
                proto += 1
                if proto >= int(st["protocol_error_rounds"]):
                    if self.retried_new_chat:
                        raise _Stop("protocol_error", f"回答の書式の誤りが続きました（{t.code}）")
                    self.retried_new_chat = True
                    self.force_new_chat = True
                    proto -= 1
                    self.err("書式の誤りが続いたので、次のラウンドは新しい会話でやり直します")
                no_improve += 1
                if self.defn.metric and no_improve >= int(st["no_improve_rounds"]):
                    raise _Stop("no_improve")
                continue
            proto = 0
            if not t.changes:
                rec = EV.RoundRec(n, "no_write", code="変更なし", description=t.description)
                self.recs.append(rec)
                self._report(rec)
                no_improve += 1
                if self.defn.metric and no_improve >= int(st["no_improve_rounds"]):
                    raise _Stop("no_improve")
                continue
            self._state(phase="write", current=n)
            lines = self._write(n, t.changes)
            self._state(phase="exec", current=n)
            ev, runs, change, note = self._exec(n)
            rec = EV.RoundRec(n, "ok" if ev.success else "failed", evaluation=ev, changed=[c.rel for c in t.changes],
                              lines_changed=lines, description=t.description)
            self.recs.append(rec)
            self.last = (rec, runs, change, note)
            prev_best = self.best
            if ev.success and (prev_best is None or prev_best.evaluation is None or not prev_best.evaluation.success
                               or EV.is_better(rec, prev_best, self.defn.metric and self.defn.metric["direction"])):
                self.best = rec
            improved = ev.success and self.defn.metric and (
                prev_best is None or prev_best.evaluation.metric is None
                or EV.delta_ok(ev.metric, prev_best.evaluation.metric, self.defn.metric["direction"], self.defn.metric.get("min_delta")))
            self._report(rec)
            self._state(phase="evaluated", current=n)
            if ev.success and st.get("on_success"):
                return "success"
            if ev.success:
                same_key, same_n = None, 0
            else:
                rec.failure_key = EV.failure_key(self.defn, ev, runs[-1])
                same_n = same_n + 1 if rec.failure_key == same_key else 1
                same_key = rec.failure_key
                if same_n >= int(st["same_failure_rounds"]):
                    raise _Stop("same_failure", f"同じ失敗が {same_n} ラウンド続きました（{rec.failure_key[:80]}）")
            no_improve = 0 if improved else no_improve + 1
            if self.defn.metric and no_improve >= int(st["no_improve_rounds"]):
                return "no_improve"
        return "max_rounds"

    def _report(self, rec: EV.RoundRec) -> None:
        ev = rec.evaluation
        if rec.kind == "baseline":
            head = "基準"
        else:
            head = f"ラウンド {rec.n}"
        if rec.kind == "protocol_error":
            self.err(f"{head}: 形式違反（{rec.code}）")
            return
        if rec.kind == "no_write":
            self.err(f"{head}: 書き込みなし（{rec.code}）")
            return
        m = ""
        if self.defn.metric and ev is not None:
            m = f" {self.defn.metric['name']}=" + ("取れず" if ev.metric is None else f"{ev.metric:g}")
        mark = "（最良）" if self.best is rec else ""
        self.err(f"{head}: {'成功' if ev.success else '失敗'}{m}{mark}" + (f"  {rec.description}" if rec.description else ""))
        self.log("round", n=rec.n, success=ev.success, metric=ev.metric)

    # ------------------------------------------------------------ 書き込み

    def _write(self, n: int, changes: list) -> int:
        lines = sum(EV.changed_lines(c.orig, c.new) for c in changes)
        try:
            writer.apply(changes, journal_dir=self.cfg.paths.journal, run_dir=self._rdir(n), run_id=f"{self.run_id}-r{n:03d}",
                         workspace=self.ws)
        except writer.WriteFailed as e:
            raise E.WriteError(str(e)) from None
        for c in changes:
            k = path_key(c.rel)
            h = self.file_hist.setdefault(k, {"rel": c.rel, "target": c.target, "orig": c.orig, "after": {}})
            h["after"][n] = c.new
            h["last"] = c.new
        return lines

    # ------------------------------------------------------------ 送る

    def _ctx_files(self) -> list[P.CtxFile]:
        out = []
        for f in self.defn.context_files:
            rel = norm_path(f)
            try:
                p = real_target(self.ws, rel, for_write=False)
                raw = p.read_bytes()
            except (ValueError, OSError):
                continue
            info = textfile.detect(raw, rel)
            if info.kind != "text":
                continue
            out.append(P.CtxFile(rel, raw, info))
        return out

    def _send(self, parts: list, tid: str, sent: P.Sent) -> Answer:
        self._budget()
        self._wait_hourly()
        self._check_cancel()
        text = P.finalize_masked_counts(self.asm.build(parts))
        if len(text) > self.limit_in:
            raise E.InputTooLarge(f"送る本文が {len(text):,} 文字で、上限 {self.limit_in:,} 文字を超えます（E_PROMPT_TOO_LARGE）")
        sent.text = text
        if self.sends is not None:
            if not getattr(self, "ignore_rate_limit", False):
                self.sends.check_rate_limited(self.site)
            self.sends.check(self.cfg.get("limits.sends_per_hour"), self.cfg.get("limits.sends_per_day"))
        if len(self.masker.table):
            self.masker.table.save(self.run_dir / "masks.json")
        if self.chat is None:
            self.err("Edge を開いています…")
            self.chat = self.chat_factory()
        self.n_sends += 1
        self.send_times.append(self.now())
        self.conv_turns += 1
        ans = self.chat.ask(text, tid)
        self.chat_chars += len(text) + len(ans.text)
        if ans.conversation_url:
            self.conv_url = ans.conversation_url
        for k, sha in sent.full.items():
            self.sent_sha[k] = sha
            self.seen[k] = "full"
        for k in sent.omitted:
            self.seen[k] = "omitted"
        for k in sent.partial:
            if self.seen.get(k) != "full":   # 全文を見せた後の一部の読み取りは、全文を見たままとする
                self.seen[k] = "partial"
        return ans

    def _new_chat_if_needed(self, n: int) -> bool:
        c = self.defn.chat
        need = self.force_new_chat
        if c.get("mode") == "new_each_round" and n > 1:
            need = True
        if c.get("mode") == "new_every" and n > 1 and (n - 1) % int(c["new_every"]) == 0:
            need = True
        if self.chat_chars and self.chat_chars + self.limit_in // 2 > int(c.get("max_chars", 100000)):
            need = True
        if self.chat is None:
            return True
        if need:
            self.chat.new_chat()
            self.sent_sha, self.seen, self.chat_chars, self.conv_turns = {}, {}, 0, 0
            self.force_new_chat = False
            self.err("新しい会話に移ります")
            return True
        return self.conv_turns == 0

    def _round_parts(self, n: int, tid: str, long: bool, scale: float, hist_n: int | None, head_other: bool,
                     sent: P.Sent) -> list:
        d = self.defn
        budget_low = self._budget_low()
        ctx = self._ctx_files()
        # 先に、送る部分のすべてから値を集める（ログや履歴は伏せてから切るので、その前に文脈の秘密を知っておく）
        try:
            self.masker.collect(d.goal + "\n" + "\n".join(d.constraints), "request")
            for f in ctx:
                self.masker.collect(f.text, P.source_of(f.rel))
        except M.PlaceholderPresent:
            raise E.UsageError("送る中身に伏せ字の形（@@LLMC-MASK-）が元からあるので送れません（spec-security 4.4）") from None
        parts = [P.Part(rules.header(tid) + "\n\n", None), P.Part(P.rules_text(d, long) + "\n\n", None),
                 P.Part(P.task_text(d, n, self.limit_out) + "\n\n", "request", encode=True),
                 P.Part(P.paths_text(d, self.limit_out, budget_low) + "\n\n", None)]
        if self.last is not None:
            rec, runs, change, note = self.last
            parts.append(P.Part(P.result_text(rec.n, rec.evaluation, runs, d, change, scale, baseline=rec.kind == "baseline",
                                              protect_note=note, masker=self.masker) + "\n\n", "done:exec", encode=True))
        if d.feedback.get("history") == "summary" and self.recs:
            parts.append(P.Part(P.history_text(self.recs, self.best.n if self.best else None, d, hist_n, masker=self.masker)
                                + "\n\n", "done:history", encode=True))
        parts.append(P.Part("## 現在のファイル（文脈）\n", None))
        for f in ctx:
            k = path_key(f.rel)
            writable = matches(f.rel, d.write_allow) and not matches(f.rel, d.write_protect)
            if d.omit_unchanged and self.sent_sha.get(k) == f.sha:
                parts += P.ctx_parts(f, "unchanged")
                sent.omitted[k] = f.sha
                continue
            state = None if k not in self.sent_sha else "changed"
            head = 50 if (head_other and not writable) else None
            parts += P.ctx_parts(f, state, head, masker=self.masker)
            if head is not None and len(f.text.split("\n")) > head:
                sent.partial.add(k)
            else:
                sent.full[k] = f.sha
            sent.bodies[k] = f.text
        parts.append(P.Part("\n" + rules.header(tid), None))
        return parts

    def _first_parts(self, n: int, tid: str, long: bool) -> tuple[list, P.Sent]:
        """予算に収まるまで削る（5.2）。"""
        tries = [(1.0, None, False), (0.5, None, False), (0.25, None, False), (0.25, 3, False), (0.25, 3, True)]
        sizes = {}
        for scale, hist_n, head_other in tries:
            sent = P.Sent("")
            parts = self._round_parts(n, tid, long, scale, hist_n, head_other, sent)
            text = P.finalize_masked_counts(self.asm.build(parts))
            if len(text) <= self.limit_in:
                return parts, sent
            sizes = {"全体": len(text)}
        ctx = sum(len(f.text) for f in self._ctx_files())
        raise E.InputTooLarge(f"1 ラウンドのプロンプトが上限 {self.limit_in:,} 文字に収まりません"
                              f"（全体 {sizes.get('全体', 0):,} 文字、うち文脈のファイル {ctx:,} 文字。E_PROMPT_TOO_LARGE）")

    def _followup_parts(self, tid: str, long: bool, body: str, resend: set, extra: list | None = None) -> tuple[list, P.Sent]:
        sent = P.Sent("")
        parts = [P.Part(rules.header(tid) + "\n\n", None)]
        if long:
            parts.append(P.Part(P.rules_text(self.defn, True) + "\n\n", None))
        parts.append(P.Part(body + "\n\n", None))   # llmc の文（AI の回答の伏せ字を含みうるので、伏せ直さない）
        files = {path_key(f.rel): f for f in self._ctx_files()}
        if resend:
            parts.append(P.Part("## 送り直すファイル（最新の全文）\n", None))
            for rel in sorted(resend):
                k = path_key(rel)
                f = files.get(k) or self._read_file(rel)
                if f is None:
                    continue
                parts += P.ctx_parts(f, "changed" if k in self.sent_sha else None)
                sent.full[k] = f.sha
                sent.bodies[k] = f.text
        parts += extra or []
        parts.append(P.Part("\n" + rules.header(tid), None))
        return parts, sent

    def _can_send(self, rel: str) -> bool:
        """送り直してよいファイル: 書き込みか読み取りを許したパスで、常時禁止・秘密の置き場所でないもの。"""
        d = self.defn
        if check_path(rel) or matches(rel, ALWAYS_DENY) or is_secret_file(rel, self.cfg.get("security.secret_files_allow") or []):
            return False
        return matches(rel, d.read_allow) or (matches(rel, d.write_allow) and not matches(rel, d.write_protect))

    def _read_file(self, rel: str) -> P.CtxFile | None:
        rel = norm_path(rel)
        if not self._can_send(rel):
            return None
        try:
            raw = real_target(self.ws, rel, for_write=False).read_bytes()
        except (ValueError, OSError):
            return None
        info = textfile.detect(raw, rel)
        return P.CtxFile(rel, raw, info) if info.kind == "text" else None

    # ------------------------------------------------------------ 1 ラウンドのターン（6 章）

    def _round_turns(self, n: int) -> Turn:
        d, lim = self.defn, self.defn.limits
        new_conv = self._new_chat_if_needed(n)
        long = new_conv or self.conv_turns % LONG_EVERY == 0
        tid = new_token()
        parts, sent = self._first_parts(n, tid, long)
        turns = retries = continues = reads = 0
        asked_format = False
        pending: dict = {}           # path_key → FileBlock（途中切れの回答で完成したもの）
        pending_del: dict = {}
        remaining: list | None = None
        description = ""
        while True:
            if turns >= int(lim["max_turns_per_round"]):
                return Turn("protocol_error", code="E_TOO_MANY_TURNS")
            ans = self._send(parts, tid, sent)
            turns += 1
            tdir = self._rdir(n) / "turns" / f"{turns:02d}"
            tdir.mkdir(parents=True, exist_ok=True)
            (tdir / "sent.txt").write_text(sent.text, encoding="utf-8")
            if self.keep_raw:
                (tdir / "answer.txt").write_text(ans.text, encoding="utf-8")
            prop = parse(ans.segments, tid, rev=rules.rev(), base_texts=sent.bodies)
            EV.write_json(tdir / "parse.json", {"kind": prop.kind, "errors": [e.code for e in prop.errors],
                                                "warnings": [w.code for w in prop.warnings], "plan": prop.plan,
                                                "files": [f.path for f in prop.files], "reads": [r.path for r in prop.reads]})
            self.log("parsed", n=n, turn=turns, kind=prop.kind, code=",".join(sorted(prop.error_codes()))[:80])
            description = describe_change(ans.segments) or description
            filler = ans.filler
            tid = new_token()

            if prop.kind == "no_protocol":
                hint = no_protocol_hint(ans.text)
                if hint == "limit":
                    return Turn("stop", reason="too_large",
                                message="AI が出力の上限を理由に断りました。1 回の回答で書き換えられる大きさを超えています")
                if asked_format:
                    return Turn("protocol_error", code="E_NO_PROTOCOL")
                asked_format = True
                msg = {"tool": "ファイルをツールで作らず、テキストで出力してください（E_TOOL_ARTIFACT）。",
                       "question": "質問には答えられません。必要なら前提を置いたうえで、提案してください。"}.get(hint, "")
                parts, sent = self._followup_parts(tid, True, f"前の回答に書式（LLMC-PLAN・LLMC-FILE・LLMC-DONE）がありませんでした。{msg}"
                                                   "書式を守って、提案全体を書いてください。改善案が無ければ LLMC-DONE だけを書いてください。", set())
                continue

            if prop.kind == "empty" and not pending and not pending_del:
                if d.stop.get("on_empty", True):
                    return Turn("stop", reason="no_proposal")
                return Turn("no_write", code="改善案なし")

            if prop.reads and prop.kind == "complete":
                parts, sent = self._answer_reads(prop.reads, tid, reads)
                reads += len(prop.reads)
                continue

            if prop.kind == "truncated":
                if "E_SPLIT_BLOCK" in prop.error_codes():
                    if retries >= int(lim["retry_max"]):
                        return Turn("protocol_error", code="E_SPLIT_BLOCK")
                    retries += 1
                    pending, pending_del, remaining = {}, {}, None
                    parts, sent = self._followup_parts(tid, True, "ファイルのコードブロックが途中で分かれました（E_SPLIT_BLOCK）。"
                                                       "中身にあるバッククォートの連続より長いフェンスで囲んで、提案全体を書き直してください。", set())
                    continue
                if continues >= int(lim["continue_max"]):
                    return Turn("protocol_error", code="E_NO_DONE")
                continues += 1
                plan = remaining if remaining is not None else prop.plan
                for f in prop.files:
                    pending[path_key(f.path)] = f
                for x in prop.deletes:
                    pending_del[path_key(x)] = x
                if not plan:
                    pending, pending_del, remaining = {}, {}, None
                    parts, sent = self._followup_parts(tid, False, "前の回答が途中で切れ、計画も読み取れませんでした。提案全体を最初から書いてください。", set())
                    continue
                remaining = [(op, x) for op, x in plan if op in ("write", "delete")
                             and path_key(x) not in pending and path_key(x) not in pending_del]
                if not remaining:
                    remaining = [(op, x) for op, x in plan if op in ("write", "delete")]
                ctx_keys = {path_key(f.rel) for f in self._ctx_files()}
                resend = {x for op, x in remaining if op == "write" and path_key(x) in ctx_keys}
                listing = "\n".join(f"- {op} \"{x}\"" for op, x in remaining)
                parts, sent = self._followup_parts(tid, False, "前の回答は途中で切れました。計画のうち、まだ完成していない次の項目だけを、"
                                                   f"同じ書式（計画・ファイル・終了行）で書いてください。\n{listing}", resend)
                continue

            if prop.kind == "invalid":
                codes = prop.error_codes()
                if "E_ELIDED" in codes and self._elided_near_limit(prop):
                    return Turn("stop", reason="too_large", message="ファイルの途中が省略されました。1 回の回答で書き換えられる大きさを超えています")
                if retries >= int(lim["retry_max"]):
                    return Turn("protocol_error", code=sorted(codes)[0] if codes else "E_INVALID")
                retries += 1
                pending, pending_del, remaining = {}, {}, None
                msgs = "\n".join(f"- {e.code}: {e.message}" + (f"（{e.path}）" if e.path else "") for e in prop.errors[:5])
                parts, sent = self._followup_parts(tid, True, f"前の回答には次の問題がありました。\n{msgs}\n同じ依頼について、提案全体をもう一度、書式を守って書いてください。", set())
                continue

            # complete（途中切れの続きなら、保留のものと合わせる）
            if remaining is not None:
                want = {(op, path_key(x)) for op, x in remaining}
                got = {(op, path_key(x)) for op, x in prop.plan}
                if got - want:
                    if retries >= int(lim["retry_max"]):
                        return Turn("protocol_error", code="E_PLAN_CHANGED")
                    retries += 1
                    pending, pending_del, remaining = {}, {}, None
                    parts, sent = self._followup_parts(tid, True, "続きの回答の計画が、元の計画の残りと違いました（E_PLAN_CHANGED）。提案全体を最初から書いてください。", set())
                    continue
            files = dict(pending)
            for f in prop.files:
                files[path_key(f.path)] = f
            dels = dict(pending_del)
            for x in prop.deletes:
                dels[path_key(x)] = x
            if remaining is not None:
                # 元の計画の全項目が揃ったときだけ書き込む（spec-file-protocol 6.7。全件か無しか）
                missing = [(op, x) for op, x in remaining
                           if path_key(x) not in (files if op == "write" else dels)]
                if missing:
                    if continues >= int(lim["continue_max"]):
                        return Turn("protocol_error", code="E_NO_DONE")
                    continues += 1
                    pending, pending_del, remaining = files, dels, missing
                    ctx_keys = {path_key(f.rel) for f in self._ctx_files()}
                    listing = "\n".join(f"- {op} \"{x}\"" for op, x in missing)
                    parts, sent = self._followup_parts(
                        tid, False, "計画のうち、次の項目がまだ出ていません。この項目だけを、同じ書式（計画・ファイル・終了行）で書いてください。\n"
                        + listing, {x for op, x in missing if op == "write" and path_key(x) in ctx_keys})
                    continue
            try:
                changes = self._accept(list(files.values()), list(dels.values()), sent, filler)
            except _Issue as i:
                if i.stop:
                    return Turn("stop", reason=i.stop, message=i.message)
                # 送り直せるファイルがあるときだけ、出し直しの回数に数えない（送り直せないなら同じ依頼の繰り返しになる）
                can_resend = i.code in RETRY_CODES_RESEND and any(
                    self._read_file(x) is not None or path_key(x) in {path_key(f.rel) for f in self._ctx_files()} for x in i.resend)
                if not can_resend:
                    if retries >= int(lim["retry_max"]):
                        return Turn("protocol_error", code=i.code)
                    retries += 1
                pending, pending_del, remaining = {}, {}, None
                parts, sent = self._followup_parts(tid, not can_resend,
                                                   f"前の回答は採用できませんでした（{i.code}: {i.message}）。同じ依頼について、提案全体をもう一度書いてください。",
                                                   i.resend)
                continue
            return Turn("proposal", changes=changes, description=description)

    def _elided_near_limit(self, prop) -> bool:
        for e in prop.errors:
            if e.code == "E_ELIDED" and e.path:
                try:
                    size = len(real_target(self.ws, norm_path(e.path), for_write=False).read_bytes().decode("utf-8", "replace"))
                except (ValueError, OSError):
                    continue
                if size >= self.limit_out * ELIDED_NEAR:
                    return True
        return False

    def _answer_reads(self, reqs: list, tid: str, done: int) -> tuple[list, P.Sent]:
        """読み取り要求に、許可した範囲だけ返す（spec-file-protocol 7 章）。"""
        d = self.defn
        budget_low = self._budget_low()
        extra, total = [], 0
        sent_full: dict = {}
        bodies: dict = {}
        partial: set = set()
        for i, r in enumerate(reqs):
            rel = norm_path(r.path)
            why = check_path(rel)
            reason = None
            if why:
                reason = "invalid"
            elif budget_low:
                reason = "budget"
            elif done + i >= d.read_max_per_round:
                reason = "too_many"
            elif not matches(rel, d.read_allow) or matches(rel, ALWAYS_DENY) \
                    or is_secret_file(rel, self.cfg.get("security.secret_files_allow") or []):
                reason = "not_allowed"
            if reason:
                extra.append(P.denied_part(r.path, reason))
                continue
            try:
                p = real_target(self.ws, rel, for_write=False)
                raw = p.read_bytes()
            except (ValueError, OSError):
                extra.append(P.denied_part(r.path, "not_found"))
                continue
            info = textfile.detect(raw, rel)
            if info.kind != "text":
                extra.append(P.denied_part(r.path, "binary"))
                continue
            k = path_key(rel)
            # 全体を伏せてから行を選ぶ（切ってから伏せると、鍵の BEGIN 行や閉じる引用符が欠けて当たらない）。
            # grep も伏せた後の文に当てる（伏せた値を部分一致で探り当てさせない）
            masked = P.mask_whole(self.masker, info.text or "", P.source_of(rel))
            lines = masked.split("\n")
            sel, rng = lines, None
            if r.grep:
                g = r.grep.lower()
                sel, rng = [x for x in lines if g in x.lower()], f"grep={r.grep}"
            if r.head:
                sel, rng = sel[: r.head], (rng + "+" if rng else "") + f"head={r.head}"
            elif r.tail:
                sel, rng = sel[-r.tail:], (rng + "+" if rng else "") + f"tail={r.tail}"
            elif r.lines:
                a, b = r.lines
                sel, rng = sel[max(0, a - 1): b], f"lines={a}-{b}"
            body = "\n".join(sel)
            left = int(d.limits["read_max_chars"]) - total
            if left <= 0:
                extra.append(P.denied_part(r.path, "too_large"))
                continue
            if len(body) > left:
                cut_at = left
                tok = body.rfind("@@LLMC-MASK-", 0, cut_at)
                if tok >= 0 and body.find("@@", tok + 12) + 2 > cut_at:
                    cut_at = tok   # 伏せ字の途中で切らない
                body, rng = body[:cut_at], (rng + "+" if rng else "") + "cut"
            total += len(body)
            f = P.CtxFile(rel, raw, info)
            extra += P.ctx_parts(f, None, masked_body=body, rng=rng)
            if rng is None:
                sent_full[k] = f.sha
                bodies[k] = f.text
            else:
                partial.add(k)
        parts, sent = self._followup_parts(tid, False, "読み取り要求への返答です（下の LLMC-CTX）。読み取った内容を踏まえて、改めて提案全体を書いてください。"
                                           "読み取りと書き込みを同じ回答に混ぜないでください。", set(), extra)
        sent.full.update(sent_full)
        sent.bodies.update(bodies)
        sent.partial |= partial
        return parts, sent

    # ------------------------------------------------------------ 回答の検証（spec-file-protocol 6.8・8・9）

    def _accept(self, files: list[FileBlock], deletes: list[str], sent: P.Sent, filler) -> list:
        d = self.defn
        if len(files) + len(deletes) > int(d.limits["max_files"]):
            raise _Issue("E_TOO_MANY_FILES", f"1 回の提案のファイルは {d.limits['max_files']} 個までです")
        secret_allow = self.cfg.get("security.secret_files_allow") or []
        root = self.cfg.paths.root.resolve()
        changes, total = [], 0
        for fb in files:
            rel = norm_path(fb.path)
            k = path_key(rel)
            dec = allow_write(rel, d.write_allow, d.write_protect, secret_allow)
            if not dec.ok:
                raise _Issue(dec.code, f"{fb.path}: {dec.reason}。書けるのは {', '.join(d.write_allow)}")
            try:
                target = real_target(self.ws, rel)
            except ValueError as e:
                raise _Issue("E_PATH_DENIED", f"{fb.path}: {e}") from None
            if target.resolve() == root or root in target.resolve().parents:
                raise _Issue("E_PATH_DENIED", f"{fb.path}: llmc のデータの中には書けません")
            if target.resolve() == d.path:   # ループ定義そのものは、write.allow に当たっても書かせない
                raise _Issue("E_PROTECTED", f"{fb.path} はループ定義のファイルなので書けません")
            cur = target.read_bytes() if target.exists() else None
            info = None
            if cur is not None:
                info = textfile.detect(cur, rel)
                if info.kind != "text":
                    raise _Issue("E_BINARY_TARGET", f"{fb.path} はテキストのファイルではないので書けません")
                # この会話で AI にどう見せたかを、base の値によらず確かめる（一部だけ見せたファイルを全文で上書きさせない）
                seen = self.seen.get(k)
                base = (fb.base or "").lower()
                if seen is None:
                    raise _Issue("E_EXISTS_UNSEEN", f"{fb.path} は既にあり、まだ中身を送っていません。最新の全文を送るので、"
                                 "それを踏まえて base に sha を書いて書き換えてください", {rel})
                if seen == "partial":
                    raise _Issue("E_PARTIAL_BASE", f"{fb.path} は一部だけを送ったファイルです。全文を送るので、それを踏まえて書き換えてください", {rel})
                if base in ("", "new") or base != P.sha8(cur):
                    raise _Issue("E_STALE_BASE", f"{fb.path} の base が最新の sha と違います（既にあるファイルは、送られた sha を base に書く）", {rel})
                if seen == "omitted" and d.resend_before_edit:
                    raise _Issue("E_STALE_CONTEXT", f"{fb.path} は中身を省いて送ったファイルです。全文を送り直します", {rel})
            lines, rw = chars.restore_lines(fb.lines, filler)
            unknown = next((w["codes"] for w in rw if w["code"] == "W_UNKNOWN_PLACEHOLDER"), None)
            if unknown:
                raise _Issue("E_UNKNOWN_PLACEHOLDER", f"{fb.path} に知らない代わりの記号 ⟦U+{unknown[0]}⟧ があります。"
                             "⟦U+ の記号は、送られたものだけを1文字も変えずに書き返してください")
            text = "\n".join(lines)
            loose_ok = {m.group(0) for m in M.LOOSE_TOKEN_RE.finditer(info.text or "")} if info else set()
            good, bad = M.find_tokens(text)
            bad = [b for b in bad if b not in loose_ok]
            if bad:
                raise _Issue("E_MASK_MALFORMED", f"形の崩れた伏せ字があります: {bad[0]}。@@LLMC-MASK-NNNN@@ の形のまま書き写してください")
            for t in good:
                e = self.masker.table.by_token.get(t)
                if e is None:
                    raise _Issue("E_UNKNOWN_MASK", f"存在しない伏せ字 {t} があります")
                if "file:" + k not in e.sources:
                    raise _Issue("E_MASK_MOVED", f"伏せ字 {t} は {fb.path} のものではありません。ほかのファイルに書かないでください")
                text = text.replace(t, e.value)
            if chars.suspect_link_html(text):
                raise _Issue("E_LINK_HTML", "URL がリンクの HTML になっています。URL はそのまま書いてください")
            if len(text) > self.limit_out:
                raise _Issue("E_TOO_LARGE", f"{fb.path} が {len(text):,} 文字で、上限 {self.limit_out:,} 文字を超えます", stop="too_large")
            total += len(text)
            for name, rx in d.content_deny:
                m = re.search(rx, text, re.M)
                if m:
                    line = text[: m.start()].count("\n") + 1
                    raise _Issue("E_CONTENT_DENIED", f"{fb.path} の {line} 行目が書き込みの禁止の規則（{name}）に当たります")
            try:
                data = textfile.render(text.split("\n"), rel, info)
            except textfile.Utf16NotSupported:
                raise _Issue("E_BINARY_TARGET", f"{fb.path} は UTF-16 です。v1 は書けません") from None
            except textfile.EncodeError as e:   # 文字そのものは示さない（伏せ字を戻した後の、秘密の値の 1 文字でありうる）
                raise _Issue("E_ENCODING", f"{fb.path} の {e.line} 行目に、このファイルの文字コードで表せない文字"
                             f"（U+{ord(e.ch):04X}）があります") from None
            if cur == data:
                continue
            changes.append(writer.Change(rel, target, data, orig=cur, existed=cur is not None))
        if total > self.limit_out:
            raise _Issue("E_TOO_LARGE", f"1 回の提案の合計が {total:,} 文字で、上限 {self.limit_out:,} 文字を超えます", stop="too_large")
        for x in deletes:
            rel = norm_path(x)
            if not d.write_delete:
                raise _Issue("E_PATH_DENIED", f"{x}: 削除は許可されていません")
            dec = allow_write(rel, d.write_allow, d.write_protect, secret_allow)
            if not dec.ok:
                raise _Issue(dec.code, f"{x}: {dec.reason}")
            try:
                target = real_target(self.ws, rel)
            except ValueError as e:
                raise _Issue("E_PATH_DENIED", f"{x}: {e}") from None
            if not target.is_file():
                raise _Issue("E_PATH_DENIED", f"{x} はありません")
            if target.resolve() == d.path:
                raise _Issue("E_PROTECTED", f"{x} はループ定義のファイルなので消せません")
            changes.append(writer.Change(rel, target, None, orig=target.read_bytes(), existed=True))
        return changes

    # ------------------------------------------------------------ 後始末（10.1）

    def _target_state(self, n: int) -> dict:
        out = {}
        for k, h in self.file_hist.items():
            ns = [r for r in h["after"] if r <= n]
            out[k] = h["after"][max(ns)] if ns else h["orig"]
        return out

    def _restore(self) -> dict:
        mode = self.defn.restore
        if mode in ("last", "none") or not self.file_hist:
            return {"mode": mode, "restored": [], "conflicts": []}
        n = self.best.n if (mode == "best" and self.best is not None) else 0
        want = self._target_state(n)
        changes, conflicts = [], []
        for k, h in self.file_hist.items():
            try:
                target = real_target(self.ws, h["rel"])   # 実行の間に途中をジャンクションに差し替えられていないか、確かめ直す
            except ValueError as e:
                conflicts.append(h["rel"])
                self.err(f"{h['rel']} は戻しません: {e}")
                continue
            cur = target.read_bytes() if target.exists() else None
            if cur != h["last"]:
                conflicts.append(h["rel"])       # ループの間に人が直した（10.1）
                continue
            if cur == want[k]:
                continue
            changes.append(writer.Change(h["rel"], target, want[k], orig=cur, existed=cur is not None))
        if changes:
            try:
                writer.apply(changes, journal_dir=self.cfg.paths.journal, run_dir=self.run_dir / "final",
                             run_id=f"{self.run_id}-final", workspace=self.ws)
            except writer.WriteFailed as e:
                self.err(f"最良の状態に戻せませんでした: {e}")
                return {"mode": mode, "restored": [], "conflicts": conflicts, "error": str(e)}
        if conflicts:
            self.err("ループの後に変わっていたので戻していないファイル: " + ", ".join(conflicts))
        return {"mode": mode, "round": n, "restored": [c.rel for c in changes], "conflicts": conflicts}

    def _finish(self, reason: str | None, message: str) -> dict:
        reason = reason or "max_rounds"
        restored = {}
        try:
            restored = self._restore()
        finally:
            done = [r for r in self.recs if r.kind != "baseline"]
            result = {
                "run_id": self.run_id, "stop_reason": reason, "stop_message": message or REASON_TEXT.get(reason, reason),
                "rounds": len(done), "sends": self.n_sends,
                "best": None if self.best is None else {"round": self.best.n, "metric": self.best.evaluation.metric},
                "baseline": None if not self.recs or self.recs[0].kind != "baseline" else
                {"success": self.recs[0].evaluation.success, "metric": self.recs[0].evaluation.metric},
                "restore": restored, "run_dir": str(self.run_dir),
            }
            self._state(phase="finished", stop_reason=reason)
            (self.run_dir / "summary.md").write_text(self._summary(result), encoding="utf-8")
            self.log("loop_end", reason=reason, rounds=len(done), sends=self.n_sends)
        return result

    def _summary(self, result: dict) -> str:
        d = self.defn
        mname = d.metric["name"] if d.metric else "指標"
        lines = [f"# ループ {d.name}（{self.run_id}）", "",
                 f"- 停止の理由: {result['stop_reason']}（{result['stop_message']}）",
                 f"- ラウンド: {result['rounds']}、送信: {result['sends']}",
                 f"- 最良: {'なし' if self.best is None else ('基準' if self.best.n == 0 else 'ラウンド ' + str(self.best.n))}",
                 f"- 終わりの戻し: {d.restore}", "",
                 f"| ラウンド | 結果 | {mname} | 変更 | 説明 |", "|---|---|---|---|---|"]
        for r in self.recs:
            ev = r.evaluation
            res = {"protocol_error": f"形式違反 {r.code}", "no_write": "書き込みなし"}.get(
                r.kind, "成功" if ev and ev.success else "失敗")
            m = "" if not ev or ev.metric is None else f"{ev.metric:g}"
            star = " ★" if self.best is r else ""
            lines.append(f"| {r.n} | {res}{star} | {m} | {', '.join(r.changed)} | {r.description.replace('|', '/')} |")
        return "\n".join(lines) + "\n"


def exit_for(reason: str) -> E.Exit:
    return {"input_too_large": E.Exit.INPUT_TOO_LARGE, "timeout": E.Exit.TIMEOUT, "browser_crashed": E.Exit.BROWSER_CRASHED,
            "baseline_failed": E.Exit.USAGE, "error": E.Exit.ERROR,
            "success": E.Exit.OK, "max_rounds": E.Exit.OK, "no_improve": E.Exit.LOOP_STOPPED, "same_failure": E.Exit.LOOP_STOPPED,
            "no_proposal": E.Exit.LOOP_STOPPED, "budget": E.Exit.LOOP_STOPPED, "protocol_error": E.Exit.PROTOCOL_ERROR,
            "too_large": E.Exit.TOO_LARGE, "rate_limited": E.Exit.RATE_LIMITED, "login_required": E.Exit.LOGIN_REQUIRED,
            "selector_missing": E.Exit.SITE_ERROR, "interrupted": E.Exit.CANCELLED, "safety": E.Exit.SAFETY_STOP,
            "write_failed": E.Exit.ERROR}.get(reason, E.Exit.ERROR)


def json_safe(d: dict) -> str:
    return json.dumps(d, ensure_ascii=False, default=str)
