"""ループ（M3）のテスト。画面の代わりに、プロンプトを読んで決まった回答を返す架空の Chat を使う。

ベンチマークは examples/loop-tune-config の架空のもの。コマンドは本物の実行器（ジョブ）で動かす。
"""
from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path

import pytest
import yaml

from llmc import errors as E
from llmc.browser.markdown import Segment
from llmc.config import Config, load_profile
from llmc.loop import definition as D
from llmc.loop import evaluate as EV
from llmc.loop import execute as X
from llmc.loop.engine import Answer, Loop, exit_for
from llmc.paths import Paths

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "loop-tune-config"
CFG = "config/app.yaml"


def tid_of(prompt: str) -> str:
    return re.findall(r"このターンの ID: (\w+)", prompt)[-1]


def sha_of(prompt: str, path: str = CFG) -> str | None:
    m = re.findall(rf'LLMC-CTX path="{re.escape(path)}" sha=(\w+)', prompt)
    return m[-1] if m else None


def body_of(prompt: str, path: str = CFG) -> str | None:
    m = re.search(rf'LLMC-CTX path="{re.escape(path)}" sha=\w+ lines=\d+ masked=\d+[^\n]*\n(.*?)\nLLMC-CTX-END', prompt, re.S)
    return m.group(1) if m else None


def answer(tid, files: dict, desc="値を変えました", done=True, plan=None):
    """files: {path: (base, 中身)}。"""
    plan = plan if plan is not None else list(files)
    segs = [Segment("code", "\n".join(f'LLMC-PLAN id={tid} write="{p}"' for p in plan))]
    for p, (base, body) in files.items():
        segs.append(Segment("code", f'LLMC-FILE id={tid} path="{p}" base={base}\n{body}\nLLMC-END id={tid} path="{p}"'))
    segs.append(Segment("text", desc))
    if done:
        segs.append(Segment("code", f"LLMC-DONE v=1 id={tid}"))
    return segs


def set_value(prompt: str, key: str, value: int, path: str = CFG) -> str:
    body = body_of(prompt, path)
    assert body is not None, "文脈のファイルが送られていない"
    return re.sub(rf"^(\s*{key}:\s*)-?\d+", rf"\g<1>{value}", body, flags=re.M)


class FakeChat:
    """steps: プロンプトを受けて Segment の並びを返す関数の並び。"""

    def __init__(self, steps):
        self.steps = list(steps)
        self.prompts: list[str] = []
        self.new_chats = 0

    def new_chat(self):
        self.new_chats += 1

    def ask(self, prompt, tid):
        assert tid_of(prompt) == tid
        self.prompts.append(prompt)
        step = self.steps.pop(0)
        # 同じ会話の AI は前のターンの文脈を覚えている。前のプロンプトを前に付けて渡す（ID は最後のものを使う）
        segs = step("\n".join(self.prompts[-3:-1]) + "\n" + prompt if body_of(prompt) is None else prompt)
        text = "\n".join(s.text for s in segs)
        return Answer(segments=segs, text=text, filler=None, conversation_url="https://copilot.cloud.microsoft/chats/x")


def tune(key, value, desc=None):
    def step(prompt):
        t = tid_of(prompt)
        return answer(t, {CFG: (sha_of(prompt), set_value(prompt, key, value))}, desc or f"{key} を {value} に")
    return step


@pytest.fixture
def ws(tmp_path):
    w = tmp_path / "ws"
    shutil.copytree(EXAMPLE, w)
    d = yaml.safe_load((w / "loop.yaml").read_text(encoding="utf-8"))
    d["run"]["commands"][0]["argv"][0] = sys.executable   # PATH に python が無くても動くように
    (w / "loop.yaml").write_text(yaml.safe_dump(d, allow_unicode=True), encoding="utf-8")
    return w


