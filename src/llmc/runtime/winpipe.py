"""常駐プロセスとの名前付きパイプ（spec-runtime 12.4、spec-security 6.1）。Windows だけ。

- パイプの権限は本人と SYSTEM だけ（`D:P(A;;GA;;;<本人>)(A;;GA;;;SY)`）。標準ライブラリのパイプは Everyone と
  匿名に読み取りを許すので使わない（PoC-4 の H-12）
- `FILE_FLAG_FIRST_PIPE_INSTANCE`: 同じ名前のパイプが既にあれば作れない（ほかの常駐プロセス、または乗っ取り）
- `PIPE_REJECT_REMOTE_CLIENTS`: ほかの PC からはつながせない
- つないだ相手の所有者を互いに確かめる（サーバは `GetNamedPipeClientProcessId`、クライアントは
  `GetNamedPipeServerProcessId` で相手のプロセスを開き、トークンの利用者の SID が本人か）
- インスタンスは 1 つ。サーバは接続が切れたら同じハンドルで次の接続を待つ（名前を手放さない）
- 同期のハンドル。読む前に `PeekNamedPipe` で届いた量を見る（読みと書きを別のスレッドから同時にしない）
"""
from __future__ import annotations

import ctypes
import time
from ctypes import wintypes

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_adv = ctypes.WinDLL("advapi32", use_last_error=True)

HANDLE = wintypes.HANDLE
INVALID = HANDLE(-1).value
PIPE_ACCESS_DUPLEX = 0x00000003
FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
PIPE_TYPE_BYTE = PIPE_READMODE_BYTE = PIPE_WAIT = 0
PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
GENERIC_READ, GENERIC_WRITE = 0x80000000, 0x40000000
OPEN_EXISTING = 3
# 相手（サーバ）にこちらの権限を使わせない（なりすましの段階を「識別」までにする）
SECURITY_SQOS_PRESENT = 0x00100000
SECURITY_IDENTIFICATION = 0x00010000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TokenUser = 1
SDDL_REVISION_1 = 1
ERROR_FILE_NOT_FOUND = 2
ERROR_ACCESS_DENIED = 5
ERROR_BROKEN_PIPE = 109
ERROR_PIPE_BUSY = 231
ERROR_NO_DATA = 232
ERROR_PIPE_NOT_CONNECTED = 233
ERROR_PIPE_CONNECTED = 535
BUF = 65536


class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", wintypes.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p), ("bInheritHandle", wintypes.BOOL)]


def _f(lib, name, res, *args):
    fn = getattr(lib, name)
    fn.restype, fn.argtypes = res, list(args)
    return fn


CreateNamedPipeW = _f(_k32, "CreateNamedPipeW", HANDLE, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                      wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(SECURITY_ATTRIBUTES))
ConnectNamedPipe = _f(_k32, "ConnectNamedPipe", wintypes.BOOL, HANDLE, ctypes.c_void_p)
DisconnectNamedPipe = _f(_k32, "DisconnectNamedPipe", wintypes.BOOL, HANDLE)
FlushFileBuffers = _f(_k32, "FlushFileBuffers", wintypes.BOOL, HANDLE)
CreateFileW = _f(_k32, "CreateFileW", HANDLE, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                 wintypes.DWORD, wintypes.DWORD, HANDLE)
WaitNamedPipeW = _f(_k32, "WaitNamedPipeW", wintypes.BOOL, wintypes.LPCWSTR, wintypes.DWORD)
ReadFile = _f(_k32, "ReadFile", wintypes.BOOL, HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
              ctypes.c_void_p)
WriteFile = _f(_k32, "WriteFile", wintypes.BOOL, HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
               ctypes.c_void_p)
PeekNamedPipe = _f(_k32, "PeekNamedPipe", wintypes.BOOL, HANDLE, ctypes.c_void_p, wintypes.DWORD,
                   ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD))
CloseHandle = _f(_k32, "CloseHandle", wintypes.BOOL, HANDLE)
GetNamedPipeClientProcessId = _f(_k32, "GetNamedPipeClientProcessId", wintypes.BOOL, HANDLE, ctypes.POINTER(wintypes.ULONG))
GetNamedPipeServerProcessId = _f(_k32, "GetNamedPipeServerProcessId", wintypes.BOOL, HANDLE, ctypes.POINTER(wintypes.ULONG))
OpenProcess = _f(_k32, "OpenProcess", HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
LocalFree = _f(_k32, "LocalFree", ctypes.c_void_p, ctypes.c_void_p)
OpenProcessToken = _f(_adv, "OpenProcessToken", wintypes.BOOL, HANDLE, wintypes.DWORD, ctypes.POINTER(HANDLE))
GetTokenInformation = _f(_adv, "GetTokenInformation", wintypes.BOOL, HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                         ctypes.POINTER(wintypes.DWORD))
ConvertSidToStringSidW = _f(_adv, "ConvertSidToStringSidW", wintypes.BOOL, ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR))
ConvertStringSecurityDescriptorToSecurityDescriptorW = _f(
    _adv, "ConvertStringSecurityDescriptorToSecurityDescriptorW", wintypes.BOOL, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p)


class AlreadyRunning(Exception):
    """同じ名前のパイプが既にある（ほかの常駐プロセスが動いている）。"""


class NotRunning(Exception):
    """常駐プロセスが動いていない（パイプが無い）。"""


class Busy(Exception):
    """常駐プロセスは、ほかの llmc とつながっている。"""


def _err(code: int | None = None) -> OSError:
    return ctypes.WinError(code if code is not None else ctypes.get_last_error())


