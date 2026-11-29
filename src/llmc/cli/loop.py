"""`llmc loop run|validate|approve`（spec-loop、UC3）。"""
from __future__ import annotations

from .. import errors as E
from ..io import console
from ..loop import definition as D
from ..loop.engine import Answer, Loop, exit_for


class BrowserChat:
    """Loop の Chat を、画面の操作（Driver）でつなぐ。"""

    def __init__(self, rt, site: str, keys, sends, run_id: str, out, timeout: float | None):
        self.rt, self.site, self.keys, self.sends, self.run_id, self.out = rt, site, keys, sends, run_id, out
        self.timeout = timeout
        self.drv = rt.browser(site)
        self.drv.keys = keys
        info = self.drv.open()
        if info.get("relogin"):
            out.warnings.append({"code": E.W.RELOGIN.value, "message": "サインインのボタンを押しました"})

    def new_chat(self) -> None:
        self.drv.new_chat()

    def ask(self, prompt: str, tid: str) -> Answer:
        from ..browser.markdown import segments
        filler = self.drv.put(prompt)
        self.drv.send(tid, before_click=lambda: self.sends.record(self.site, self.run_id))
        console.err("回答を待っています…")
        res = self.drv.wait(tid, timeout=self.timeout)
        if res.cancelled:
            raise E.Cancelled("取り消しました")
        for w in res.warnings:
            self.out.warnings.append(w)
        segs = segments(res.html) if res.html else []
        if not segs and res.text:
            from ..browser.markdown import Segment
            segs = [Segment("text", res.text)]
        return Answer(segments=segs, text=res.text or "", filler=filler, conversation_url=res.conversation_url)


def _load(args, cfg):
    from ..config import load_profile
    defn = D.load(args.definition)
    site = args.site or defn.backend or cfg.get("default_site")
    cfg.check_site_allowed(site)
    prof = load_profile(site, cfg.paths)
    notes = D.check(defn, cfg, prof)
    return defn, site, prof, notes


def run_validate(args, cfg) -> dict:
    defn, site, prof, notes = _load(args, cfg)
    console.err(D.describe(defn))
    for n in notes:
        console.err("注意: " + n)
    approved = D.is_approved(defn, cfg)
    console.err("承認: " + ("記録あり" if approved else "まだです（llmc loop approve か、実行のときに確かめます）"))
    console.err("定義に誤りはありません")
    return {"valid": True, "notes": notes, "approved": approved, "site": site, "name": defn.name}


def _approve_interactive(defn, cfg, notes) -> None:
    console.err(D.describe(defn))
    for n in notes:
        console.err("注意: " + n)
    console.err("このループ定義のコマンドを実行し、上のパスに AI の書いたものを書き込みます。承認しますか？ [y/N] ")
    if input().strip().lower() not in ("y", "yes"):
        raise E.Cancelled("承認しませんでした")
    D.record_approval(defn, cfg)
    console.err("承認を記録しました")


def run_approve(args, cfg) -> dict:
    defn, site, prof, notes = _load(args, cfg)
    if console.interactive(args.non_interactive):
        _approve_interactive(defn, cfg, notes)
    elif args.yes:
        D.record_approval(defn, cfg)
    else:
        raise E.NeedsApproval("非対話では --yes を付けてください")
    return {"approved": True, "name": defn.name}


def run_loop(args, cfg, log, run_id: str, out: console.Out) -> dict:
    from ..runtime.keys import CtrlCAsKey
    from ..runtime.record import Sends
    from ..runtime.session import Runtime

    defn, site, prof, notes = _load(args, cfg)
    if args.max_rounds:
        defn.stop["max_rounds"] = min(int(args.max_rounds), defn.stop["max_rounds"])
    for n in notes:
        console.err("注意: " + n)
    if args.dry_run:
        return _dry_run(defn, cfg, prof, run_id, out, args)
    # 承認（3.3）。送信と実行の前に確かめる（Ctrl+C をキーとして読む前に、入力を求める）
    if not D.is_approved(defn, cfg):
        if args.approve_exec:
            D.record_approval(defn, cfg)
        elif console.interactive(args.non_interactive):
            _approve_interactive(defn, cfg, notes)
        else:
            raise E.NeedsApproval("このループ定義はまだ承認されていません。llmc loop approve か --approve-exec を使ってください")
    sends = Sends(cfg.paths)
    if not args.ignore_rate_limit:
        sends.check_rate_limited(site)
    run_dir = cfg.paths.run_dir("loop", run_id)
    with CtrlCAsKey() as keys, Runtime(cfg, "loop", log, wait_busy=args.wait_busy or 0) as rt:
        loop = Loop(defn, cfg, prof, lambda: BrowserChat(rt, site, keys, sends, run_id, out, args.timeout),
                    run_id=run_id, run_dir=run_dir, log=log, keys=keys, sends=sends, site=site,
                    skip_baseline=args.skip_baseline, keep_raw=args.keep_raw)
        loop.ignore_rate_limit = args.ignore_rate_limit
        console.err(f"ループ {defn.name} を始めます（最大 {defn.stop['max_rounds']} ラウンド。Ctrl+C で止めて後始末をします）")
        result = loop.run()
    console.err(f"終わりました: {result['stop_message']}（{result['rounds']} ラウンド、送信 {result['sends']} 回）。"
                f"記録: {run_dir}")
    if result.get("restore", {}).get("restored"):
        console.err(f"最良の状態に戻しました: {', '.join(result['restore']['restored'])}")
    code = exit_for(result["stop_reason"])
    if code != E.Exit.OK:
        cls = {E.Exit.LOOP_STOPPED: E.LoopStopped, E.Exit.PROTOCOL_ERROR: E.ProtocolError, E.Exit.TOO_LARGE: E.TooLarge,
               E.Exit.RATE_LIMITED: E.RateLimited, E.Exit.LOGIN_REQUIRED: E.LoginRequired, E.Exit.SITE_ERROR: E.SiteError,
               E.Exit.CANCELLED: E.Cancelled, E.Exit.SAFETY_STOP: E.SafetyStop, E.Exit.INPUT_TOO_LARGE: E.InputTooLarge,
               E.Exit.TIMEOUT: E.TimeoutError_, E.Exit.BROWSER_CRASHED: E.BrowserCrashed,
               E.Exit.USAGE: E.UsageError}.get(code, E.LlmcError)
        raise cls(result["stop_message"], detail={"partial": result})
    return result


def _dry_run(defn, cfg, prof, run_id, out, args) -> dict:
    """送信せずに、1 ラウンド目のプロンプトと予算の内訳を示す（spec-loop 11 章）。基準の実行はしない。"""
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as td:
        loop = Loop(defn, cfg, prof, lambda: None, run_id=run_id, run_dir=Path(td), skip_baseline=True)
        tid = "DRYRUN"
        parts, sent = loop._first_parts(1, tid, True)
        from ..loop import prompt as P
        text = P.finalize_masked_counts(loop.asm.build(parts))
    if not args.json:
        out.write(text + "\n")
    console.err(f"1 ラウンド目のプロンプト: {len(text):,} 文字（上限 {int(prof['limits']['max_input_chars']):,}）。送信していません")
    return {"dry_run": True, "prompt": text, "chars": len(text)}
