"""常駐プロセス（spec-runtime 12 章）。Edge を開いたまま持ち、llmc のコマンドからの頼みで画面を操作する。

起動: クライアント（remote.connect）が `pythonw.exe -m llmc.runtime.daemon` を、クライアントのジョブから切り離して起動する。
- 自分用のジョブ（KILL_ON_JOB_CLOSE）に入る。常駐プロセスが落ちれば、Edge とドライバも終わる
- 名前付きパイプ（本人と SYSTEM だけ）を 1 つだけ作る。同じ名前のパイプが既にあれば、ほかの常駐プロセスが動いているので終わる
- 相手にするクライアントは同時に 1 つ（クライアントは `state\\llmc.lock` を持ってからつなぐ）
- つながっていない時間が `runtime.daemon_idle_min`（既定 120 分）続いたら、Edge を閉じて終わる

ブラウザの操作は主のスレッドだけで行う（Playwright の同期 API）。パイプの接続を待つ間だけ、別のスレッドを使う。
`Host` と `serve` は Windows の API を使わない（テストでパイプの代わりのものを渡す）。
"""
from __future__ import annotations

import os
import time

from .. import errors as E
from .ipc import PROTO, ChannelClosed, build_id, error_to_wire, recv_msg, send_msg

# クライアントから呼べるドライバの操作（spec-browser-driver の Driver の公開の操作だけ）
CALLS = {"open", "new_chat", "open_conversation", "put", "send", "wait", "state", "logged_in", "notices", "ready_to_send"}
PROGRESS_EVERY_S = 1.0


class PipeKeys:
    """ドライバの `keys` の代わり。取り消し（`{"op": "cancel"}`）が届いていれば True。
    クライアントがいなくなった（パイプが切れた）ときも True にする（停止ボタンを押して終わらせる）。"""

    def __init__(self, ch):
        self.ch = ch
        self.hit = False
        self.gone = False

    def pressed(self) -> bool:
        if self.hit:
            return True
        try:
            while self.ch.available() >= 4:
                msg = recv_msg(self.ch)
                if msg.get("op") == "cancel":
                    self.hit = True
        except (ChannelClosed, OSError):
            self.hit = self.gone = True
        return self.hit


class Host:
    """ブラウザ（Playwright・Edge・Driver）を持つ。開くのは頼まれたとき。閉じられた・落ちたら、次の頼みで開き直す。"""

    def __init__(self, cfg, log, launcher=None, build: str | None = None):
        self.cfg, self.paths, self.log = cfg, cfg.paths, log
        self._launcher = launcher      # テスト用: (site, minimize) -> (driver, closer, window)
        # llmc のコードの版。起動の時に 1 回だけ計算して持つ（hello のたびに計算すると、ディスクの新しいコードの
        # 版を返してしまい、メモリの古いコードとの違いに気付けない。spec-runtime 12.3）
        self.build = build if build is not None else build_id()
        self._pw = self.ctx = None
        self.driver = None
        self.site: str | None = None
        self._window = None

    def alive(self) -> bool:
        return self.driver is not None and not getattr(self.driver, "_closed", False)

    def responsive(self) -> bool:
        """使い回す前に、ブラウザが生きているかを確かめる。同期 API は、頼まれていない間は閉じたことの
        イベントを処理しないので、`_closed` だけでは利用者が閉じたことに気付けない（spec-runtime 12.1）。"""
        if not self.alive():
            return False
        check = getattr(self.driver, "responsive", None)
        return True if check is None else bool(check())

    def ensure(self, site: str, minimize: bool = True) -> dict:
        self.cfg.check_site_allowed(site)   # クライアントでも確かめているが、常駐プロセスの側でも断る
        if self.site == site and self.responsive():
            return {"opened": False}
        self.close_browser()
        if self._launcher is not None:
            self.driver, self._closer, self._window = self._launcher(site, minimize)
            self.site = site
            return {"opened": True}
        from ..browser.driver import Driver
        from ..browser.edge import launch, set_window
        from ..config import load_profile
        prof = load_profile(site, self.paths)
        if prof.get("automation") != "auto":
            raise E.UsageError(f"サイト {site} は人が送信する方式です（M6 で作ります）")
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        try:
            self.ctx, page = launch(self._pw, self.paths.profile(site), minimize=minimize)
        except Exception:
            self._stop_pw()
            raise
        self.driver = Driver(self.ctx, page, prof, log=self.log)
        self.site = site
        self._window = lambda state: set_window(self.ctx, self.driver.page, state)
        self.log("browser_open", site=site)
        return {"opened": True}

    def window(self, state: str) -> None:
        if not self.alive() or self._window is None:
            return
        self._window(state)
        if state == "normal" and self._launcher is None:
            try:
                self.driver.page.bring_to_front()
            except Exception:  # noqa: BLE001
                pass

    def close_browser(self) -> None:
        if self._launcher is not None:
            if self.driver is not None and getattr(self, "_closer", None):
                self._closer()
        else:
            try:
                if self.ctx is not None:
                    self.ctx.close()
            except Exception:  # noqa: BLE001  ブラウザが先に閉じられた
                pass
            self._stop_pw()
        self.ctx = self.driver = self._window = None
        self.site = None

    def _stop_pw(self) -> None:
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:  # noqa: BLE001
                pass
            self._pw = None


