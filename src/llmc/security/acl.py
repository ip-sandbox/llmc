"""llmc のデータの権限（spec-security 5.4）: 本人と SYSTEM だけ、継承を切る。"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from pathlib import Path

_adv = ctypes.WinDLL("advapi32", use_last_error=True)
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)

TOKEN_QUERY = 0x0008
TokenUser = 1
SE_FILE_OBJECT = 1
DACL_SECURITY_INFORMATION = 0x00000004
PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
SDDL_REVISION_1 = 1

_k32.GetCurrentProcess.restype = wintypes.HANDLE
_k32.LocalFree.argtypes = [ctypes.c_void_p]
_adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
_adv.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
_adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
_adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
_adv.GetSecurityDescriptorDacl.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL)]
_adv.SetNamedSecurityInfoW.argtypes = [wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
_adv.SetNamedSecurityInfoW.restype = wintypes.DWORD
_adv.GetNamedSecurityInfoW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p,
                                       ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
_adv.GetNamedSecurityInfoW.restype = wintypes.DWORD
_adv.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                                                      ctypes.POINTER(wintypes.LPWSTR), ctypes.c_void_p]


def current_user_sid() -> str:
    tok = wintypes.HANDLE()
    if not _adv.OpenProcessToken(_k32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(tok)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        n = wintypes.DWORD()
        _adv.GetTokenInformation(tok, TokenUser, None, 0, ctypes.byref(n))
        buf = ctypes.create_string_buffer(n.value)
        if not _adv.GetTokenInformation(tok, TokenUser, buf, n, ctypes.byref(n)):
            raise ctypes.WinError(ctypes.get_last_error())
        psid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]  # TOKEN_USER.User.Sid
        s = wintypes.LPWSTR()
        if not _adv.ConvertSidToStringSidW(psid, ctypes.byref(s)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return s.value
        finally:
            _k32.LocalFree(s)
    finally:
        _k32.CloseHandle(tok)


def private_sddl(sid: str) -> str:
    # P: 保護（継承しない）、OICI: 中のファイルとフォルダに継承させる、FA: フル コントロール、SY: SYSTEM
    return f"D:P(A;OICI;FA;;;{sid})(A;OICI;FA;;;SY)"


def make_private(path: Path) -> None:
    """そのフォルダ（かファイル）を、本人と SYSTEM だけの権限にする。"""
    sd = ctypes.c_void_p()
    if not _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(private_sddl(current_user_sid()), SDDL_REVISION_1,
                                                                    ctypes.byref(sd), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        present, defaulted = wintypes.BOOL(), wintypes.BOOL()
        dacl = ctypes.c_void_p()
        if not _adv.GetSecurityDescriptorDacl(sd, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)):
            raise ctypes.WinError(ctypes.get_last_error())
        rc = _adv.SetNamedSecurityInfoW(str(path), SE_FILE_OBJECT,
                                        DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION,
                                        None, None, dacl, None)
        if rc != 0:
            raise ctypes.WinError(rc)
    finally:
        _k32.LocalFree(sd)


def dacl_sddl(path: Path) -> str:
    """いまの権限（llmc doctor の表示用）。"""
    sd = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    rc = _adv.GetNamedSecurityInfoW(str(path), SE_FILE_OBJECT, DACL_SECURITY_INFORMATION, None, None,
                                    ctypes.byref(dacl), None, ctypes.byref(sd))
    if rc != 0:
        raise ctypes.WinError(rc)
    try:
        s = wintypes.LPWSTR()
        if not _adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(sd, SDDL_REVISION_1, DACL_SECURITY_INFORMATION,
                                                                        ctypes.byref(s), None):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return s.value
        finally:
            _k32.LocalFree(s)
    finally:
        _k32.LocalFree(sd)


def is_private(path: Path, require_protected: bool = True) -> bool:
    """本人と SYSTEM 以外に許可が無いか。require_protected なら、継承を切ってあることも見る（llmc のデータの根のフォルダ）。"""
    s = dacl_sddl(path)
    if require_protected and not s.startswith("D:P"):
        return False
    sid = current_user_sid()
    aces = [a for a in s[s.index("("):].strip("()").split(")(") if a] if "(" in s else []
    for a in aces:
        parts = a.split(";")
        if parts[0] != "A":
            continue
        who = parts[-1]
        if who not in (sid, "SY"):
            return False
    return True


def ensure_private_dir(path: Path) -> None:
    """無ければ作り、本人と SYSTEM だけの権限にする。"""
    new = not path.exists()
    path.mkdir(parents=True, exist_ok=True)
    if new or not is_private(path):
        make_private(path)
