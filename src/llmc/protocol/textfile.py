"""文字コードと改行（spec-file-protocol 9 章）。すべてバイト列で扱う（テキストモードの書き込みは使わない）。"""
from __future__ import annotations

from dataclasses import dataclass

from .paths import matches

BINARY_EXT = {".exe", ".dll", ".pdb", ".zip", ".7z", ".gz", ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".pdf",
              ".xlsx", ".docx", ".pptx", ".xls", ".doc", ".ppt", ".mp3", ".mp4", ".wav", ".pyc", ".class", ".jar", ".so", ".bin"}
NEW_FILE_DEFAULTS = [  # 9.3
    (["**/*.ps1", "**/*.psm1", "**/*.psd1"], "utf-8-sig", "\r\n"),
    (["**/*.bat", "**/*.cmd"], "cp932", "\r\n"),
]


@dataclass
class TextInfo:
    kind: str              # text / binary / unsupported
    encoding: str | None   # utf-8 / utf-8-sig / cp932 / ascii / utf-16-le / utf-16-be
    newline: str | None    # \n / \r\n / None（改行が無い）
    final_newline: bool
    text: str | None       # LF にそろえた中身
    mixed_newline: bool = False


def detect(b: bytes, path: str = "") -> TextInfo:
    """既存のファイルの判定（9.1・9.2）。"""
    ext = ("." + path.rsplit(".", 1)[-1].lower()) if "." in path.rsplit("/", 1)[-1] else ""
    enc = None
    if b.startswith(b"\xef\xbb\xbf"):
        enc, body = "utf-8-sig", b[3:]
    elif b.startswith(b"\xff\xfe"):
        enc, body = "utf-16-le", b[2:]
    elif b.startswith(b"\xfe\xff"):
        enc, body = "utf-16-be", b[2:]
    else:
        body = b
    if enc is None and (b"\x00" in b or ext in BINARY_EXT):
        return TextInfo("binary", None, None, False, None)
    try:
        if enc:
            text = body.decode(enc.replace("-sig", ""))
        elif all(x < 0x80 for x in b):
            enc, text = "ascii", b.decode("ascii")
        else:
            try:
                enc, text = "utf-8", b.decode("utf-8")
            except UnicodeDecodeError:
                enc, text = "cp932", b.decode("cp932")
    except UnicodeDecodeError:
        return TextInfo("unsupported", None, None, False, None)
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    newline = None if crlf + lf == 0 else ("\r\n" if crlf >= lf else "\n")
    norm = text.replace("\r\n", "\n")
    return TextInfo("text", enc, newline, norm.endswith("\n"), norm, mixed_newline=bool(crlf and lf))


def new_file_format(path: str) -> tuple[str, str]:
    for pats, enc, nl in NEW_FILE_DEFAULTS:
        if matches(path, pats):
            return enc, nl
    return "utf-8", "\n"


class Utf16NotSupported(ValueError):
    """既存のファイルが UTF-16（v1 は書き込みに対応しない）。"""


class EncodeError(ValueError):
    def __init__(self, ch: str, line: int):
        super().__init__(f"{line} 行目の文字 {ch!r} を表せない")
        self.ch, self.line = ch, line


def render(lines: list[str], path: str, orig: TextInfo | None) -> bytes:
    """書き込むバイト列（9.4）。lines は LF でそろえ、戻しの済んだ行の並び（最終行の後の改行は含めない）。"""
    if orig is not None and orig.kind == "text":
        if orig.encoding in ("utf-16-le", "utf-16-be"):
            raise Utf16NotSupported()  # v1 は UTF-16 の書き込みに対応しない（9.1）
        newline = orig.newline or new_file_format(path)[1]
        final = orig.final_newline if orig.newline else True
        enc = orig.encoding
        if enc == "ascii":
            enc = "ascii" if all(ord(c) < 0x80 for line in lines for c in line) else new_file_format(path)[0]
    else:
        enc, newline = new_file_format(path)
        final = True
    if lines == [""]:  # 中身が 0 行なら空のファイル（4.4）
        return b"\xef\xbb\xbf" if enc == "utf-8-sig" else b""
    text = newline.join(lines) + (newline if final and lines else "")
    codec = "utf-8" if enc == "utf-8-sig" else enc
    try:
        b = text.encode(codec)
    except UnicodeEncodeError as e:
        line = text[: e.start].count(newline) + 1
        raise EncodeError(text[e.start], line) from None
    return (b"\xef\xbb\xbf" + b) if enc == "utf-8-sig" else b