def _call(host: Host, ch, rid, method: str, args: dict):
    if method not in CALLS:
        raise E.UsageError(f"呼べない操作です: {method}")
    if not host.alive():
        raise E.BrowserCrashed("ブラウザが開いていないか、閉じられました", stage=method)
    drv = host.driver
    keys = PipeKeys(ch)
    drv.keys = keys
    try:
        if method == "send":
            return drv.send(args["tid"])   # 送信の記録はクライアントが頼む前に書く（spec-runtime 12.4）
        if method == "wait":
            last = {"text": None, "at": 0.0}

            def progress(text, seconds):
                now = time.time()
                if text != last["text"] or now - last["at"] >= PROGRESS_EVERY_S:
                    last["text"], last["at"] = text, now
                    send_msg(ch, {"id": rid, "event": "progress", "text": text, "seconds": round(seconds, 1)})
            res = drv.wait(args["tid"], timeout=args.get("timeout"), on_progress=progress if args.get("progress") else None)
            from dataclasses import asdict
            return asdict(res)
        if method == "open":
            return drv.open(resume=bool(args.get("resume", True)))
        if method == "open_conversation":
            return drv.open_conversation(args["url"])
        if method == "put":
            return drv.put(args["text"])
        return getattr(drv, method)()
    finally:
        drv.keys = None
        if keys.gone:
            raise ChannelClosed("クライアントがいなくなりました")


def handle(host: Host, ch, msg: dict) -> tuple[dict | None, bool]:
    """1 つの頼みを処理する。戻り値は (返事, 終わるか)。返事が None なら返さない（取り消しの遅れて届いたもの）。"""
    op, rid, args = msg.get("op"), msg.get("id"), msg.get("args") or {}
    if op == "cancel":
        return None, False          # 結果を返した後に届いた取り消し。何もしない
    try:
        if op == "hello":
            result = {"proto": PROTO, "build": host.build, "pid": os.getpid(), "site": host.site if host.alive() else None}
        elif op == "browser":
            result = host.ensure(str(args["site"]), minimize=bool(args.get("minimize", True)))
        elif op == "window":
            host.window("normal" if args.get("state") == "normal" else "minimized")
            result = None
        elif op == "close_browser":
            host.close_browser()
            result = None
        elif op == "shutdown":
            return {"id": rid, "ok": True, "result": None}, True
        elif op == "call":
            result = _call(host, ch, rid, str(args.get("method")), args.get("args") or {})
        else:
            raise E.UsageError(f"知らない頼みです: {op}")
        return {"id": rid, "ok": True, "result": result}, False
    except E.LlmcError as e:
        if isinstance(e, E.BrowserCrashed):
            host.close_browser()    # 次の頼みで開き直す
        return {"id": rid, "ok": False, "error": error_to_wire(e)}, False


