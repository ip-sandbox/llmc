"""常駐プロセスとのやり取り（spec-runtime 12 章）。パイプの代わりにソケットの組を使う（どの OS でも動く）。"""
import socket
import threading
import time

import pytest

from llmc import errors as E
from llmc.browser.driver import TurnResult
from llmc.runtime import daemon as D
from llmc.runtime import ipc
from llmc.runtime.remote import Conn, RemoteDriver


class SockChannel:
    def __init__(self, s):
        self.s = s

    def read_exact(self, n):
        out = b""
        while len(out) < n:
            b = self.s.recv(n - len(out))
            if not b:
                raise ipc.ChannelClosed("closed")
            out += b
        return out

    def write(self, data):
        try:
            self.s.sendall(data)
        except OSError:
            raise ipc.ChannelClosed("closed") from None

    def available(self):
        self.s.setblocking(False)
        try:
            b = self.s.recv(65536, socket.MSG_PEEK)
            if b == b"":
                raise ipc.ChannelClosed("closed")
            return len(b)
        except BlockingIOError:
            return 0
        finally:
            self.s.setblocking(True)

    def close(self):
        self.s.close()


class FakeDriver:
    def __init__(self):
        self.keys = None
        self._closed = False
        self.calls = []

    def open(self, resume=True):
        self.calls.append(("open", resume))
        return {"relogin": False}

    def new_chat(self):
        self.calls.append(("new_chat",))

    def put(self, text):
        self.calls.append(("put", text))
        return " "

    def send(self, tid, before_click=None):
        self.calls.append(("send", tid))
        return {"by_id": True}

    def wait(self, tid, timeout=None, on_progress=None):
        for i in range(30):          # 3 秒まで。取り消しを見る
            if on_progress:
                on_progress(f"途中{i // 10}", i / 10)
            if self.keys is not None and self.keys.pressed():
                return TurnResult(text="途中まで", html=None, extract_method="dom", seconds=0.1,
                                  conversation_url=None, complete=False, cancelled=True)
            if tid == "QUICK":
                break
            time.sleep(0.1)
        return TurnResult(text="答え", html="<p>答え</p>", extract_method="copy_html", seconds=0.5,
                          conversation_url="https://x/chat/1")

    def state(self):
        if self.keys is not None and self.keys.pressed():
            raise E.Cancelled("取り消しました")
        return "logged_in"

    def logged_in(self):
        raise E.LoginRequired("ログインが要ります", stage="open")


class _Cfg:
    paths = None

    def get(self, k, d=None):
        return d


@pytest.fixture
def pair():
    a, b = socket.socketpair()
    drv = FakeDriver()
    closed = []
    host = D.Host(_Cfg(), lambda *x, **k: None,
                  launcher=lambda site, minimize: (drv, lambda: closed.append(site), lambda st: closed.append(st)))
    stop = {}

    def run():
        stop["v"] = D.serve(host, SockChannel(b), lambda *x, **k: None)
    t = threading.Thread(target=run, daemon=True)
    t.start()
    conn = Conn(SockChannel(a))
    yield conn, drv, host, closed, t, stop
    conn.close()
    t.join(5)


def test_hello_and_round_trip(pair):
    conn, drv, host, closed, t, stop = pair
    info = conn.request("hello")
    assert info["proto"] == ipc.PROTO and info["build"] == ipc.build_id() and info["site"] is None
    assert conn.request("browser", {"site": "copilot-m365"}) == {"opened": True}
    assert conn.request("browser", {"site": "copilot-m365"}) == {"opened": False}   # 使い回す
    rd = RemoteDriver(conn)
    assert rd.open() == {"relogin": False}
    assert rd.put("こんにちは\n\n世界") == " "
    rec = []
    assert rd.send("K3P9QZ", before_click=lambda: rec.append("recorded")) == {"by_id": True}
    assert rec == ["recorded"]
    res = rd.wait("QUICK")
    assert isinstance(res, TurnResult) and res.text == "答え" and res.conversation_url == "https://x/chat/1"
    assert ("put", "こんにちは\n\n世界") in drv.calls and drv.keys is None


def test_progress_events(pair):
    conn, drv, *_ = pair
    conn.request("browser", {"site": "s"})
    seen = []
    res = RemoteDriver(conn).wait("SLOWER", on_progress=lambda text, s: seen.append(text))
    assert res.text == "答え"
    assert "途中0" in seen and "途中2" in seen


