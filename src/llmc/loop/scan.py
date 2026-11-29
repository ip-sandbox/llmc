"""実行の前後の確かめ（spec-loop 8.6、spec-security 7.2・7.3）。

- ワークスペースの走査: 実行による変化の一覧（中身は送らない）
- 変更禁止のパス: 実行の前に写し、変わっていれば写しから戻す（1 ファイル 1 MB・合計 50 MB まで）
- llmc のデータと llmc 自身: 変わっていれば止める（E_LLMC_DATA_CHANGED）
"""
from __future__ import annotations

import hashlib
import os
import site
import stat
import sys
from pathlib import Path

from ..protocol.paths import matches

HASH_MAX = 1 << 20
COPY_MAX = 1 << 20
COPY_TOTAL = 50 << 20
SCAN_MAX_FILES = 20000


def _sha(p: Path) -> str | None:
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()
    except OSError:
        return None


def _is_reparse(p: str) -> bool:
    """ジャンクション・シンボリックリンクなど（Python 3.11 の os.walk はジャンクションをたどってしまう）。"""
    try:
        st = os.lstat(p)
    except OSError:
        return True
    return bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT) or stat.S_ISLNK(st.st_mode)


class Truncated(dict):
    """走査を件数の上限で打ち切った結果（truncated が True）。"""
    truncated = False


_hash_cache: dict = {}   # (絶対パス, 大きさ, 更新時刻) → ハッシュ。毎ラウンド 2 回の走査で、変わっていないファイルを読み直さない


def scan(ws: Path, exclude: list[str]) -> dict:
    """{相対パス: (大きさ, 更新時刻, ハッシュ（1 MB 以下だけ）)}。リパースポイントはたどらない。"""
    out = Truncated()
    for root, dirs, files in os.walk(ws):
        rel_root = os.path.relpath(root, ws).replace("\\", "/")
        rel_root = "" if rel_root == "." else rel_root + "/"
        dirs[:] = [d for d in dirs if not matches(rel_root + d + "/", exclude)
                   and not _is_reparse(os.path.join(root, d))]
        for f in files:
            rel = rel_root + f
            if matches(rel, exclude):
                continue
            p = Path(root) / f
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                continue
            h = None
            if st.st_size <= HASH_MAX:
                key = (str(p), st.st_size, st.st_mtime_ns)
                h = _hash_cache.get(key)
                if h is None:
                    h = _sha(p)
                    if len(_hash_cache) > 4 * SCAN_MAX_FILES:
                        _hash_cache.clear()
                    _hash_cache[key] = h
            out[rel] = (st.st_size, st.st_mtime_ns, h)
            if len(out) >= SCAN_MAX_FILES:
                out.truncated = True
                return out
    return out


def protected_files(ws: Path, patterns: list[str], exclude: list[str]) -> list[str]:
    """変更禁止のパスに当たるファイル（走査を打ち切ったときにも、これだけは必ず調べる）。"""
    if not patterns:
        return []
    out = []
    for root, dirs, files in os.walk(ws):
        rel_root = os.path.relpath(root, ws).replace("\\", "/")
        rel_root = "" if rel_root == "." else rel_root + "/"
        dirs[:] = [d for d in dirs if not matches(rel_root + d + "/", exclude) and not _is_reparse(os.path.join(root, d))]
        out += [rel_root + f for f in files if matches(rel_root + f, patterns)]
    return out


def diff(before: dict, after: dict, ignore: set | None = None) -> dict:
    ignore = ignore or set()
    added = sorted(k for k in after if k not in before and k not in ignore)
    removed = sorted(k for k in before if k not in after and k not in ignore)
    changed = sorted(k for k in after if k in before and after[k] != before[k] and k not in ignore)
    return {"added": added, "removed": removed, "changed": changed}


class ProtectGuard:
    """変更禁止のパスの写しを取り、実行の後に比べて戻す。"""

    def __init__(self, ws: Path, patterns: list[str], exclude: list[str]):
        self.ws, self.patterns, self.exclude = ws, patterns, exclude
        self.copies: dict = {}       # rel → bytes | None（None は大きすぎて写していない）
        self.hashes: dict = {}

    def before(self, files: dict) -> None:
        self.copies, self.hashes = {}, {}
        if not self.patterns:
            return
        total = 0
        for rel in files:
            if not matches(rel, self.patterns):
                continue
            p = self.ws / rel
            try:
                b = p.read_bytes() if p.stat().st_size <= COPY_MAX and total < COPY_TOTAL else None
            except OSError:
                continue
            if b is not None:
                total += len(b)
                self.hashes[rel] = hashlib.sha256(b).hexdigest()
            else:
                self.hashes[rel] = _sha(p)
            self.copies[rel] = b

    def after(self, files_after: dict) -> tuple[list, list]:
        """(戻したもの, 戻せなかったもの)。新しく作られた変更禁止のパスのファイルは消さずに知らせる。"""
        restored, failed = [], []
        if not self.patterns:
            return restored, failed
        for rel, h in self.hashes.items():
            p = self.ws / rel
            if _sha(p) == h:
                continue
            b = self.copies.get(rel)
            if b is None:
                failed.append(rel)
                continue
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                tmp = p.with_name(f".{p.name}.llmc-restore.tmp")
                tmp.write_bytes(b)
                os.replace(tmp, p)
                restored.append(rel)
            except OSError:
                failed.append(rel)
        for rel in files_after:
            if rel not in self.hashes and matches(rel, self.patterns):
                failed.append(rel)
        return restored, failed


def llmc_data_targets(paths) -> list[Path]:
    """spec-security 7.2 の対象: 設定・規則・承認・レシピ・サイト別プロファイル、llmc 自身と site-packages の起動時に読むもの。"""
    out = [paths.config]
    for d in (paths.masking, paths.approvals, paths.recipes, paths.sites):
        if d.is_dir():
            out += [p for p in d.rglob("*") if p.is_file()]
    pkg = Path(__file__).resolve().parents[1]
    out += [p for p in pkg.rglob("*") if p.is_file() and p.suffix in (".py", ".yaml") and "__pycache__" not in p.parts]
    sp = set()
    try:
        sp.update(site.getsitepackages())
    except AttributeError:
        pass
    sp.add(str(Path(sys.prefix) / "Lib" / "site-packages"))
    for d in sp:
        dp = Path(d)
        if dp.is_dir():
            out += list(dp.glob("*.pth")) + [dp / "sitecustomize.py", dp / "usercustomize.py"]
    return out


def fingerprint(targets: list[Path]) -> dict:
    fp = {}
    for p in targets:
        try:
            st = p.stat()
        except OSError:
            fp[str(p)] = None
            continue
        # 更新時刻は戻せるので、中身のハッシュも比べる（spec-security 7.2）
        fp[str(p)] = (st.st_size, st.st_mtime_ns, _sha(p) if st.st_size <= HASH_MAX else None)
    return fp


def changed_targets(a: dict, b: dict) -> list[str]:
    keys = set(a) | set(b)
    return sorted(Path(k).name for k in keys if a.get(k) != b.get(k))
