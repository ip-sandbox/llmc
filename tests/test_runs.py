"""`llmc runs prune` の計画と削除（spec-security 5.5）。Windows の API を使わないので、どの OS でも動く。"""
import json
import os
import time

import pytest

from llmc.cli import runs as R
from llmc.errors import UsageError
from llmc.paths import Paths

NOW = time.mktime(time.strptime("20261204-120000", "%Y%m%d-%H%M%S"))
DAY = 86400


def rid(days_ago: float, tail: str = "K3P9QZ") -> str:
    return time.strftime("%Y%m%d-%H%M%S", time.localtime(NOW - days_ago * DAY)) + "-" + tail


def make_run(paths: Paths, kind: str, run_id: str, size: int = 10):
    d = paths.run_dir(kind, run_id)
    (d / "snapshot").mkdir(parents=True)
    (d / "snapshot" / "0.bin").write_bytes(b"x" * size)
    return d


def make_journal(paths: Paths, name: str, run_dir, state: str = "done", kind: str = "write"):
    paths.journal.mkdir(parents=True, exist_ok=True)
    p = paths.journal / f"{name}.json"
    p.write_text(json.dumps({"run_id": name, "state": state, "kind": kind, "run_dir": str(run_dir),
                             "workspace": "/w", "items": []}), encoding="utf-8")
    return p


def test_old_runs_are_targets_new_are_kept(tmp_path):
    p = Paths(tmp_path)
    old = make_run(p, "loop", rid(40, "AAAAAA"))
    new = make_run(p, "ask", rid(5, "BBBBBB"))
    plan = R.plan_prune(p, 30, None, now=NOW)
    assert [t.path for t in plan.targets] == [old]
    assert plan.targets[0].kind == "loop" and plan.targets[0].size == 10
    res = R.execute(plan)
    assert not old.exists() and new.exists()
    assert res["freed_bytes"] == 10 and len(res["removed"]) == 1 and res["failed"] == []


def test_journals_of_pruned_run_are_removed_first(tmp_path):
    p = Paths(tmp_path)
    run = rid(40)
    d = make_run(p, "loop", run)
    j1 = make_journal(p, run + "-r001", d / "001")
    j2 = make_journal(p, run + "-r001-undo", d / "001" / "undo", kind="undo")
    keep_run = rid(1, "CCCCCC")
    kd = make_run(p, "convert", keep_run)
    j3 = make_journal(p, keep_run, kd)
    plan = R.plan_prune(p, 30, None, now=NOW)
    assert sorted(x.name for x in plan.targets[0].journals) == sorted([j1.name, j2.name])
    R.execute(plan)
    assert not j1.exists() and not j2.exists() and j3.exists() and kd.exists()


def test_run_with_writing_journal_is_not_pruned(tmp_path):
    p = Paths(tmp_path)
    run = rid(40)
    d = make_run(p, "convert", run)
    make_journal(p, run, d, state="writing")   # 起動の時の戻しが要る
    assert R.plan_prune(p, 30, None, now=NOW).targets == []


def test_orphan_journals(tmp_path):
    p = Paths(tmp_path)
    gone = p.run_dir("convert", rid(3))            # run ディレクトリが無い
    orphan = make_journal(p, "x", gone)
    writing = make_journal(p, "y", p.run_dir("convert", rid(3, "DDDDDD")), state="writing")
    plan = R.plan_prune(p, 30, None, now=NOW)
    assert plan.orphan_journals == [orphan]
    R.execute(plan)
    assert not orphan.exists() and writing.exists()


def test_unparsable_names_are_skipped(tmp_path):
    p = Paths(tmp_path)
    (p.root / "runs" / "loop" / "my-notes").mkdir(parents=True)
    plan = R.plan_prune(p, 1, None, now=NOW)
    assert plan.targets == [] and plan.skipped == ["runs/loop/my-notes"]


def test_history_only_when_days_set(tmp_path):
    p = Paths(tmp_path)
    p.history.mkdir(parents=True)
    old, recent = p.history / "20261001-100000-AAAA.json", p.history / "20261001-100000-BBBB.json"
    for f in (old, recent):
        f.write_text("{}", encoding="utf-8")
    os.utime(old, (NOW - 100 * DAY, NOW - 100 * DAY))
    os.utime(recent, (NOW - 2 * DAY, NOW - 2 * DAY))   # 古く始まっても、最近使った会話は消さない
    assert R.plan_prune(p, 30, None, now=NOW).targets == []
    plan = R.plan_prune(p, None, 90, now=NOW)
    assert [t.path for t in plan.targets] == [old] and plan.targets[0].kind == "history"
    R.execute(plan)
    assert not old.exists() and recent.exists()


