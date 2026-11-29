"""利用者のコマンドを、専用のジョブの中で動かす（spec-loop 7 章の実行器の最小の形。M1 は ask --run で使う）。

時間切れと Ctrl+C のときは、ジョブごと（孫のプロセスまで）終わらせる。ジョブに BREAKAWAY_OK は付けない。
"""
from __future__ import annotations

import ctypes
import subprocess
import time
from ctypes import wintypes
from dataclasses import dataclass

from .process import JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, JOBOBJECT_EXTENDED_LIMIT_INFORMATION

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateJobObjectW.restype = wintypes.HANDLE
_k32.OpenProcess.restype = wintypes.HANDLE
PROCESS_ALL = 0x1F0FFF
CREATE_NO_WINDOW = 0x08000000


@dataclass
class ExecResult:
    returncode: int | None
    stdout: bytes
    stderr: bytes
    seconds: float
    timed_out: bool = False
    cancelled: bool = False
    truncated: bool = False


def run(cmd, *, shell: bool = False, timeout: float = 120, keys=None, max_bytes: int = 8 << 20,
        cwd=None, env: dict | None = None) -> ExecResult:
    job = _k32.CreateJobObjectW(None, None)
    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    _k32.SetInformationJobObject(wintypes.HANDLE(job), 9, ctypes.byref(info), ctypes.sizeof(info))
    t0 = time.time()
    p = subprocess.Popen(cmd, shell=shell, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         creationflags=CREATE_NO_WINDOW, cwd=cwd, env=env)
    h = _k32.OpenProcess(PROCESS_ALL, False, p.pid)
    if h:
        _k32.AssignProcessToJobObject(wintypes.HANDLE(job), wintypes.HANDLE(h))
        _k32.CloseHandle(wintypes.HANDLE(h))
    out = err = b""
    timed_out = cancelled = False
    try:
        while True:
            try:
                o, e = p.communicate(timeout=0.3)
                out, err = o or b"", e or b""
                break
            except subprocess.TimeoutExpired:
                if keys is not None and keys.pressed():
                    cancelled = True
                elif time.time() - t0 > timeout:
                    timed_out = True
                else:
                    continue
                _k32.TerminateJobObject(wintypes.HANDLE(job), 1)
                o, e = p.communicate()
                out, err = o or b"", e or b""
                break
    finally:
        _k32.CloseHandle(wintypes.HANDLE(job))
    return ExecResult(None if (timed_out or cancelled) else p.returncode, out[:max_bytes], err[:max_bytes],
                      round(time.time() - t0, 3), timed_out, cancelled, len(out) > max_bytes or len(err) > max_bytes)
