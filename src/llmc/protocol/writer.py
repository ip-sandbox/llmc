"""書き込みの手順（spec-file-protocol 10 章）: 全件書き込むか、まったく書かないか。ジャーナルとスナップショット。

ジャーナル: %LOCALAPPDATA%\\llmc\\journal\\<run ID>.json（起動のたびに確かめるため run の外に置く。spec-security 5.1）
スナップショット: run ディレクトリの snapshot\\<n>.bin（元のバイト列）と written\\<n>.bin（書いたバイト列）

戻す（巻き戻し・回復・undo）ときは、いまのディスクの中身を確かめる。llmc が書いた中身のままなら戻し、
元の中身のままなら何もしない。どちらでもない（その後に利用者や別のプログラムが変えた）ものは触らずに知らせる。
"""
from __future__ import annotations

import ctypes
import json
import os
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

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
    def __init__(self, message: str, conflicts: list | None = None):
        super().__init__(message)
        self.conflicts = conflicts or []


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


def _tmp_for(target: Path) -> Path:
    return target.with_name(f".{target.name}.llmc-{os.getpid()}.tmp")


def _write_tmp(target: Path, data: bytes) -> Path:
    tmp = _tmp_for(target)
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    return tmp


def _unlink_quiet(p: Path) -> None:
    try:
        p.unlink()
    except OSError:
        pass


def _replace_existing(target: Path, data: bytes) -> None:
    if os.stat(target).st_nlink > 1:  # ハードリンクを切らないよう、開いて上書きする（10.2）
        with open(target, "r+b") as f:
            f.write(data)
            f.truncate()
            f.flush()
            os.fsync(f.fileno())
        return
    tmp = _write_tmp(target, data)
    try:
        if not _k32.ReplaceFileW(str(target), str(tmp), None, REPLACEFILE_IGNORE_MERGE_ERRORS, None, None):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        _unlink_quiet(tmp)  # 成功していれば名前が変わって無い


def _create_new(target: Path, data: bytes) -> None:
    """新しいファイルを作る。名前の付け替えは os.rename（相手があれば FileExistsError。確かめと付け替えを一度に行う）。"""
    tmp = _write_tmp(target, data)
    try:
        os.rename(tmp, target)
    finally:
        _unlink_quiet(tmp)


def _missing_dirs(target: Path) -> list[Path]:
    missing = []
    d = target.parent
    while not d.exists():
        missing.append(d)
        d = d.parent
    return list(reversed(missing))


def _read_or_none(p: Path) -> bytes | None:
    try:
        return p.read_bytes()
    except FileNotFoundError:
        return None


class Journal:
    def __init__(self, journal_dir: Path, run_dir: Path, run_id: str, workspace: Path):
        self.path = journal_dir / f"{run_id}.json"
        self.run_dir, self.run_id, self.workspace = run_dir, run_id, workspace
        self.items: list[dict] = []
        self.state = "new"
        self.kind = "write"       # write / undo
        self.undoes: str | None = None

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        d = {"run_id": self.run_id, "state": self.state, "kind": self.kind, "undoes": self.undoes,
             "workspace": str(self.workspace), "run_dir": str(self.run_dir), "at": time.time(), "items": self.items}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    @classmethod
    def load(cls, p: Path) -> "Journal":
        d = json.loads(p.read_text(encoding="utf-8"))
        j = cls(p.parent, Path(d["run_dir"]), d["run_id"], Path(d["workspace"]))
        j.items, j.state = d["items"], d["state"]
        j.kind, j.undoes = d.get("kind", "write"), d.get("undoes")
        return j

    def snapshot(self, item: dict) -> bytes | None:
        return (self.run_dir / "snapshot" / item["snapshot"]).read_bytes() if item.get("snapshot") else None

    def written(self, item: dict) -> bytes | None:
        return (self.run_dir / "written" / item["written"]).read_bytes() if item.get("written") else None


def apply(changes: list[Change], *, journal_dir: Path, run_dir: Path, run_id: str, workspace: Path,
          kind: str = "write", undoes: str | None = None) -> Journal:
    """全件を書き込む。途中で失敗したら、それまでの分を元に戻して WriteFailed。"""
    snap = run_dir / "snapshot"
    written = run_dir / "written"
    snap.mkdir(parents=True, exist_ok=True)
    written.mkdir(parents=True, exist_ok=True)
    j = Journal(journal_dir, run_dir, run_id, workspace)
    j.kind, j.undoes = kind, undoes
    for i, c in enumerate(changes):
        item = {"n": i, "rel": c.rel, "target": str(c.target), "existed": c.existed,
                "op": "delete" if c.new is None else "write", "done": False,
                "made_dirs": [str(d) for d in _missing_dirs(c.target)]}  # 作るフォルダは、書く前に記録する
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
            for d in item["made_dirs"]:
                Path(d).mkdir(exist_ok=True)
            if c.new is None:
                _retry(os.remove, c.target)
            elif c.existed:
                _retry(_replace_existing, c.target, c.new)
            else:
                _retry(_create_new, c.target, c.new)
            item["done"] = True
            j.save()
    except BaseException as e:
        conflicts = rollback(j)
        name = getattr(e, "filename", None) or type(e).__name__
        if conflicts:
            raise WriteFailed(f"{name}: 書き込みに失敗しました。元に戻せなかったファイルがあります: "
                              + ", ".join(conflicts), conflicts) from e
        raise WriteFailed(f"{name}: 書き込みに失敗したので、すべて元に戻しました") from e
    j.state = "done"
    j.save()
    return j