def test_runs_days_none_keeps_runs(tmp_path):
    p = Paths(tmp_path)
    make_run(p, "loop", rid(400))
    assert R.plan_prune(p, None, None, now=NOW).targets == []


@pytest.mark.parametrize("v", [0, -1, "30", 1.5, True])
def test_check_days_rejects(v):
    with pytest.raises(UsageError):
        R.check_days(v, "retention.runs_days")


def test_check_days_accepts():
    assert R.check_days(None, "k") is None and R.check_days(7, "k") == 7


def test_run_started():
    assert R.run_started("20261129-101200-K3P9QZ") == time.mktime(time.strptime("20261129101200", "%Y%m%d%H%M%S"))
    assert R.run_started("20261329-101200-K3P9QZ") is None and R.run_started("abc") is None


def test_readonly_file_is_removed(tmp_path):
    p = Paths(tmp_path)
    d = make_run(p, "ask", rid(40))
    ro = d / "snapshot" / "0.bin"
    os.chmod(ro, 0o444)
    res = R.execute(R.plan_prune(p, 30, None, now=NOW))
    assert res["failed"] == [] and not d.exists()


def test_describe_mentions_undo(tmp_path):
    p = Paths(tmp_path)
    run = rid(40)
    d = make_run(p, "convert", run)
    make_journal(p, run, d)
    lines = R.describe(R.plan_prune(p, 30, None, now=NOW))
    assert any("llmc undo" in x for x in lines)


# ---- run_prune の流れ（ロック・コンソール・書き込みの戻しは差し替える）
class _Cfg:
    def __init__(self, paths, data):
        self.paths, self.data = paths, data

    def get(self, dotted, default=None):
        return self.data.get(dotted, default)


class _Args:
    def __init__(self, **kw):
        self.days = self.history_days = self.wait_busy = None
        self.dry_run = self.yes = False
        self.non_interactive = True
        self.__dict__.update(kw)


@pytest.fixture
def flow(monkeypatch, tmp_path):
    import contextlib
    import sys
    import types
    msgs = []
    console = types.SimpleNamespace(err=msgs.append, interactive=lambda flag=False: False)
    session = types.SimpleNamespace(scope=lambda *a, **k: contextlib.nullcontext((None, None)))
    writer = types.SimpleNamespace(recover=lambda *a, **k: 0)
    import llmc.io
    import llmc.protocol
    import llmc.runtime
    monkeypatch.setitem(sys.modules, "llmc.io.console", console)
    monkeypatch.setattr(llmc.io, "console", console, raising=False)
    monkeypatch.setitem(sys.modules, "llmc.runtime.session", session)
    monkeypatch.setitem(sys.modules, "llmc.protocol.writer", writer)
    monkeypatch.setattr(llmc.protocol, "writer", writer, raising=False)
    p = Paths(tmp_path)
    return p, msgs


def test_flow_dry_run_and_yes(flow):
    from llmc.errors import NeedsApproval
    p, msgs = flow
    d = make_run(p, "loop", rid(400))     # 本当の今から見て 30 日より前
    cfg = _Cfg(p, {"retention.runs_days": 30})
    res = R.run_prune(_Args(dry_run=True), cfg, lambda *a, **k: None)
    assert res["dry_run"] and d.exists() and len(res["candidates"]) == 1
    with pytest.raises(NeedsApproval):
        R.run_prune(_Args(), cfg, lambda *a, **k: None)
    assert d.exists()
    res = R.run_prune(_Args(yes=True), cfg, lambda *a, **k: None)
    assert not d.exists() and len(res["removed"]) == 1


def test_flow_nothing_configured(flow):
    p, msgs = flow
    d = make_run(p, "loop", rid(400))
    res = R.run_prune(_Args(yes=True), _Cfg(p, {"retention.runs_days": None}), lambda *a, **k: None)
    assert res["removed"] == [] and d.exists() and "何も消しません" in msgs[-1]


def test_flow_days_option_overrides_config(flow):
    p, _ = flow
    d = make_run(p, "convert", rid(400))
    res = R.run_prune(_Args(yes=True, days=10000), _Cfg(p, {"retention.runs_days": 30}), lambda *a, **k: None)
    assert d.exists() and res["removed"] == []