def test_cancel_is_forwarded(pair):
    conn, drv, *_ = pair
    conn.request("browser", {"site": "s"})

    class Keys:
        n = 0

        def pressed(self):
            self.n += 1
            return self.n > 5   # 少し待ってから Ctrl+C
    rd = RemoteDriver(conn)
    rd.keys = Keys()
    t0 = time.time()
    res = rd.wait("SLOW")
    assert res.cancelled and res.text == "途中まで" and time.time() - t0 < 2.5
    # 取り消しが遅れて届いても、次の頼みは普通に通る
    assert conn.request("hello")["proto"] == ipc.PROTO


def test_errors_keep_their_class(pair):
    conn, drv, *_ = pair
    conn.request("browser", {"site": "s"})
    with pytest.raises(E.LoginRequired) as ei:
        RemoteDriver(conn).logged_in()
    assert ei.value.stage == "open"
    with pytest.raises(E.UsageError):
        conn.request("call", {"method": "__init__"})   # 公開の操作だけ
    with pytest.raises(E.UsageError):
        conn.request("nope")


def test_call_without_browser_is_crash(pair):
    conn, *_ = pair
    with pytest.raises(E.BrowserCrashed):
        RemoteDriver(conn).state()


def test_closed_browser_is_reopened(pair):
    conn, drv, host, closed, *_ = pair
    conn.request("browser", {"site": "s"})
    drv._closed = True                          # 利用者が Edge を閉じた
    with pytest.raises(E.BrowserCrashed):
        RemoteDriver(conn).state()
    assert closed == ["s"]                      # 閉じた扱いにした
    drv._closed = False
    assert conn.request("browser", {"site": "s"}) == {"opened": True}


def test_window_and_close_browser(pair):
    conn, drv, host, closed, *_ = pair
    conn.request("browser", {"site": "s"})
    conn.request("window", {"state": "normal"})
    conn.request("close_browser")
    assert closed == ["normal", "s"] and conn.request("hello")["site"] is None


def test_shutdown_ends_serve(pair):
    conn, drv, host, closed, t, stop = pair
    conn.request("shutdown")
    t.join(5)
    assert stop["v"] is True


def test_client_gone_mid_wait_cancels(pair):
    conn, drv, host, closed, t, stop = pair
    conn.request("browser", {"site": "s"})
    from llmc.runtime.ipc import send_msg
    send_msg(conn.ch, {"id": 99, "op": "call", "args": {"method": "wait", "args": {"tid": "SLOW"}}})
    time.sleep(0.3)
    conn.close()                                # クライアントが落ちた
    t.join(5)
    assert not t.is_alive() and stop["v"] is False   # 接続の処理を終え、次の接続を待てる


def test_lost_daemon_during_wait_is_browser_crashed():
    a, b = socket.socketpair()
    conn = Conn(SockChannel(a))
    b.close()
    with pytest.raises(E.BrowserCrashed):
        RemoteDriver(conn).wait("X")
    a2, b2 = socket.socketpair()
    b2.close()
    with pytest.raises(E.DaemonError):
        RemoteDriver(Conn(SockChannel(a2))).state()


def test_frame_limits_and_errors():
    a, b = socket.socketpair()
    ca, cb = SockChannel(a), SockChannel(b)
    a.sendall((ipc.MAX_FRAME + 1).to_bytes(4, "little"))
    with pytest.raises(ipc.ChannelClosed):
        ipc.recv_msg(cb)
    e = ipc.error_from_wire({"code": "Timeout", "message": "m", "stage": "total"})
    assert isinstance(e, E.TimeoutError_) and e.stage == "total"
    assert isinstance(ipc.error_from_wire({"code": "Unknown"}), E.DaemonError)
    w = ipc.error_to_wire(E.SiteError("x", detail={"bad": object()}))
    assert w["detail"] == {} and w["code"] == "SiteError"
    ca.close()
    cb.close()


def test_pipe_name_depends_on_root(tmp_path):
    n1 = ipc.pipe_name("S-1-5-21-1", tmp_path / "a")
    n2 = ipc.pipe_name("S-1-5-21-1", tmp_path / "b")
    assert n1.startswith(r"\\.\pipe\llmc-S-1-5-21-1-") and n1 != n2
    assert ipc.pipe_name("S-1-5-21-1", tmp_path / "A") == ipc.pipe_name("S-1-5-21-1", tmp_path / "a")