def serve(host: Host, ch, log) -> bool:
    """1 つの接続を、切れるまで処理する。戻り値は「常駐プロセスを終えるか」。"""
    while True:
        try:
            msg = recv_msg(ch)
        except (ChannelClosed, OSError):
            return False
        try:
            reply, stop = handle(host, ch, msg)
        except ChannelClosed:
            return False
        except Exception as e:  # noqa: BLE001  想定していないエラー。種類だけを返し、記録する（本文は書かない）
            log("daemon_error", code=type(e).__name__)
            reply, stop = {"id": msg.get("id"), "ok": False,
                           "error": {"code": "DaemonError", "message": f"常駐プロセスで想定していないエラー（{type(e).__name__}）"}}, False
        if reply is not None:
            try:
                send_msg(ch, reply)
            except (ChannelClosed, OSError):
                return stop
            except Exception as e:  # noqa: BLE001  返事を送れない（大きすぎる、JSON にできない）。常駐プロセスは落とさない
                log("daemon_error", code=type(e).__name__, stage="reply")
                try:
                    send_msg(ch, {"id": msg.get("id"), "ok": False, "error": {
                        "code": "DaemonError", "message": f"常駐プロセスが返事を送れませんでした（{type(e).__name__}）"}})
                except (ChannelClosed, OSError):
                    return stop
        if stop:
            return True


def main() -> int:
    """`pythonw.exe -m llmc.runtime.daemon`。"""
    import threading

    from ..config import Config
    from ..paths import new_run_id
    from ..security.acl import current_user_sid, ensure_private_dir
    from . import winpipe
    from .ipc import pipe_name
    from .process import join_own_job
    from .record import Log

    cfg = Config.load()
    ensure_private_dir(cfg.paths.root)
    os.chdir(cfg.paths.root)            # 利用者の作業フォルダを掴んだままにしない
    log = Log(cfg.paths, "daemon-" + new_run_id())
    ok, why = join_own_job()
    log("daemon_start", ok=ok, detail=why)
    try:
        server = winpipe.Server(pipe_name(current_user_sid(), cfg.paths.root))
    except winpipe.AlreadyRunning:
        log("daemon_exit", kind="already_running")
        return 0
    idle_s = max(1, int(cfg.get("runtime.daemon_idle_min") or 120)) * 60
    host = Host(cfg, log)
    waiting = False      # 待ちのスレッドが ConnectNamedPipe で止まっている間は、ハンドルを閉じない
    try:
        while True:
            connected = threading.Event()
            result: dict = {}

            def wait_client():
                try:
                    server.wait_client()
                    result["ok"] = True
                except OSError as e:
                    result["error"] = e
                connected.set()

            threading.Thread(target=wait_client, daemon=True).start()
            waiting = True
            if not connected.wait(idle_s):
                log("daemon_exit", kind="idle")
                return 0       # ハンドルは閉じずに、プロセスの終わり（os._exit）で OS に片付けさせる
            waiting = False
            if "error" in result:
                log("daemon_error", code=type(result["error"]).__name__)
                server.disconnect()
                continue
            if not server.client_is_me():
                log("daemon_reject", kind="other_user")
                server.disconnect()
                continue
            stop = serve(host, server.channel(), log)
            server.disconnect()
            if stop:
                log("daemon_exit", kind="shutdown")
                return 0
    finally:
        host.close_browser()
        if not waiting:
            server.close()


if __name__ == "__main__":
    _code = 1
    try:
        _code = main()
    finally:
        os._exit(_code)   # 待ちのスレッド（ConnectNamedPipe）が残っていても終わる
