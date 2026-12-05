"""1 つだけ動かす仕組みと、Edge の後始末（spec-runtime 3 章）。PoC-8 の (c) で確かめた形。"""
from __future__ import annotations

import ctypes
import json
import msvcrt
import os
import time
from ctypes import wintypes
from pathlib import Path

from ..errors import Busy

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateJobObjectW.restype = wintypes.HANDLE
_k32.GetCurrentProcess.restype = wintypes.HANDLE
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x0800   # 常駐プロセスを、明示したときだけジョブの外で起動できるようにする（spec-runtime 12.2）
JobObjectExtendedLimitInformation = 9
LOCK_OFFSET = 1_000_000  # 中身（表示用の情報）を読めるよう、ロックはファイルの先から離れた 1 バイトにかける


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION), ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


_JOB = None  # 自分用のジョブのハンドル。プロセスが終わるまで閉じない（閉じると Edge が終わる）


def join_own_job() -> tuple[bool, str]:
    """自分用のジョブを作って自分を入れる（3.3）。その後に起動するドライバと Edge がこのジョブに入り、
    llmc が落ちるとジョブが閉じて Edge も終わる。"""
    global _JOB
    if _JOB is not None:
        return True, "ok"
    job = _k32.CreateJobObjectW(None, None)
    if not job:
        return False, f"CreateJobObject {ctypes.get_last_error()}"
    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    # ドライバと Edge は切り離しを頼まずに起動されるので、ジョブに入る（落ちれば一緒に終わる）
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK
    if not _k32.SetInformationJobObject(wintypes.HANDLE(job), JobObjectExtendedLimitInformation,
                                        ctypes.byref(info), ctypes.sizeof(info)):
        return False, f"SetInformationJobObject {ctypes.get_last_error()}"
    if not _k32.AssignProcessToJobObject(wintypes.HANDLE(job), wintypes.HANDLE(_k32.GetCurrentProcess())):
        return False, f"AssignProcessToJobObject {ctypes.get_last_error()}"
    _JOB = job
    return True, "ok"


class Lock:
    """`state\\llmc.lock` のファイルのロック（3.1）。ログオンのセッションによらず効く。"""

    def __init__(self, path: Path):
        self.path = path
        self.f = None

    def acquire(self, command: str, wait_s: float = 0) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.time() + wait_s
        while True:
            f = open(self.path, "a+b")
            f.seek(LOCK_OFFSET)
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                f.close()
                if time.time() >= deadline:
                    raise Busy(self._busy_message()) from None
                time.sleep(1)
        self.f = f
        f.seek(0)
        f.truncate()
        f.write(json.dumps({"pid": os.getpid(), "command": command, "since": time.strftime("%H:%M")}).encode())
        f.flush()

    def _busy_message(self) -> str:
        try:
            d = json.loads(self.path.read_bytes()[:400].decode("utf-8", "replace").split("\x00")[0] or "{}")
            return f"別の llmc が動いています（PID {d.get('pid')}、{d.get('command')}、{d.get('since')} から）"
        except (OSError, ValueError):
            return "別の llmc が動いています"

    def release(self) -> None:
        if self.f is not None:
            try:
                self.f.seek(LOCK_OFFSET)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            self.f.close()
            self.f = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()
        return False
