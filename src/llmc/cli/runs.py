"""`llmc runs prune`（spec-security 5.5）: 保存の期間を過ぎた run ディレクトリと会話の履歴を消す。

消す前に一覧を示して確かめる。run を消すときは、その run を指す書き込みのジャーナルを先に消す
（ジャーナルだけが残ると、`llmc undo` が消えたスナップショットを探して失敗するため）。
計画と削除は Windows の API を使わない（テストをどの OS でも動かすため）。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path

from .. import errors as E
from ..paths import RUN_KINDS, Paths

RUN_ID_RE = re.compile(r"^(\d{8})-(\d{6})-[A-Z0-9]+$")
DAY = 86400


@dataclass
class Target:
    kind: str            # loop / convert / ask / session / history
    name: str            # run ID か、履歴のファイル名
    path: Path
    age_days: float
    size: int
    journals: list[Path] = field(default_factory=list)

    def to_json(self) -> dict:
        return {"kind": self.kind, "name": self.name, "age_days": round(self.age_days, 1), "bytes": self.size,
                "journals": len(self.journals)}


@dataclass
class Plan:
    targets: list[Target]
    orphan_journals: list[Path]   # 指している run ディレクトリがもう無いジャーナル（書き込み中のものは除く）
    skipped: list[str]            # run ID の形でない名前など、触らなかったもの
    runs_days: int | None
    history_days: int | None


def run_started(run_id: str) -> float | None:
    """run ID（`YYYYMMDD-HHMMSS-<6 文字>`）の時刻。形が違えば None。"""
    m = RUN_ID_RE.match(run_id)
    if not m:
        return None
    try:
        return time.mktime(time.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S"))
    except ValueError:
        return None


def _size(p: Path) -> int:
    if p.is_file():
        return p.stat().st_size
    total = 0
    for root, _dirs, files in os.walk(p):
        for f in files:
            try:
                total += os.stat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def check_days(value, key: str) -> int | None:
    """設定の値（日数）を確かめる。None は「消さない」。"""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise E.UsageError(f"{key} は 1 以上の整数（日数）か null にしてください: {value!r}")
    return value


def _owning_run(paths: Paths, run_dir: str) -> tuple[str, str] | None:
    """ジャーナルの run_dir から、それを含む run（種類, run ID）を求める。llmc のデータの外なら None。"""
    try:
        rel = Path(run_dir).relative_to(paths.root / "runs")
    except ValueError:
        return None
    parts = rel.parts
    if len(parts) < 2 or parts[0] not in RUN_KINDS:
        return None
    return parts[0], parts[1]


def _journals(paths: Paths) -> list[tuple[Path, dict]]:
    out = []
    jd = paths.journal
    for p in sorted(jd.glob("*.json")) if jd.exists() else []:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(d, dict) and isinstance(d.get("run_dir"), str):
            out.append((p, d))
    return out


def plan_prune(paths: Paths, runs_days: int | None, history_days: int | None, now: float | None = None) -> Plan:
    now = time.time() if now is None else now
    journals = _journals(paths)
    by_run: dict[tuple[str, str], list[Path]] = {}
    writing: set[tuple[str, str]] = set()
    orphans: list[Path] = []
    for p, d in journals:
        owner = _owning_run(paths, d["run_dir"])
        if d.get("state") == "writing":
            if owner:
                writing.add(owner)   # 起動の時の戻し（recover）が要る。消さない
            continue
        if owner is None or not (paths.root / "runs" / owner[0] / owner[1]).exists():
            if owner is not None or not Path(d["run_dir"]).exists():
                orphans.append(p)
            continue
        by_run.setdefault(owner, []).append(p)

    targets: list[Target] = []
    skipped: list[str] = []
    if runs_days is not None:
        cutoff = now - runs_days * DAY
        for kind in RUN_KINDS:
            kd = paths.root / "runs" / kind
            for d in sorted(kd.iterdir()) if kd.exists() else []:
                if not d.is_dir():
                    continue
                started = run_started(d.name)
                if started is None:
                    skipped.append(f"runs/{kind}/{d.name}")
                    continue
                if started >= cutoff or (kind, d.name) in writing:
                    continue
                targets.append(Target(kind, d.name, d, (now - started) / DAY, _size(d), by_run.get((kind, d.name), [])))
    if history_days is not None and paths.history.exists():
        cutoff = now - history_days * DAY
        for f in sorted(paths.history.glob("*.json")):
            try:
                mtime = f.stat().st_mtime   # 最後のターンで書き直される。続けている会話は消さない
            except OSError:
                continue
            if mtime < cutoff:
                targets.append(Target("history", f.name, f, (now - mtime) / DAY, f.stat().st_size))
    return Plan(targets, orphans, skipped, runs_days, history_days)


def _on_rm_error(func, path, exc_info):
    """読み取り専用の属性で消せないとき、属性を外してもう一度だけ試す。"""
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        raise exc_info[1] from None


def execute(plan: Plan) -> dict:
    """ジャーナル → run ディレクトリの順に消す（途中で止まっても、ジャーナルだけが残る形にしない）。"""
    removed, failed, freed = [], [], 0
    for p in plan.orphan_journals:
        try:
            p.unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            failed.append({"name": p.name, "error": type(e).__name__})
    for t in plan.targets:
        try:
            for j in t.journals:
                try:
                    j.unlink()
                except FileNotFoundError:
                    pass
            if t.path.is_dir():
                shutil.rmtree(t.path, onerror=_on_rm_error)
            else:
                t.path.unlink()
            removed.append(t.to_json())
            freed += t.size
        except OSError as e:
            failed.append({"kind": t.kind, "name": t.name, "error": type(e).__name__})
    return {"removed": removed, "failed": failed, "freed_bytes": freed, "orphan_journals": len(plan.orphan_journals)}


def _fmt_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


def describe(plan: Plan) -> list[str]:
    lines = []
    for t in plan.targets:
        where = "history" if t.kind == "history" else f"runs\\{t.kind}"
        lines.append(f"  {where}\\{t.name}  {t.age_days:.0f} 日前  {_fmt_size(t.size)}"
                     + (f"  （書き込みの記録 {len(t.journals)} 件も消します。llmc undo で戻せなくなります）" if t.journals else ""))
    if plan.orphan_journals:
        lines.append(f"  run ディレクトリが無くなった書き込みの記録 {len(plan.orphan_journals)} 件")
    return lines


def run_prune(args, cfg, log) -> dict:
    from ..io import console
    from ..runtime.session import scope

    runs_days = check_days(cfg.get("retention.runs_days"), "retention.runs_days")
    history_days = check_days(cfg.get("retention.history_days"), "retention.history_days")
    if args.days is not None:
        runs_days = check_days(args.days, "--days")
    if args.history_days is not None:
        history_days = check_days(args.history_days, "--history-days")
    if runs_days is None and history_days is None:
        console.err("保存の期間が設定されていないので、何も消しません（config.yaml の retention）")
        return {"removed": [], "failed": [], "freed_bytes": 0, "runs_days": None, "history_days": None}

    with scope(cfg, "runs", log, args.wait_busy or 0, ctrl_c_as_key=False):
        from ..protocol import writer
        writer.recover(cfg.paths.journal, console.err)   # 書き込み中のものを先に戻す（spec-file-protocol 10.3）
        plan = plan_prune(cfg.paths, runs_days, history_days)
        head = {"runs_days": runs_days, "history_days": history_days,
                "candidates": [t.to_json() for t in plan.targets], "skipped": plan.skipped}
        for s in plan.skipped:
            console.err(f"run ID の形でないので触りません: {s}")
        if not plan.targets and not plan.orphan_journals:
            console.err("消すものはありません（run は " + (f"{runs_days} 日" if runs_days else "期限なし")
                        + "、会話の履歴は " + (f"{history_days} 日" if history_days else "期限なし") + "）")
            log("runs_prune", ok=True, kind="none")
            return {**head, "removed": [], "failed": [], "freed_bytes": 0}
        total = sum(t.size for t in plan.targets)
        console.err(f"消すもの（{len(plan.targets)} 件、{_fmt_size(total)}）:")
        for line in describe(plan):
            console.err(line)
        if args.dry_run:
            return {**head, "dry_run": True, "removed": [], "failed": [], "freed_bytes": 0}
        if console.interactive(args.non_interactive):
            console.err("消しますか？ [y/N] ")
            if input().strip().lower() not in ("y", "yes"):
                raise E.Cancelled("消しませんでした")
        elif not args.yes:
            raise E.NeedsApproval("非対話では --yes を付けてください（何を消すかは上に示しました）")
        res = execute(plan)
        for f in res["failed"]:
            console.err(f"消せませんでした: {f.get('kind', 'journal')} {f['name']}（{f['error']}）")
        console.err(f"消しました: {len(res['removed'])} 件、{_fmt_size(res['freed_bytes'])}")
        log("runs_prune", ok=not res["failed"], chars=len(res["removed"]))
        if res["failed"]:
            raise E.PruneFailed(f"{len(res['failed'])} 件を消せませんでした（ほかのプログラムが開いている可能性があります）",
                               detail={"partial": {**head, **res}})
        return {**head, **res}
