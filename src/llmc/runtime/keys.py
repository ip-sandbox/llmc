"""待ちの間の Ctrl+C（spec-runtime 5 章）。

Ctrl+C はコンソールにつながるすべてのプロセスに届き、そのままでは Playwright のドライバ（node）が終わる。
待ちの間だけ CONIN$ の ENABLE_PROCESSED_INPUT を外し、Ctrl+C を OS のシグナルではなくキー（0x03）として読む。
PoC-8 の (c) で、待っている間と生成中のどちらでも、ドライバと Edge が残り、停止ボタンを押せた。
"""
from __future__ import annotations

import ctypes
import msvcrt
from ctypes import wintypes

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateFileW.restype = wintypes.HANDLE
ENABLE_PROCESSED_INPUT = 0x0001
GENERIC_RW = 0xC0000000
OPEN_EXISTING = 3
INVALID = wintypes.HANDLE(-1).value


class CtrlCAsKey:
    def __init__(self):
        self.h = None
        self.old = None
        self.active = False
        self.stop_chars = {"\x03"}   # 対話のセッションでは Esc も足す（spec-tui 3.3）

    def __enter__(self):
        h = _k32.CreateFileW("CONIN$", GENERIC_RW, 3, None, OPEN_EXISTING, 0, None)
        m = wintypes.DWORD()
        if h and h != INVALID and _k32.GetConsoleMode(wintypes.HANDLE(h), ctypes.byref(m)):
            self.h, self.old = h, m.value
            _k32.SetConsoleMode(wintypes.HANDLE(h), m.value & ~ENABLE_PROCESSED_INPUT)
            self.active = True
        elif h and h != INVALID:
            _k32.CloseHandle(wintypes.HANDLE(h))
        return self

    def __exit__(self, *exc):
        if self.h is not None:
            _k32.SetConsoleMode(wintypes.HANDLE(self.h), self.old)
            _k32.CloseHandle(wintypes.HANDLE(self.h))
            self.h = None
        return False

    def pressed(self) -> bool:
        """Ctrl+C が押されたか。ほかのキーは読み捨てる。コンソールが無ければ常に False（タイムアウトで終わる）。"""
        if not self.active:
            return False
        hit = False
        while msvcrt.kbhit():
            if msvcrt.getwch() in self.stop_chars:
                hit = True
        return hit
