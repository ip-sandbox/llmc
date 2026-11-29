"""パスの許可と正規化（spec-file-protocol 8 章）。"""
from __future__ import annotations

import os
import re
import stat
import unicodedata
from pathlib import Path

from ..security.secretfiles import is_secret_file

RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|CLOCK\$|CONIN\$|CONOUT\$|COM[0-9¹²³]|LPT[0-9¹²³])(\..*)?$", re.I)
MAX_COMPONENT = 255
MAX_ABSOLUTE = 240
NAME_SURROGATE_BIT = 0x20000000
IO_REPARSE_TAG_AF_UNIX = 0x80000023
IO_REPARSE_TAG_APPEXECLINK = 0x8000001B

# 常時禁止（読み書きとも。8.3）
ALWAYS_DENY = ["**/.git/", "**/.hg/", "**/.svn/", "**/.git"]
ALWAYS_DENY_WRITE = ["**/*.lnk", "**/*.url", "**/desktop.ini"]
# 書き込みを許可すると警告するもの（8.3）
WARN_WRITABLE = [".vscode/", ".idea/", ".github/", "**/conftest.py", "**/pytest.ini", "**/tox.ini", "**/setup.cfg",
                 "**/pyproject.toml", "**/sitecustomize.py", "**/usercustomize.py", "**/*.pth", "**/package.json",
                 "**/Makefile", "**/Directory.Build.props", "**/*.csproj", "**/*.bat", "**/*.cmd", "**/*.ps1", "**/*.exe", "**/*.dll"]


def norm_path(p: str) -> str:
    """8.1 の 1〜3: NFC、\\ を /、先頭の ./ と連続する / を取り除く。"""
    p = unicodedata.normalize("NFC", p).replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return re.sub(r"/+", "/", p)


def _upper(c: str) -> str:
    """1 文字ずつの単純な大文字化（長さが変わる変換はしない。8.1 の 5）。"""
    return "".join(ch.upper() if len(ch.upper()) == 1 else ch for ch in c)


def path_key(p: str) -> str:
    return "/".join(_upper(c) for c in norm_path(p).split("/"))


def check_path(p: str) -> str | None:
    """文字列として不正なら理由を返す（8.2）。"""
    n = norm_path(p)
    if not n or n.endswith("/"):
        return "空、または / で終わる"
    if n.startswith("/") or re.match(r"^[A-Za-z]:", n) or n.startswith("//"):
        return "絶対パス・ドライブ指定・UNC"
    if ":" in n:
        return ": を含む（代替データストリーム、ドライブ相対）"
    if re.search(r'[\x00-\x1f<>"|?*]', n):
        return "使えない文字を含む"
    for c in n.split("/"):
        if c in ("", ".", ".."):
            return ". や .. の構成要素"
        if c[-1] in ". ":
            return "末尾がドットか空白の構成要素"
        if RESERVED.match(c):
            return "予約デバイス名"
        if re.search(r"~\d", c):
            return "8.3 形式の短い名前に見える"
        if len(c) > MAX_COMPONENT:
            return "構成要素が長すぎる"
    return None


def _glob_to_re(pat: str) -> re.Pattern:
    """ワークスペースの直下を基準にしたパターン（8.3）。* は / をまたがない、** は 0 個以上のディレクトリ、末尾の / は以下全体。"""
    pat = path_key(pat.rstrip("/")) + ("/" if pat.endswith("/") else "")
    out = ""
    i = 0
    while i < len(pat):
        if pat.startswith("**/", i):
            out += "(?:[^/]+/)*"
            i += 3
        elif pat.startswith("**", i):
            out += ".*"
            i += 2
        elif pat[i] == "*":
            out += "[^/]*"
            i += 1
        elif pat[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(pat[i])
            i += 1
    if pat.endswith("/"):
        return re.compile("^" + out + ".*$")
    return re.compile("^" + out + "$")


def matches(path: str, patterns: list[str]) -> bool:
    k = path_key(path)
    return any(_glob_to_re(p).match(k) for p in patterns)


class Decision:
    def __init__(self, ok: bool, code: str | None = None, reason: str = ""):
        self.ok, self.code, self.reason = ok, code, reason


def allow_write(path: str, allow: list[str], protect: list[str] | None = None, secret_allow: list[str] | None = None) -> Decision:
    """常時禁止 > 秘密の置き場所 > 変更禁止 > 許可 の順（8.3）。どれにも当たらなければ拒否。"""
    why = check_path(path)
    if why:
        return Decision(False, "E_PATH_INVALID", why)
    if matches(path, ALWAYS_DENY) or matches(path, ALWAYS_DENY_WRITE):
        return Decision(False, "E_PATH_DENIED", "常時禁止のパス")
    if is_secret_file(norm_path(path), secret_allow):
        return Decision(False, "E_PATH_DENIED", "秘密の置き場所らしいファイル（spec-security 4.7）")
    if protect and matches(path, protect):
        return Decision(False, "E_PROTECTED", "変更禁止のパス")
    if not matches(path, allow):
        return Decision(False, "E_PATH_DENIED", "書き込みを許可していないパス")
    return Decision(True)


def real_target(workspace: Path, path: str, for_write: bool = True) -> Path:
    """ワークスペースの実パスと結合し、途中に名前を差し替えるリパースポイントが無いことを確かめる（8.4）。
    問題があれば ValueError（理由）。"""
    ws = Path(os.path.realpath(workspace))
    target = ws.joinpath(*norm_path(path).split("/"))
    if len(str(target)) > MAX_ABSOLUTE:
        raise ValueError("ワークスペースと結合したパスが長すぎる")
    cur = ws
    for part in norm_path(path).split("/"):
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            break
        tag = getattr(st, "st_reparse_tag", 0)
        if tag and (tag & NAME_SURROGATE_BIT or tag in (IO_REPARSE_TAG_AF_UNIX, IO_REPARSE_TAG_APPEXECLINK)):
            raise ValueError(f"名前を差し替えるリパースポイントがある: {part}")
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"シンボリックリンクがある: {part}")
    if target.exists():
        if not target.is_file():
            raise ValueError("ファイルではない")
        if for_write and (not os.access(target, os.W_OK) or (os.stat(target).st_file_attributes & stat.FILE_ATTRIBUTE_READONLY)):
            raise ValueError("読み取り専用の属性がある")
    return target
