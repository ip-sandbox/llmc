"""クライアントの側（spec-runtime 12 章）: 常駐プロセスへの接続と、Driver と同じ形の RemoteDriver。

- `connect()` は常駐プロセスにつなぐ。動いていなければ起動し、つなげるまで待つ。llmc のコードが変わっていれば
  （`build_id` が違えば）、古い常駐プロセスを終わらせて起動し直す
- RemoteDriver の操作は、結果が届くまで待つ間に、Ctrl+C（`keys`）を見て取り消しを送り、途中経過を `on_progress` に渡す
- 送信の記録（`before_click`）は、送信を頼む前にクライアントが書く（spec-runtime 6 章の「押す前」を保つ）
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from .. import errors as E
from .ipc import PROTO, ChannelClosed, build_id, error_from_wire, recv_msg, send_msg

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
START_WAIT_S = 45          # 常駐プロセスの起動を待つ上限（Python と Playwright の読み込みを含む）
POLL_S = 0.05
PROGRESS_TICK_S = 0.25


class Conn:
    """常駐プロセスとの 1 つの接続。頼みは 1 つずつ（同時に 1 つの llmc がつなぐ）。"""

    def __init__(self, ch, info: dict | None = None):
        self.ch, self.info = ch, info or {}
        self._id = 0

    def request(self, op: str, args: dict | None = None, *, keys=None, on_progress=None, crash_ops=False):
        """頼みを送り、結果を返す。keys が Ctrl+C を返したら取り消しを送る（1 回だけ）。
        crash_ops: 途中で常駐プロセスがいなくなったら BrowserCrashed にする（送信と待ちの間。送ったかどうか分からない）。"""
        self._id += 1
        rid = self._id
        try:
            send_msg(self.ch, {"id": rid, "op": op, "args": args or {}})
        except (ChannelClosed, OSError):
            raise self._lost(crash_ops) from None
        cancel_sent = False
        text, t0, last_tick = "", time.time(), 0.0
        while True:
            try:
                if self.ch.available() > 0:
                    msg = recv_msg(self.ch)
                    if msg.get("id") != rid:
                        continue
                    if msg.get("event") == "progress":
                        text = msg.get("text") or ""
                        if on_progress is not None:
                            on_progress(text, float(msg.get("seconds") or 0))
                            last_tick = time.time()
                        continue
                    if msg.get("ok"):
                        return msg.get("result")
                    raise error_from_wire(msg.get("error") or {})
            except (ChannelClosed, OSError):
                raise self._lost(crash_ops) from None
            if keys is not None and not cancel_sent and keys.pressed():
                try:
                    send_msg(self.ch, {"op": "cancel"})
                except (ChannelClosed, OSError):
                    raise self._lost(crash_ops) from None
                cancel_sent = True
            now = time.time()
            if on_progress is not None and now - last_tick >= PROGRESS_TICK_S:
                on_progress(text, now - t0)      # 生成中の表示の秒数を進める
                last_tick = now
            time.sleep(POLL_S)

    @staticmethod
    def _lost(crash: bool) -> E.LlmcError:
        if crash:
            return E.BrowserCrashed("常駐プロセスとのつながりが切れました（送ったかどうか分かりません）", stage="daemon")
        return E.DaemonError("常駐プロセスとのつながりが切れました")

    def close(self) -> None:
        try:
            self.ch.close()
        except OSError:
            pass


class RemoteDriver:
    """browser.driver.Driver と同じ操作を、常駐プロセスに頼む。"""

    def __init__(self, conn: Conn):
        self.conn = conn
        self.keys = None       # Ctrl+C をキーとして読むもの（runtime.keys.CtrlCAsKey）
        self._closed = False

    def _call(self, method: str, args: dict | None = None, on_progress=None, crash=False):
        try:
            return self.conn.request("call", {"method": method, "args": args or {}}, keys=self.keys,
                                     on_progress=on_progress, crash_ops=crash)
        except E.BrowserCrashed:
            self._closed = True
            raise

    def open(self, resume: bool = True) -> dict:
        return self._call("open", {"resume": resume}) or {}

    def new_chat(self) -> None:
        self._call("new_chat")

    def open_conversation(self, url: str) -> None:
        self._call("open_conversation", {"url": url})

    def ready_to_send(self) -> None:
        self._call("ready_to_send")

    def put(self, text: str) -> str | None:
        return self._call("put", {"text": text})

    def send(self, tid: str, before_click=None) -> dict:
        if before_click:
            before_click()
        return self._call("send", {"tid": tid}, crash=True)

    def wait(self, tid: str, timeout: float | None = None, on_progress=None):
        from ..browser.driver import TurnResult
        d = self._call("wait", {"tid": tid, "timeout": timeout, "progress": on_progress is not None},
                       on_progress=on_progress, crash=True)
        return TurnResult(**d)

    def state(self) -> str:
        return self._call("state")

    def logged_in(self) -> bool:
        return bool(self._call("logged_in"))

    def notices(self) -> list[str]:
        return self._call("notices") or []

    def pause(self, ms: int) -> None:
        time.sleep(ms / 1000)


# ------------------------------------------------------------ 接続と起動（Windows）

def _name(paths) -> str:
    from ..security.acl import current_user_sid
    from .ipc import pipe_name
    return pipe_name(current_user_sid(), paths.root)


def _hello(ch) -> dict:
    c = Conn(ch)
    info = c.request("hello") or {}
    return info


def spawn(paths, log=lambda *a, **k: None) -> bool:
    """常駐プロセスを起動する。戻り値は、クライアントのジョブから切り離せたか（切り離せなければ、
    このコマンドが終わると常駐プロセスも終わる。タスクスケジューラの下など）。"""
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    if not pyw.exists():
        pyw = exe
    env = dict(os.environ)
    env["LLMC_HOME"] = str(paths.root)    # 同じデータの置き場所を使わせる
    base = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    kw = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
              cwd=str(paths.root), env=env)
    try:
        subprocess.Popen([str(pyw), "-m", "llmc.runtime.daemon"], creationflags=base | CREATE_BREAKAWAY_FROM_JOB, **kw)
        log("daemon_spawn", ok=True, kind="breakaway")
        return True
    except OSError:
        subprocess.Popen([str(pyw), "-m", "llmc.runtime.daemon"], creationflags=base, **kw)
        log("daemon_spawn", ok=True, kind="in_job")
        return False


def connect(paths, log=lambda *a, **k: None, *, start: bool = True, busy_wait_s: float = 10) -> Conn:
    """常駐プロセスにつなぐ。start=False なら起動しない（動いていなければ winpipe.NotRunning）。"""
    from . import winpipe
    name = _name(paths)
    want = build_id()
    restarted = spawned = False
    deadline = None
    while True:
        try:
            ch = winpipe.connect(name, busy_wait_s=busy_wait_s)
        except winpipe.NotRunning:
            if not start:
                raise
            if not spawned:
                spawn(paths, log)
                spawned = True
                deadline = time.time() + START_WAIT_S
            if time.time() > deadline:
                raise E.DaemonError("常駐プロセスを起動できませんでした（runtime.browser: process で、"
                                    "コマンドごとに Edge を開く形に戻せます）") from None
            time.sleep(0.3)
            continue
        except winpipe.Busy:
            raise E.Busy("常駐プロセスは、ほかの llmc が使っています") from None
        try:
            info = _hello(ch)
        except E.LlmcError:
            ch.close()
            raise
        if info.get("proto") == PROTO and info.get("build") == want:
            return Conn(ch, info)
        # llmc のコードが変わった。古い常駐プロセスを終わらせて起動し直す（1 回だけ）
        if restarted or not start:
            ch.close()
            raise E.DaemonError("常駐プロセスの版が llmc と合いません（llmc browser stop で止めてください）")
        log("daemon_restart", kind="build_changed")
        try:
            Conn(ch).request("shutdown")
        except E.LlmcError:
            pass
        ch.close()
        restarted = True
        spawned = False
        t_end = time.time() + 15
        while time.time() < t_end:   # 古い常駐プロセスがパイプを閉じるのを待つ
            try:
                winpipe.connect(name, busy_wait_s=0).close()
            except winpipe.NotRunning:
                break
            except winpipe.Busy:
                pass
            time.sleep(0.3)