def process_user_sid(pid: int) -> str | None:
    """そのプロセスの利用者の SID。開けなければ None（本人のものではないとみなす）。"""
    hp = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not hp:
        return None
    try:
        tok = HANDLE()
        if not OpenProcessToken(hp, TOKEN_QUERY, ctypes.byref(tok)):
            return None
        try:
            n = wintypes.DWORD()
            GetTokenInformation(tok, TokenUser, None, 0, ctypes.byref(n))
            buf = ctypes.create_string_buffer(n.value)
            if not GetTokenInformation(tok, TokenUser, buf, n, ctypes.byref(n)):
                return None
            psid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]  # TOKEN_USER.User.Sid
            s = wintypes.LPWSTR()
            if not ConvertSidToStringSidW(psid, ctypes.byref(s)):
                return None
            try:
                return s.value
            finally:
                LocalFree(s)
        finally:
            CloseHandle(tok)
    finally:
        CloseHandle(hp)


def _my_sid() -> str:
    from ..security.acl import current_user_sid
    return current_user_sid()


class PipeChannel:
    """ipc.Channel の実装。"""

    def __init__(self, h, owns: bool):
        self.h, self.owns = h, owns

    def available(self) -> int:
        n = wintypes.DWORD()
        if not PeekNamedPipe(self.h, None, 0, None, ctypes.byref(n), None):
            raise _err()
        return n.value

    def read_exact(self, n: int) -> bytes:
        from .ipc import ChannelClosed
        out = bytearray()
        buf = ctypes.create_string_buffer(min(max(n, 1), BUF))
        while len(out) < n:
            got = wintypes.DWORD()
            want = min(n - len(out), BUF)
            if not ReadFile(self.h, buf, want, ctypes.byref(got), None):
                code = ctypes.get_last_error()
                if code in (ERROR_BROKEN_PIPE, ERROR_PIPE_NOT_CONNECTED, ERROR_NO_DATA):
                    raise ChannelClosed("パイプが切れました")
                raise _err(code)
            if got.value == 0:
                raise ChannelClosed("パイプが切れました")
            out += buf.raw[:got.value]
        return bytes(out)

    def write(self, data: bytes) -> None:
        from .ipc import ChannelClosed
        view = memoryview(data)
        while view:
            done = wintypes.DWORD()
            chunk = bytes(view[:BUF])
            if not WriteFile(self.h, chunk, len(chunk), ctypes.byref(done), None):
                code = ctypes.get_last_error()
                if code in (ERROR_BROKEN_PIPE, ERROR_PIPE_NOT_CONNECTED, ERROR_NO_DATA):
                    raise ChannelClosed("パイプが切れました")
                raise _err(code)
            view = view[done.value:]

    def close(self) -> None:
        if self.owns and self.h:
            CloseHandle(self.h)
        self.h = None


class Server:
    def __init__(self, name: str):
        sid = _my_sid()
        sd = ctypes.c_void_p()
        if not ConvertStringSecurityDescriptorToSecurityDescriptorW(f"D:P(A;;GA;;;{sid})(A;;GA;;;SY)", SDDL_REVISION_1,
                                                                    ctypes.byref(sd), None):
            raise _err()
        try:
            sa = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), sd, False)
            h = CreateNamedPipeW(name, PIPE_ACCESS_DUPLEX | FILE_FLAG_FIRST_PIPE_INSTANCE,
                                 PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
                                 1, BUF, BUF, 0, ctypes.byref(sa))
        finally:
            LocalFree(sd)
        if h == INVALID or not h:
            code = ctypes.get_last_error()
            if code in (ERROR_ACCESS_DENIED, ERROR_PIPE_BUSY):
                raise AlreadyRunning()
            raise _err(code)
        self.h, self.sid = h, sid

    def wait_client(self) -> None:
        """接続を待つ（止まる。別のスレッドから呼ぶ）。"""
        if not ConnectNamedPipe(self.h, None):
            code = ctypes.get_last_error()
            if code != ERROR_PIPE_CONNECTED:
                raise _err(code)

    def client_is_me(self) -> bool:
        pid = wintypes.ULONG()
        if not GetNamedPipeClientProcessId(self.h, ctypes.byref(pid)):
            return False
        return process_user_sid(pid.value) == self.sid

    def channel(self) -> PipeChannel:
        return PipeChannel(self.h, owns=False)

    def disconnect(self) -> None:
        FlushFileBuffers(self.h)
        DisconnectNamedPipe(self.h)

    def close(self) -> None:
        if self.h:
            CloseHandle(self.h)
            self.h = None


def connect(name: str, busy_wait_s: float = 0) -> PipeChannel:
    """常駐プロセスにつなぎ、相手が本人のプロセスであることを確かめる。"""
    deadline = time.time() + busy_wait_s
    while True:
        h = CreateFileW(name, GENERIC_READ | GENERIC_WRITE, 0, None, OPEN_EXISTING,
                        SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION, None)
        if h != INVALID and h:
            break
        code = ctypes.get_last_error()
        if code == ERROR_FILE_NOT_FOUND:
            raise NotRunning()
        if code == ERROR_PIPE_BUSY:
            left = deadline - time.time()
            if left <= 0:
                raise Busy()
            WaitNamedPipeW(name, int(min(left, 5) * 1000))
            continue
        raise _err(code)
    ch = PipeChannel(h, owns=True)
    pid = wintypes.ULONG()
    if not GetNamedPipeServerProcessId(h, ctypes.byref(pid)) or process_user_sid(pid.value) != _my_sid():
        ch.close()
        raise PermissionError("常駐プロセスのパイプの持ち主が本人ではありません（乗っ取りの恐れ）")
    return ch
