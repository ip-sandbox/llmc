"""標準入出力と文字コード（spec-shell-integration 2・3 章）。"""
from __future__ import annotations

import ctypes
import msvcrt
import sys
from ctypes import wintypes
from dataclasses import dataclass, field

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
_k32.GetConsoleOutputCP.restype = wintypes.UINT
_k32.GetConsoleCP.restype = wintypes.UINT
_k32.GetConsoleWindow.restype = wintypes.HWND


def is_console(stream) -> bool:
    """そのストリームがコンソールにつながっているか（GetConsoleMode が成功するか）。"""
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        return False
    try:
        h = msvcrt.get_osfhandle(fd)
    except OSError:
        return False
    mode = wintypes.DWORD()
    return bool(_k32.GetConsoleMode(wintypes.HANDLE(h), ctypes.byref(mode)))


def has_console() -> bool:
    return bool(_k32.GetConsoleWindow())


def interactive(non_interactive_flag: bool = False) -> bool:
    """対話かどうか（2 章）: stdin と stderr がどちらもコンソールで、--non-interactive が無い。"""
    return (not non_interactive_flag) and is_console(sys.stdin) and is_console(sys.stderr)


def output_encoding(override: str | None = None) -> str | None:
    """stdout に書く文字コード（3.1）。None はコンソールへ Unicode のまま書くことを表す。"""
    if override:
        return override
    if is_console(sys.stdout):
        return None
    if has_console():
        cp = _k32.GetConsoleOutputCP()
        return "utf-8" if cp == 65001 else f"cp{cp}"
    return "utf-8"


@dataclass
class Out:
    """stdout と stderr への書き出し。表せない文字があれば 1 回だけ警告する。"""
    encoding: str | None = None
    warnings: list = field(default_factory=list)
    _warned: bool = False

    def write(self, text: str) -> None:
        if self.encoding is None:
            sys.stdout.write(text)
            sys.stdout.flush()
            return
        b = text.encode(self.encoding, errors="replace")
        bad = _count_unencodable(text, self.encoding)
        sys.stdout.flush()
        sys.stdout.buffer.write(b)
        sys.stdout.buffer.flush()
        if bad and not self._warned:
            self._warned = True
            self.warnings.append({"code": "W_OUTPUT_UNENCODABLE", "message": f"{bad} 文字を表せませんでした"})
            err(f"{bad} 文字を {self.encoding} で表せず ? にしました。--output-encoding utf-8 か --json を使ってください")

    def write_json_bytes(self, b: bytes) -> None:
        sys.stdout.flush()
        sys.stdout.buffer.write(b)
        sys.stdout.buffer.flush()


def _count_unencodable(text: str, enc: str) -> int:
    n = 0
    for ch in text:
        try:
            ch.encode(enc)
        except UnicodeEncodeError:
            n += 1
    return n


def err(msg: str) -> None:
    """stderr へ 1 行（進捗・警告・確認）。"""
    try:
        sys.stderr.write(msg + "\n")
        sys.stderr.flush()
    except UnicodeEncodeError:
        sys.stderr.buffer.write((msg + "\n").encode(sys.stderr.encoding or "utf-8", errors="replace"))
        sys.stderr.flush()


# ---------------------------------------------------------------- 入力（3.2）

class UndecodableInput(ValueError):
    """文字コードを判定できない（バイナリか、未対応の文字コード）。"""


def decode_bytes(b: bytes, fallback_cp: int = 932, strict: bool = True) -> tuple[str, str]:
    """spec-file-protocol 9.1 の順番: BOM（UTF-8・UTF-16LE・UTF-16BE）→ NUL ならバイナリ → UTF-8 → cp932。
    strict なら、どれでも厳密に復号できないものは UndecodableInput（文字化けしたまま送らない）。"""
    if b.startswith(b"\xef\xbb\xbf"):
        return b[3:].decode("utf-8", errors="strict" if strict else "replace"), "utf-8-sig"
    if b.startswith(b"\xff\xfe"):
        return b[2:].decode("utf-16-le", errors="strict" if strict else "replace"), "utf-16-le"
    if b.startswith(b"\xfe\xff"):
        return b[2:].decode("utf-16-be", errors="strict" if strict else "replace"), "utf-16-be"
    if b"\x00" in b[:8192]:
        raise UndecodableInput("バイナリ")
    try:
        return b.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass
    enc = f"cp{fallback_cp or 932}"
    try:
        return b.decode(enc), enc
    except UnicodeDecodeError:
        if strict:
            raise UndecodableInput("未対応の文字コード") from None
        return b.decode(enc, errors="replace"), enc


def decode_input(b: bytes, override: str | None = None) -> tuple[str, str]:
    """stdin・コマンドの出力のバイト列を復号する。(文字列, 使った文字コード)。読めない文字は置き換える。"""
    if override:
        return b.decode(override, errors="replace"), override
    cp = _k32.GetConsoleCP() if has_console() else 932
    try:
        return decode_bytes(b, cp, strict=False)
    except UndecodableInput:
        return b.decode("utf-8", errors="replace"), "binary"


def looks_lossy(text: str) -> bool:
    """PowerShell 5.1 のパイプで日本語が ? になった疑い（W_STDIN_LOSSY）。"""
    if not text:
        return False
    if any(ord(c) > 127 for c in text):
        return False
    return text.count("?") / len(text) > 0.05


def read_stdin(override: str | None = None) -> tuple[str, str, bytes] | None:
    """stdin がコンソールでなければ最後まで読む。コンソールなら None。(文字列, 文字コード, 元のバイト列)"""
    if sys.stdin is None or is_console(sys.stdin):
        return None
    try:
        b = sys.stdin.buffer.read()
    except (OSError, ValueError):
        return None
    text, enc = decode_input(b, override)
    return text, enc, b