def _restore_item(j: Journal, item: dict) -> str:
    """1 件を戻す。戻り値: restored / unchanged / conflict。"""
    target = Path(item["target"])
    cur = _read_or_none(target)
    snap = j.snapshot(item)
    wrote = j.written(item)
    if item["existed"]:
        if cur == snap:
            res = "unchanged"
        elif cur == wrote or (item["op"] == "delete" and cur is None):
            if cur is None:
                _retry(_create_new, target, snap)
            else:
                _retry(_replace_existing, target, snap)
            res = "restored"
        else:
            return "conflict"
    else:
        if cur is None:
            res = "unchanged"
        elif cur == wrote:
            _retry(os.remove, target)
            res = "restored"
        else:
            return "conflict"
    for d in reversed(item.get("made_dirs", [])):
        try:
            Path(d).rmdir()  # 空のときだけ消える
        except OSError:
            pass
    return res


def rollback(j: Journal) -> list[str]:
    """全件を戻す。戻せなかった（その後に変えられていた、読めなかった）ものの一覧を返す。"""
    conflicts = []
    for item in reversed(j.items):
        try:
            if _restore_item(j, item) == "conflict":
                conflicts.append(item["rel"])
        except OSError:
            conflicts.append(item["rel"])
    j.state = "rollback_failed" if conflicts else "rolled_back"
    j.save()
    return conflicts


def recover(journal_dir: Path, err=print) -> int:
    """起動の時に「書き込み中」のジャーナルを見つけたら、スナップショットから戻す（10.3）。"""
    n = 0
    for p in sorted(journal_dir.glob("*.json")) if journal_dir.exists() else []:
        try:
            j = Journal.load(p)
        except (OSError, ValueError, KeyError):
            continue
        if j.state == "writing":
            conflicts = rollback(j)
            if conflicts:
                err("前回の書き込みが途中で終わっていました。次のファイルはその後に変わっていたので、戻していません: "
                    + ", ".join(conflicts))
            else:
                err(f"前回の書き込みが途中で終わっていたので、元に戻しました（{len(j.items)} 件）")
            n += 1
    return n


def last_done(journal_dir: Path, workspace: Path | None = None) -> Journal | None:
    """いちばん新しい、まだ戻していない書き込み（workspace を渡せば、そのワークスペースのものだけ）。"""
    best = None
    for p in journal_dir.glob("*.json") if journal_dir.exists() else []:
        try:
            j = Journal.load(p)
        except (OSError, ValueError, KeyError):
            continue
        if j.kind != "write" or j.state != "done":
            continue
        if workspace is not None and Path(j.workspace).resolve() != workspace.resolve():
            continue
        if best is None or j.run_id > best.run_id:
            best = j
    return best


def plan_undo(j: Journal, force: bool = False) -> list[Change]:
    """undo の内容を Change の並びにする。スナップショットがすべて読めることと、書いた後に変わっていないことを先に確かめる。"""
    changes, changed = [], []
    for item in j.items:
        target = Path(item["target"])
        try:
            snap = j.snapshot(item)
            wrote = j.written(item)
        except OSError:
            raise WriteFailed(f"{item['rel']} の記録が読めないので、戻せません（run ディレクトリを消しましたか）") from None
        cur = _read_or_none(target)
        expected = wrote if item["op"] == "write" else None
        if cur != expected:
            changed.append(item["rel"])
        if item["existed"]:
            changes.append(Change(item["rel"], target, snap, orig=cur, existed=cur is not None))
        elif cur is not None:
            changes.append(Change(item["rel"], target, None, orig=cur, existed=True))
    if changed and not force:
        raise WriteFailed("書き込んだ後に変わったファイルがあります: " + ", ".join(changed) + "（--force で戻します）", changed)
    return changes


def undo(j: Journal, *, journal_dir: Path, force: bool = False) -> list[str]:
    """直前の書き込みを戻す。戻す操作そのものも、ジャーナルを付けて全件か無しかで行う。"""
    changes = plan_undo(j, force)
    apply(changes, journal_dir=journal_dir, run_dir=j.run_dir / "undo", run_id=j.run_id + "-undo",
          workspace=j.workspace, kind="undo", undoes=j.run_id)
    for item in reversed(j.items):  # 元の書き込みで作ったフォルダを、空のときだけ消す
        for d in reversed(item.get("made_dirs", [])):
            try:
                Path(d).rmdir()
            except OSError:
                pass
    j.state = "undone"
    j.save()
    return [i["rel"] for i in j.items]
