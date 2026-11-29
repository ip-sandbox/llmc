"""書き込みの手順（spec-file-protocol 10 章）: 全件書き込むか、まったく書かないか。ジャーナルとスナップショット。

ジャーナル: %LOCALAPPDATA%\\llmc\\journal\\<run ID>.json（起動のたびに確かめるため run の外に置く。spec-security 5.1）
スナップショット: run ディレクトリの snapshot\\<n>.bin（元のバイト列）と written\\<n>.bin（書いたバイト列）
"""
from __future__ import annotations

import ctypes
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from ctypes import wintypes

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.ReplaceFileW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p]
REPLACEFILE_IGNORE_MERGE_ERRORS = 0x2


@dataclass
class Change:
    rel: str                 # ワークスペースからの相対パス（表示用）
    target: Path             # 実パス
    new: bytes | None        # None は削除
    orig: bytes | None = None
    existed: bool = False


class WriteFailed(Exception):
    pass


def _retry(fn, *a):
    delay = 0.1
    for i in range(5):  # エディタやウイルス対策ソフトが開いている場合（10.2）
        try:
            return fn(*a)
        except PermissionError:
            if i == 4:
                raise
            time.sleep(delay)
            delay *= 2


def _write_tmp(target: Path, data: bytes) -> Path:
    tmp = target.with_name(f".{target.name}.llmc-{os.getpid()}.tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    return tmp


def _replace_existing(target: Path, data: bytes) -> None:
    if os.stat(target).st_nlink > 1:  # ハードリンクを切らないよう、開いて上書きする（10.2）
        with open(target, "r+b") as f:
            f.write(data)
            f.truncate()
        return
    tmp = _write_tmp(target, data)
    try:
        if not _k32.ReplaceFileW(str(target), str(tmp), None, REPLACEFILE_IGNORE_MERGE_ERRORS, None, None):
            raise ctypes.WinError(ctypes.get_last_error())
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _create_new(target: Path, data: bytes) -> list[Path]:
    made = []
    d = target.parent
    missing = []
    while not d.exists():
        missing.append(d)
        d = d.parent
    for m in reversed(missing):
        m.mkdir()
        made.append(m)
    tmp = _write_tmp(target, data)
    if target.exists():  # 確かめた後にできていた
        tmp.unlink()
        raise FileExistsError(str(target))
    os.replace(tmp, target)
    return made


class Journal:
    def __init__(self, journal_dir: Path, run_dir: Path, run_id: str, workspace: Path):
        self.path = journal_dir / f"{run_id}.json"
        self.run_dir, self.run_id, self.workspace = run_dir, run_id, workspace
        self.items: list[dict] = []
        self.state = "new"

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        d = {"run_id": self.run_id, "state": self.state, "workspace": str(self.workspace), "run_dir": str(self.run_dir),
             "at": time.time(), "items": self.items}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    @classmethod
    def load(cls, p: Path) -> "Journal":
        d = json.loads(p.read_text(encoding="utf-8"))
        j = cls(p.parent, Path(d["run_dir"]), d["run_id"], Path(d["workspace"]))
        j.items, j.state = d["items"], d["state"]
        return j


def apply(changes: list[Change], *, journal_dir: Path, run_dir: Path, run_id: str, workspace: Path) -> Journal:
    """全件を書き込む。途中で失敗したら、それまでの分を元に戻して WriteFailed。"""
    snap = run_dir / "snapshot"
    written = run_dir / "written"
    snap.mkdir(parents=True, exist_ok=True)
    written.mkdir(parents=True, exist_ok=True)
    j = Journal(journal_dir, run_dir, run_id, workspace)
    for i, c in enumerate(changes):
        item = {"n": i, "rel": c.rel, "target": str(c.target), "existed": c.existed, "op": "delete" if c.new is None else "write",
                "done": False, "made_dirs": []}
        if c.existed:
            (snap / f"{i}.bin").write_bytes(c.orig if c.orig is not None else c.target.read_bytes())
            item["snapshot"] = f"{i}.bin"
        if c.new is not None:
            (written / f"{i}.bin").write_bytes(c.new)
            item["written"] = f"{i}.bin"
        j.items.append(item)
    j.state = "writing"
    j.save()
    try:
        for c, item in zip(changes, j.items):
            if c.new is None:
                _retry(os.remove, c.target)
            elif c.existed:
                _retry(_replace_existing, c.target, c.new)
            else:
                item["made_dirs"] = [str(m) for m in _retry(_create_new, c.target, c.new)]
            item["done"] = True
            j.save()
    except BaseException as e:
        rollback(j)
        raise WriteFailed(f"{getattr(e, 'filename', '') or type(e).__name__}: 書き込みに失敗したので、すべて元に戻しました") from e
    j.state = "done"
    j.save()
    return j


def _restore_item(j: Journal, item: dict) -> None:
    target = Path(item["target"])
    if item["existed"]:
        data = (j.run_dir / "snapshot" / item["snapshot"]).read_bytes()
        if target.exists():
            _retry(_replace_existing, target, data)
        else:
            _retry(_create_new, target, data)
    elif target.exists():
        _retry(os.remove, target)
    for d in reversed(item.get("made_dirs", [])):
        try:
            Path(d).rmdir()  # 空のときだけ消える
        except OSError:
            pass


def rollback(j: Journal) -> None:
    for item in reversed(j.items):  # 途中のものも含めて全件を戻す（まだ書いていないものは、元と同じ中身に戻すだけ）
        try:
            _restore_item(j, item)
        except OSError:
            pass
    j.state = "rolled_back"
    j.save()


def recover(journal_dir: Path, err=print) -> int:
    """起動の時に「書き込み中」のジャーナルを見つけたら、スナップショットから戻す（10.3）。"""
    n = 0
    for p in sorted(journal_dir.glob("*.json")) if journal_dir.exists() else []:
        try:
            j = Journal.load(p)
        except (OSError, ValueError, KeyError):
            continue
        if j.state == "writing":
            rollback(j)
            err(f"前回の書き込みが途中で終わっていたので、元に戻しました（{len(j.items)} 件、run {j.run_id}）")
            n += 1
    return n


def last_done(journal_dir: Path) -> Journal | None:
    best = None
    for p in journal_dir.glob("*.json") if journal_dir.exists() else []:
        try:
            j = Journal.load(p)
        except (OSError, ValueError, KeyError):
            continue
        if j.state == "done" and (best is None or j.run_id > best.run_id):
            best = j
    return best


def undo(j: Journal, force: bool = False) -> list[str]:
    """直前の書き込みを戻す。書いた後に利用者が変えたファイルは、force が無ければ戻さない（上書きして失わないため）。"""
    changed = []
    for item in j.items:
        target = Path(item["target"])
        if item["op"] == "write":
            now = target.read_bytes() if target.exists() else None
            if now != (j.run_dir / "written" / item["written"]).read_bytes():
                changed.append(item["rel"])
        elif target.exists():
            changed.append(item["rel"])
    if changed and not force:
        raise WriteFailed("書き込んだ後に変わったファイルがあります: " + ", ".join(changed) + "（--force で戻します）")
    for item in reversed(j.items):
        _restore_item(j, item)
    j.state = "undone"
    j.save()
    return [i["rel"] for i in j.items]
