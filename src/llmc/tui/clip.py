"""クリップボードのテキストを読む（spec-tui 4 章の /paste）。"""
from __future__ import annotations

import ctypes
import time

CF_UNICODETEXT = 13


def read_text() -> str | None:
    """テキストが無ければ None。"""
    u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
    u32.GetClipboardData.restype = ctypes.c_void_p
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [ctypes.c_void_p]
    k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    for _ in range(20):
        if u32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        return None
    try:
        if not u32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return None
        h = u32.GetClipboardData(CF_UNICODETEXT)
        if not h:
            return None
        p = k32.GlobalLock(h)
        if not p:
            return None
        try:
            return ctypes.wstring_at(p).replace("\r\n", "\n")
        finally:
            k32.GlobalUnlock(h)
    finally:
        u32.CloseClipboard()
