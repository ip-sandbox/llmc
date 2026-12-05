"""クライアントの側（spec-runtime 12 章）: 常駐プロセスへの接続と、Driver と同じ形の RemoteDriver。

- `connect()` は常駐プロセスにつなぐ。動いていなければ起動し、つなげるまで待つ。llmc のコードが変わっていれば
  （`build` が違えば）、古い常駐プロセスを終わらせて起動し直す
- RemoteDriver の操作は、結果が届くまで待つ間に、Ctrl+C（`keys`）を見て取り消しを送り、途中経過を `on_progress` に渡す
- **取り消しの持ち越し**（12.4）: Ctrl+C はキーとして 1 回だけ読める。取り消しを見ない操作（貼り付けなど）の間に
  押された Ctrl+C は、常駐プロセスでは捨てられるので、クライアントが覚えておき、次の `open`・`send` は頼まずに
  `Cancelled` にし、次の `wait` は最初から取り消しを付けて頼む（process の形で、キーが入力に残って次の確かめで
  止まるのと同じ結果にする）
- 2 回目の Ctrl+C では、返事を待たずに接続を切る（常駐プロセスが固まったときの逃げ道）
- 送信の記録（`before_click`）は、送信を頼む前にクライアントが書く（spec-runtime 6 章・12.4）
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
START_WAIT_S = 45          # 常駐プロセスの起動を待つ上限（Python と Playwright の読み込みを含む）
POLL_S = 0.05
PROGRESS_TICK_S = 0.25


class Conn:
    """常駐プロセスとの 1 つの接続。頼みは 1 つずつ（同時に 1 つの llmc がつなぐ）。"""

    def __init__(self, ch, info: dict | None = None):
        self.ch, self.info = ch, info or {}
        self._id = 0
        self.lost = False             # つながりが切れた（Runtime がつなぎ直す）
        self.cancel_pending = False   # 押された Ctrl+C が、まだ効いていない（取り消しの持ち越し）
        self.cancel_sent = False      # 直前の頼みの間に取り消しを送った

    def request(self, op: str, args: dict | None = None, *, keys=None, on_progress=None, crash_ops=False,
                pre_cancel=False):
        """頼みを送り、結果を返す。keys が Ctrl+C を返したら取り消しを送る（1 回だけ）。2 回目で接続を切る。
        crash_ops: 途中で常駐プロセスがいなくなったら BrowserCrashed にする（送信と待ちの間。送ったかどうか分からない）。
        pre_cancel: 頼んですぐに取り消しも送る（持ち越した取り消し）。"""
        if self.lost:
            raise self._lost(crash_ops)
        self._id += 1
        rid = self._id
        self.cancel_sent = False
        try:
            send_msg(self.ch, {"id": rid, "op": op, "args": args or {}})
            if pre_cancel:
                send_msg(self.ch, {"op": "cancel"})
                self.cancel_sent = True
        except (ChannelClosed, OSError):
            raise self._lost(crash_ops) from None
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
            if keys is not None and keys.pressed():
                if self.cancel_sent:      # 2 回目: 返事を待たない
                    self.close()
                    self.lost = True
                    if crash_ops:
                        raise E.BrowserCrashed("返事を待たずにやめました（送ったかどうか分かりません）", stage="daemon")
                    raise E.Cancelled("返事を待たずにやめました")
                try:
                    send_msg(self.ch, {"op": "cancel"})
                except (ChannelClosed, OSError):
                    raise self._lost(crash_ops) from None
                self.cancel_sent = True
            now = time.time()
            if on_progress is not None and now - last_tick >= PROGRESS_TICK_S:
                on_progress(text, now - t0)      # 生成中の表示の秒数を進める
                last_tick = now
            time.sleep(POLL_S)

    def _lost(self, crash: bool) -> E.LlmcError:
        self.lost = True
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

    def _call(self, method: str, args: dict | None = None, on_progress=None, crash=False, consumes_cancel=False):
        """consumes_cancel: 取り消しを見る操作（open・send・wait）。それ以外の操作の間に押された Ctrl+C は持ち越す。"""
        c = self.conn
        pre = consumes_cancel and c.cancel_pending
        try:
            result = c.request("call", {"method": method, "args": args or {}}, keys=self.keys,
                               on_progress=on_progress, crash_ops=crash, pre_cancel=pre)
        except E.Cancelled:
            c.cancel_pending = False
            raise
        except E.BrowserCrashed:
            self._closed = True
            raise
        except E.DaemonError:
            if c.lost:
                self._closed = True
            raise
        if c.cancel_sent:
            honored = method == "wait" and isinstance(result, dict) and result.get("cancelled")
            c.cancel_pending = not honored
        elif pre:
            c.cancel_pending = False
        return result

    def _consume_pending(self) -> None:
        if self.conn.cancel_pending:
            self.conn.cancel_pending = False
            raise E.Cancelled("取り消しました（まだ送っていません）")

    def open(self, resume: bool = True) -> dict:
        self._consume_pending()
        return self._call("open", {"resume": resume}, consumes_cancel=True) or {}

    def new_chat(self) -> None:
        self._call("new_chat")

    def open_conversation(self, url: str) -> None:
        self._call("open_conversation", {"url": url})

    def ready_to_send(self) -> None:
        self._call("ready_to_send")

    def put(self, text: str) -> str | None:
        return self._call("put", {"text": text})

    def send(self, tid: str, before_click=None) -> dict:
        self._consume_pending()          # 押す前に、持ち越した取り消しを効かせる
        if before_click:
            before_click()
        return self._call("send", {"tid": tid}, crash=True, consumes_cancel=True)

    def wait(self, tid: str, timeout: float | None = None, on_progress=None):
        from ..browser.driver import TurnResult
        d = self._call("wait", {"tid": tid, "timeout": timeout, "progress": on_progress is not None},
                       on_progress=on_progress, crash=True, consumes_cancel=True)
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


def _open(name: str, busy_wait_s: float):
    """winpipe.connect の、安全に関わる失敗を llmc のエラーにする。"""
    from . import winpipe
    try:
        return winpipe.connect(name, busy_wait_s=busy_wait_s)
    except PermissionError:
        raise E.SafetyStop("常駐プロセスのパイプの持ち主が本人ではありません。ほかの利用者が同じ名前のパイプを作った"
                           "恐れがあります（PC を再起動するか、runtime.browser: process を使ってください）") from None
    except (winpipe.NotRunning, winpipe.Busy):
        raise
    except OSError as e:
        raise E.DaemonError(f"常駐プロセスにつなげません（{type(e).__name__} {getattr(e, 'winerror', '')}）") from None


def spawn(paths, log=lambda *a, **k: None) -> bool | None:
    """常駐プロセスを起動する。戻り値は、このコマンドのジョブの外に出せたか（None は確かめられなかった）。
    出せなければ、このコマンドが終わると常駐プロセスも終わる（タスクスケジューラの下など。PoC-4 の H-13）。"""
    from .process import spawn_outside_job
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    if not pyw.exists():
        pyw = exe
    env = dict(os.environ)
    env["LLMC_HOME"] = str(paths.root)    # 同じデータの置き場所を使わせる
    # -P: 作業フォルダ（データの置き場所）を sys.path に入れない（そこにある .py を読み込まないため）
    cmd = [str(pyw), "-P", "-m", "llmc.runtime.daemon"]

    def popen(extra: int):
        return subprocess.Popen(cmd, creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | extra,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                close_fds=True, cwd=str(paths.root), env=env)
    _p, outside = spawn_outside_job(popen)
    log("daemon_spawn", ok=outside is not False, kind={True: "outside_job", False: "in_job", None: "unknown"}[outside])
    return outside


def connect(paths, log=lambda *a, **k: None, *, start: bool = True, busy_wait_s: float = 10,
            check_build: bool = True, warn=None) -> Conn:
    """常駐プロセスにつなぐ。start=False なら起動しない（動いていなければ winpipe.NotRunning）。
    check_build=False なら版を比べない（llmc browser stop・status。古い常駐プロセスも止められるように）。
    warn: 利用者に知らせる関数（ジョブの外に出せなかったとき）。"""
    from . import winpipe
    name = _name(paths)
    want = build_id()
    restarted = spawned = False
    hello_retry = True
    deadline = 0.0
    while True:
        try:
            ch = _open(name, busy_wait_s)
        except winpipe.NotRunning:
            if not start:
                raise
            if not spawned:
                outside = spawn(paths, log)
                if outside is False and warn is not None:
                    warn("常駐プロセスをこのコマンドのジョブの外に出せませんでした。コマンドが終わると Edge も閉じます"
                         "（タスクスケジューラの下など）。毎回の起動を避けられないので、runtime.browser: process を勧めます")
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
            info = Conn(ch).request("hello") or {}
        except E.DaemonError:
            # 常駐プロセスがちょうど終わるところにつないだ（何もしない時間で終わる瞬間など）。1 回だけやり直す
            ch.close()
            if not hello_retry:
                raise
            hello_retry = False
            spawned = False
            time.sleep(0.5)
            continue
        if not check_build or (info.get("proto") == PROTO and info.get("build") == want):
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
                _open(name, 0).close()
            except winpipe.NotRunning:
                break
            except (winpipe.Busy, E.LlmcError):
                pass
            time.sleep(0.3)


def running(paths) -> bool:
    """常駐プロセスが動いているか（つないで hello を送るだけ。起動しない）。"""
    from . import winpipe
    try:
        conn = connect(paths, start=False, busy_wait_s=0, check_build=False)
    except winpipe.NotRunning:
        return False
    except E.Busy:
        return True
    conn.close()
    return True
