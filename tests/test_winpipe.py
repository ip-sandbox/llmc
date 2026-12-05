"""常駐プロセスの名前付きパイプとジョブ（spec-runtime 12 章）。Windows でだけ動く（実際のパイプとジョブを使う）。

Edge と Playwright は使わない（常駐プロセスの代わりに、テストの中でパイプのサーバを動かす）。
"""
import secrets
import subprocess
import sys
import threading
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows の名前付きパイプとジョブ")


@pytest.fixture
def name():
    return rf"\\.\pipe\llmc-test-{secrets.token_hex(6)}"


def _serve_once(server, results):
    from llmc.runtime import ipc
    server.wait_client()
    results["client_is_me"] = server.client_is_me()
    ch = server.channel()
    msg = ipc.recv_msg(ch)
    ipc.send_msg(ch, {"id": msg["id"], "ok": True, "result": {"echo": msg["args"]}})
    results["done"] = True


def test_round_trip_and_owner_checks(name):
    from llmc.runtime import ipc, winpipe
    from llmc.runtime.remote import Conn
    server = winpipe.Server(name)
    results = {}
    t = threading.Thread(target=_serve_once, args=(server, results), daemon=True)
    t.start()
    try:
        ch = winpipe.connect(name, busy_wait_s=5)        # 相手（サーバ）の利用者が本人であることを確かめる
        try:
            r = Conn(ch).request("echo", {"text": "日本語\u2028と\ud800"})
            assert r == {"echo": {"text": "日本語\u2028と\ud800"}}
        finally:
            ch.close()
        t.join(5)
        assert results == {"client_is_me": True, "done": True}
    finally:
        server.disconnect()
        server.close()
    assert ipc.PROTO == 1


def test_first_instance_refuses_second_server(name):
    from llmc.runtime import winpipe
    server = winpipe.Server(name)
    try:
        with pytest.raises(winpipe.AlreadyRunning):      # 乗っ取り・二重起動を断る
            winpipe.Server(name)
    finally:
        server.close()


def test_not_running_and_busy(name):
    from llmc.runtime import winpipe
    with pytest.raises(winpipe.NotRunning):
        winpipe.connect(name)
    server = winpipe.Server(name)
    t = threading.Thread(target=server.wait_client, daemon=True)
    t.start()
    first = winpipe.connect(name, busy_wait_s=5)
    try:
        with pytest.raises(winpipe.Busy):                 # インスタンスは 1 つ。2 つ目はつながらない
            winpipe.connect(name, busy_wait_s=0.5)
    finally:
        first.close()
        server.disconnect()
        server.close()


def test_peek_and_closed_pipe(name):
    from llmc.runtime import ipc, winpipe
    server = winpipe.Server(name)
    t = threading.Thread(target=server.wait_client, daemon=True)
    t.start()
    cli = winpipe.connect(name, busy_wait_s=5)
    t.join(5)
    srv = server.channel()
    assert srv.available() == 0
    ipc.send_msg(cli, {"op": "cancel"})
    time.sleep(0.2)
    assert srv.available() > 0 and ipc.recv_msg(srv) == {"op": "cancel"}
    cli.close()
    with pytest.raises((ipc.ChannelClosed, OSError)):
        srv.read_exact(4)
    server.disconnect()
    server.close()


def test_pipe_dacl_is_private(name):
    """パイプの権限が本人と SYSTEM だけであること（Everyone・匿名が入っていない）。"""
    import ctypes
    from ctypes import wintypes

    from llmc.runtime import winpipe
    from llmc.security.acl import current_user_sid
    server = winpipe.Server(name)
    try:
        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        adv.GetSecurityInfo.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p,
                                        ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        adv.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
            ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(wintypes.LPWSTR), ctypes.c_void_p]
        k32.LocalFree.argtypes = [ctypes.c_void_p]
        sd = ctypes.c_void_p()
        assert adv.GetSecurityInfo(server.h, 6, 4, None, None, None, None, ctypes.byref(sd)) == 0   # SE_KERNEL_OBJECT, DACL
        s = wintypes.LPWSTR()
        assert adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(sd, 1, 4, ctypes.byref(s), None)
        sddl = s.value
        k32.LocalFree(s)
        k32.LocalFree(sd)
        assert current_user_sid() in sddl and ";;;SY)" in sddl
        assert ";;;WD)" not in sddl and ";;;AN)" not in sddl and ";;;BU)" not in sddl
    finally:
        server.close()


def test_spawn_outside_own_job():
    """自分用のジョブから、常駐プロセスの起動のときだけ外に出せること（PoC-4 の H-13 の形）。"""
    from llmc.runtime import process
    ok, why = process.join_own_job()
    assert ok, why
    cmd = [sys.executable, "-c", "import time; time.sleep(5)"]

    def popen(extra):
        return subprocess.Popen(cmd, creationflags=0x00000008 | extra)   # DETACHED_PROCESS
    p, outside = process.spawn_outside_job(popen)
    try:
        # ふだんの起動（切り離しを頼まない）は自分用のジョブに入る
        q = subprocess.Popen(cmd)
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
        inside = wintypes.BOOL()
        assert k32.IsProcessInJob(wintypes.HANDLE(int(q._handle)), wintypes.HANDLE(process._JOB), ctypes.byref(inside))
        assert inside.value, "切り離しを頼まない子は、自分用のジョブに入っていること（BREAKAWAY_OK を元に戻したか）"
        q.kill()
        # pytest をジョブから切り離せない環境（CI のジョブの中など）では False になりうる。その場合は理由を示して飛ばす
        if outside is False:
            pytest.skip("親のジョブが切り離しを許していない（タスクスケジューラの下などと同じ）")
        assert outside is True
    finally:
        p.kill()