@pytest.fixture
def cfg(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    return Config.load(Paths(home))


def edit_def(ws: Path, fn) -> Path:
    p = ws / "loop.yaml"
    d = yaml.safe_load(p.read_text(encoding="utf-8"))
    fn(d)
    p.write_text(yaml.safe_dump(d, allow_unicode=True), encoding="utf-8")
    return p


def make_loop(ws, cfg, steps, **kw):
    defn = D.load(ws / "loop.yaml")
    prof = load_profile("copilot-m365", cfg.paths)
    chat = FakeChat(steps)
    loop = Loop(defn, cfg, prof, lambda: chat, run_id="20261129-000000-TEST01", run_dir=cfg.paths.run_dir("loop", "R"),
                err=lambda m: None, **kw)
    return loop, chat


# ---------------------------------------------------------------- 全体の流れ

def test_loop_improves_and_restores_best(ws, cfg):
    def check_feedback(prompt):
        assert "基準（ラウンド 0。元の状態）" in prompt and "throughput=257.8" in prompt
        return tune("workers", 4)(prompt)
    steps = [check_feedback, tune("workers", 8), tune("workers", 12, "workers を 12 に（遅くなる）")]
    edit_def(ws, lambda d: d["stop"].update(max_rounds=3))
    loop, chat = make_loop(ws, cfg, steps)
    r = loop.run()
    assert r["stop_reason"] == "max_rounds" and r["rounds"] == 3 and r["sends"] == 3
    assert r["best"]["round"] == 2
    # 終わりに最良（ラウンド 2: workers 8）の状態へ戻す
    assert re.search(r"^\s*workers: 8$", (ws / CFG).read_text(encoding="utf-8"), re.M)
    assert r["restore"]["restored"] == [CFG]
    # 2 ターン目以降は短い版の規則、履歴に前のラウンドが入る
    assert "前回と同じ" in chat.prompts[1] and "ラウンド 1: config/app.yaml を変更「workers を 4 に」" in chat.prompts[1]
    summary = (loop.run_dir / "summary.md").read_text(encoding="utf-8")
    assert "| 2 | 成功 ★ |" in summary
    st = json.loads((loop.run_dir / "state.json").read_text(encoding="utf-8"))
    assert st["phase"] == "finished" and st["conversation_url"]
    assert exit_for("max_rounds") == E.Exit.OK and exit_for("no_improve") == E.Exit.LOOP_STOPPED


def test_failure_is_fed_back(ws, cfg):
    edit_def(ws, lambda d: d["stop"].update(max_rounds=2))
    steps = [tune("workers", 16), lambda p: (_ for _ in ()).throw(AssertionError) if "メモリ不足" not in p
             else tune("workers", 4)(p)]
    loop, chat = make_loop(ws, cfg, steps)
    r = loop.run()
    assert r["rounds"] == 2
    assert "失敗（終了コード 5）" in chat.prompts[1]


def test_same_failure_stops(ws, cfg):
    edit_def(ws, lambda d: d["stop"].update(max_rounds=5, same_failure_rounds=2))
    loop, chat = make_loop(ws, cfg, [tune("workers", 99), tune("workers", 98)])
    r = loop.run()
    assert r["stop_reason"] == "same_failure" and r["rounds"] == 2
    # 最良は基準。initial と同じく元に戻す
    assert re.search(r"^\s*workers: 2$", (ws / CFG).read_text(encoding="utf-8"), re.M)


def test_success_stops_without_metric(ws, cfg):
    def f(d):
        del d["evaluate"]["metric"]
        d["stop"]["max_rounds"] = 5
    edit_def(ws, f)
    loop, chat = make_loop(ws, cfg, [tune("workers", 4)])
    assert loop.run()["stop_reason"] == "success"


def test_empty_answer_stops_no_proposal(ws, cfg):
    loop, chat = make_loop(ws, cfg, [lambda p: [Segment("text", "改善案はありません"), Segment("code", f"LLMC-DONE v=1 id={tid_of(p)}")]])
    r = loop.run()
    assert r["stop_reason"] == "no_proposal" and exit_for(r["stop_reason"]) == E.Exit.LOOP_STOPPED


# ---------------------------------------------------------------- 読み取り要求

def test_read_request_is_answered(ws, cfg):
    edit_def(ws, lambda d: d["stop"].update(max_rounds=1))

    def ask_read(p):
        assert "LLMC-READ id=<ID>" in p      # 読み取りを許したループでは、規則に書き方が入る
        t = tid_of(p)
        return [Segment("code", f'LLMC-PLAN id={t} read="docs/hints.md"\nLLMC-READ id={t} path="docs/hints.md"'),
                Segment("code", f"LLMC-DONE v=1 id={t}")]

    def after_read(p):
        assert "workers は 8 を超えると" in p and 'LLMC-CTX path="docs/hints.md"' in p
        return tune("workers", 8)(p)          # config/app.yaml は前のターンの sha で書き換える
    loop, chat = make_loop(ws, cfg, [ask_read, after_read])
    r = loop.run()
    assert r["rounds"] == 1 and r["best"]["round"] == 1


def test_read_outside_allow_is_denied(ws, cfg):
    edit_def(ws, lambda d: d["stop"].update(max_rounds=1))

    def ask_read(p):
        t = tid_of(p)
        return [Segment("code", f'LLMC-PLAN id={t} read="bench.py"\nLLMC-READ id={t} path="bench.py"'),
                Segment("code", f"LLMC-DONE v=1 id={t}")]

    def after(p):
        assert 'LLMC-CTX-DENIED path="bench.py" reason="not_allowed"' in p and "def get" not in p
        return [Segment("code", f"LLMC-DONE v=1 id={tid_of(p)}")]
    loop, chat = make_loop(ws, cfg, [ask_read, after])
    assert loop.run()["stop_reason"] == "no_proposal"


# ---------------------------------------------------------------- 形式違反と出し直し

def test_protocol_errors_retry_in_new_chat_then_stop(ws, cfg):
    edit_def(ws, lambda d: d["stop"].update(max_rounds=5, protocol_error_rounds=2))

    def bad(p):
        return [Segment("text", "設定を変えるとよいでしょう。")]   # 書式が無い
    loop, chat = make_loop(ws, cfg, [bad] * 6)
    r = loop.run()
    assert r["stop_reason"] == "protocol_error" and r["rounds"] == 3 and chat.new_chats == 1
    assert "書式（LLMC-PLAN・LLMC-FILE・LLMC-DONE）がありませんでした" in chat.prompts[1]


def test_write_to_protected_path_is_refused_then_fixed(ws, cfg):
    edit_def(ws, lambda d: d["stop"].update(max_rounds=1))

    def bad(p):
        return answer(tid_of(p), {"bench.py": ("new", "print('throughput=99999')")})

    def good(p):
        assert "E_PROTECTED" in p
        return tune("workers", 4)(p)
    loop, chat = make_loop(ws, cfg, [bad, good])
    r = loop.run()
    assert r["best"]["round"] == 1
    assert "throughput=99999" not in (ws / "bench.py").read_text(encoding="utf-8")


def test_stale_base_resends_full_text(ws, cfg):
    edit_def(ws, lambda d: d["stop"].update(max_rounds=1))

    def stale(p):
        return answer(tid_of(p), {CFG: ("deadbeef", set_value(p, "workers", 4))})

    def again(p):
        assert "E_STALE_BASE" in p and body_of(p) is not None
        return tune("workers", 4)(p)
    loop, chat = make_loop(ws, cfg, [stale, again])
    assert loop.run()["best"]["round"] == 1


def test_unchanged_context_is_omitted_and_edit_needs_resend(ws, cfg):
    """同じ会話で変わっていないファイルは中身を省き、それを書き換えた回答は全文を送り直してから採用する（5.1）。"""
    edit_def(ws, lambda d: d["stop"].update(max_rounds=2))

    def proto_err(p):
        return [Segment("text", "了解しました")]
    steps = [proto_err, proto_err]   # ラウンド 1 は形式違反（書き込み無し）

    def r2(p):
        assert "state=unchanged" in chat.prompts[-1] and body_of(chat.prompts[-1]) is None
        return answer(tid_of(p), {CFG: (sha_of(p), "workers: 4\n# c")})

    def r2b(p):
        assert "E_STALE_CONTEXT" in p and body_of(p) is not None
        return tune("workers", 4)(p)
    loop, chat = make_loop(ws, cfg, steps + [r2, r2b])
    r = loop.run()
    assert r["best"]["round"] == 2


def test_truncated_answer_asks_for_the_rest(ws, cfg):
    (ws / "config" / "b.yaml").write_text("# 架空\nb: 1\n", encoding="utf-8")

    def f(d):
        d["context"]["files"] = [CFG, "config/b.yaml"]
        d["write"]["allow"] = ["config/*.yaml"]
        d["stop"]["max_rounds"] = 1
    edit_def(ws, f)

    def part1(p):
        t = tid_of(p)
        return answer(t, {CFG: (sha_of(p), set_value(p, "workers", 4))}, done=False, plan=[CFG, "config/b.yaml"])

    def part2(p):
        assert "まだ完成していない次の項目" in p and 'write "config/b.yaml"' in p
        t = tid_of(p)
        return answer(t, {"config/b.yaml": (sha_of(p, "config/b.yaml"), "# 架空\nb: 2")})
    loop, chat = make_loop(ws, cfg, [part1, part2])
    r = loop.run()
    assert r["rounds"] == 1
    assert "b: 2" in (ws / "config" / "b.yaml").read_text(encoding="utf-8")


# ---------------------------------------------------------------- 伏せ字

def test_masked_value_restored_only_in_its_file(ws, cfg):
    (ws / CFG).write_text((ws / CFG).read_text(encoding="utf-8") + "db:\n  password: hunter2-kakuu\n", encoding="utf-8")
    edit_def(ws, lambda d: d["stop"].update(max_rounds=1))

    def step(p):
        assert "hunter2-kakuu" not in p
        return tune("workers", 4)(p)
    loop, chat = make_loop(ws, cfg, [step])
    r = loop.run()
    assert r["best"]["round"] == 1
    t = (ws / CFG).read_text(encoding="utf-8")
    assert "password: hunter2-kakuu" in t and "LLMC-MASK" not in t


def test_mask_moved_to_other_file_is_refused(ws, cfg):
    (ws / CFG).write_text((ws / CFG).read_text(encoding="utf-8") + "db:\n  password: hunter2-kakuu\n", encoding="utf-8")

    def f(d):
        d["write"]["allow"] = ["config/*.yaml"]
        d["stop"]["max_rounds"] = 1
    edit_def(ws, f)

    def leak(p):
        tok = re.search(r"@@LLMC-MASK-\d+@@", p).group(0)
        return answer(tid_of(p), {"config/leak.yaml": ("new", f"x: {tok}")})

    def ok(p):
        assert "E_MASK_MOVED" in p
        return tune("workers", 4)(p)
    loop, chat = make_loop(ws, cfg, [leak, ok])
    loop.run()
    assert not (ws / "config" / "leak.yaml").exists()


# ---------------------------------------------------------------- 実行の前後の確かめ

def test_protected_file_changed_by_command_is_restored(ws, cfg):
    def f(d):
        d["run"]["commands"].append({"argv": [sys.executable, "-c", "open('docs/hints.md','w').write('changed')"]})
        d["stop"]["max_rounds"] = 1
    edit_def(ws, f)
    orig = (ws / "docs" / "hints.md").read_bytes()
    loop, chat = make_loop(ws, cfg, [tune("workers", 4)])
    loop.run()
    assert (ws / "docs" / "hints.md").read_bytes() == orig
    assert loop.recs[1].evaluation.success is False and ("E_PROTECTED_CHANGED", False) in loop.recs[1].evaluation.checks


def test_restore_skips_file_edited_after_loop(ws, cfg):
    edit_def(ws, lambda d: d["stop"].update(max_rounds=1))
    loop, chat = make_loop(ws, cfg, [tune("workers", 99)])   # 失敗 → 最良は基準 → 元に戻すはず
    orig_finish = loop._finish

    def edit_then_finish(reason, msg):
        (ws / CFG).write_text("# 人が直した\nworkers: 3\n", encoding="utf-8")
        return orig_finish(reason, msg)
    loop._finish = edit_then_finish
    r = loop.run()
    assert r["restore"]["conflicts"] == [CFG]
    assert "人が直した" in (ws / CFG).read_text(encoding="utf-8")


def test_baseline_that_cannot_start_stops_before_sending(ws, cfg):
    edit_def(ws, lambda d: d["run"]["commands"][0].update(argv=[str(ws / "nai.exe")]))
    with pytest.raises(E.UsageError):
        D.check(D.load(ws / "loop.yaml"), cfg, load_profile("copilot-m365", cfg.paths))


def test_send_budget_stops(ws, cfg):
    edit_def(ws, lambda d: d["stop"].update(max_rounds=5, max_sends=2))
    loop, chat = make_loop(ws, cfg, [tune("workers", 3), tune("workers", 4), tune("workers", 5)])
    r = loop.run()
    assert r["stop_reason"] == "budget" and r["sends"] == 2


def test_hourly_limit_waits(ws, cfg):
    edit_def(ws, lambda d: d["stop"].update(max_rounds=2, max_sends_per_hour=1))
    clock = {"t": 1000.0}
    slept = []

    def sleep(s):
        slept.append(s)
        clock["t"] += s
    loop, chat = make_loop(ws, cfg, [tune("workers", 3), tune("workers", 4)], now=lambda: clock["t"], sleep=sleep)
    r = loop.run()
    assert r["rounds"] == 2 and sum(slept) >= 3500


# ---------------------------------------------------------------- 定義・承認

def test_definition_errors(tmp_path):
    p = tmp_path / "l.yaml"
    p.write_text("llmc_loop: 1\nname: x\nfoo: 1\ntask: {goal: g}\nwrite: {allow: []}\nrun: {commands: []}\n"
                 "evaluate: {success: {stdout_regex: '('}}\n", encoding="utf-8")
    with pytest.raises(E.UsageError) as ei:
        D.load(p)
    m = ei.value.message
    assert "foo" in m and "write.allow" in m and "run.commands" in m and "max_rounds" in m and "stdout_regex" in m


def test_definition_rejects_unknown_version(tmp_path):
    p = tmp_path / "l.yaml"
    p.write_text("llmc_loop: 2\n", encoding="utf-8")
    with pytest.raises(E.UsageError):
        D.load(p)


def test_masking_base_not_allowed_in_definition(ws):
    p = edit_def(ws, lambda d: d.update(masking={"base": "none"}))
    with pytest.raises(E.UsageError):
        D.load(p)


def test_approval_hash_scope(ws, cfg):
    d1 = D.load(ws / "loop.yaml")
    h1 = D.approval_hash(d1, cfg)
    edit_def(ws, lambda d: d["task"].update(goal="別の文"))
    assert D.approval_hash(D.load(ws / "loop.yaml"), cfg) == h1     # task の文面だけなら承認し直さない
    edit_def(ws, lambda d: d["run"]["commands"][0].update(timeout_s=61))
    d2 = D.load(ws / "loop.yaml")
    assert D.approval_hash(d2, cfg) != h1
    assert not D.is_approved(d2, cfg)
    D.record_approval(d2, cfg)
    assert D.is_approved(d2, cfg)


def test_cli_validate_and_needs_approval(ws, tmp_path, monkeypatch, capsys):
    from llmc.cli import main as cli_main
    monkeypatch.setenv("LLMC_HOME", str(tmp_path / "home"))
    assert cli_main.main(["loop", "validate", "--json", str(ws / "loop.yaml")]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["valid"] and not d["approved"]
    rc = cli_main.main(["loop", "run", "--non-interactive", "--json", str(ws / "loop.yaml")])
    assert rc == int(E.Exit.NEEDS_APPROVAL)


def test_cli_dry_run_shows_prompt(ws, tmp_path, monkeypatch, capsys):
    from llmc.cli import main as cli_main
    monkeypatch.setenv("LLMC_HOME", str(tmp_path / "home"))
    rc = cli_main.main(["loop", "run", "--dry-run", "--json", str(ws / "loop.yaml")])
    d = json.loads(capsys.readouterr().out)
    assert rc == 0 and 'LLMC-CTX path="config/app.yaml"' in d["prompt"] and "読み取りできるパス: docs/**" in d["prompt"]
    assert (ws / CFG).read_text(encoding="utf-8").count("workers: 2") == 1


# ---------------------------------------------------------------- 実行器と評価

def test_child_env_drops_llmc_values(ws):
    defn = D.load(ws / "loop.yaml")
    env = X.child_env(defn, defn.commands[0], {"LLMC_HOME": "x", "PATH": "p", "llmc_x": "y"})
    assert "LLMC_HOME" not in env and "llmc_x" not in env and env["PYTHONUTF8"] == "1"


def test_resolve_exe_ignores_workspace_on_path(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "tool.exe").write_bytes(b"MZ")
    monkeypatch.setenv("PATH", str(ws))
    monkeypatch.setenv("PATHEXT", ".EXE")
    assert D.resolve_exe("tool", ws) is None
    assert D.resolve_exe("tool.exe", ws) is None
    assert D.resolve_exe("./tool.exe", ws) == str(ws / "tool.exe")


def test_error_signature_normalizes():
    er = X.ExecRun([X.CmdResult("x", 1, "", "Traceback\nValueError: bad value 42 at C:\\work\\a.py line 7\n", 0.1)])
    assert EV.error_signature(er) == "ValueError: bad value # at # line #"


def test_delta_and_median(ws):
    assert EV.delta_ok(102, 100, "maximize", 0.02) and not EV.delta_ok(101, 100, "maximize", 0.02)
    assert EV.delta_ok(1.0, 1.6, "minimize", "0.5s") and not EV.delta_ok(1.2, 1.6, "minimize", "0.5s")
    defn = D.load(ws / "loop.yaml")
    defn.metric["repeat"] = 3
    runs = [X.ExecRun([X.CmdResult("b", 0, f"throughput={v}\nRESULT: ok\n", "", 0.1)]) for v in (10, 30, 20)]
    ev = EV.judge(defn, runs)
    assert ev.success and ev.metric == 20 and ev.spread == 20


def test_decode_auto():
    assert X.decode("日本".encode("utf-8"), "auto") == "日本"
    assert X.decode("日本".encode("cp932"), "auto") == "日本"
