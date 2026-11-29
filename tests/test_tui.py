"""対話のセッション（M4、spec-tui）のテスト。画面の代わりに架空の Chat と入力を使う。表示は Rich の記録で確かめる。"""
from __future__ import annotations

import io
import re
import sys

import pytest
from pathlib import Path
from rich.console import Console

from llmc import errors as E
from llmc.browser.markdown import Segment
from llmc.config import Config, load_profile
from llmc.paths import Paths
from llmc.runtime.record import Sends
from llmc.tui import history as H
from llmc.tui import session as S
from llmc.tui.view import View, tail_rows, wrap_cells

URL = "https://m365.cloud.microsoft/chat/conversation/11111111-2222"


def tid_of(prompt: str) -> str:
    return re.findall(r"このターンの ID: (\w+)", prompt)[-1]


def sha_of(prompt: str, path: str) -> str | None:
    m = re.findall(rf'LLMC-CTX path="{re.escape(path)}" sha=(\w+)', prompt)
    return m[-1] if m else None


def body_of(prompt: str, path: str) -> str | None:
    m = re.search(rf'LLMC-CTX path="{re.escape(path)}" sha=\w+ lines=\d+ masked=\d+[^\n]*\n(.*?)\nLLMC-CTX-END', prompt, re.S)
    return m.group(1) if m else None


def proposal(tid, files: dict, desc="直しました"):
    """files: {path: (base, 中身)}。中身の最後の改行は、AI の回答と同じく LLMC-END の行の前の改行として書く。"""
    segs = [Segment("code", "\n".join(f'LLMC-PLAN id={tid} write="{p}"' for p in files))]
    for p, (base, body) in files.items():
        body = body.removesuffix("\n")
        segs.append(Segment("code", f'LLMC-FILE id={tid} path="{p}" base={base}\n{body}\nLLMC-END id={tid} path="{p}"'))
    segs.append(Segment("text", desc))
    segs.append(Segment("code", f"LLMC-DONE v=1 id={tid}"))
    return segs


def text_answer(s):
    return lambda prompt: [Segment("text", s)]


class FakeChat:
    def __init__(self, steps):
        self.steps = list(steps)
        self.prompts: list[str] = []
        self.new_chats = 0
        self.opened: list[str] = []
        self.relogin = False

    def new_chat(self):
        self.new_chats += 1

    def open_conversation(self, url):
        self.opened.append(url)

    def recheck(self, url):
        pass

    def ask(self, prompt, tid, on_progress=None):
        assert tid_of(prompt) == tid
        self.prompts.append(prompt)
        if on_progress:
            on_progress("途中の文", 1.0)
        segs = self.steps.pop(0)(prompt)
        text = "\n\n".join(s.text for s in segs)
        return S.ChatAnswer(text=text, segments=segs, filler=None, conversation_url=URL, seconds=1.0, method="copy_html")


class FakeInput:
    def __init__(self, lines=(), keys=()):
        self.lines = list(lines)
        self.keys = list(keys)
        self.statuses: list[str] = []

    def read(self, status):
        self.statuses.append(status)
        if not self.lines:
            raise EOFError
        x = self.lines.pop(0)
        if isinstance(x, BaseException):
            raise x
        return x

    def choose(self, message, choices, default="n"):
        return self.keys.pop(0)

    def line(self, message):
        return self.lines.pop(0)


@pytest.fixture
def cfg(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    return Config.load(Paths(home))


@pytest.fixture
def ws(tmp_path):
    w = tmp_path / "ws"
    (w / "src").mkdir(parents=True)
    (w / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (w / "docs").mkdir()
    (w / "docs" / "メモ.md").write_text("# 架空のメモ\n", encoding="utf-8")
    (w / ".env").write_text("TOKEN=abc\n", encoding="utf-8")
    return w


def make(cfg, ws, steps, lines=(), keys=()):
    con = Console(record=True, width=100, file=io.StringIO(), color_system=None)
    chat = FakeChat(steps)
    inp = FakeInput(lines, keys)
    sess = S.Session(cfg, lambda *a, **k: None, "20261129-000000-TEST01", View(con), inp, lambda: chat,
                     workspace=ws, site="copilot-m365", prof=load_profile("copilot-m365", cfg.paths), sends=Sends(cfg.paths))
    return sess, chat, inp, con


def shown(con) -> str:
    return con.export_text(clear=False)


# ---------------------------------------------------------------- ふつうの対話

def test_plain_chat_sends_without_rules_and_keeps_history(cfg, ws):
    sess, chat, inp, con = make(cfg, ws, [text_answer("## 答え\n\nこんにちは")], lines=["こんにちは"])
    sess.run()
    p = chat.prompts[0]
    assert "LLMC-PLAN" not in p and "回答の書式" not in p and "こんにちは" in p
    out = shown(con)
    assert "こんにちは" in out and "copy_html" in out
    convs = H.listing(cfg.paths.history)
    assert len(convs) == 1 and convs[0].url == URL and convs[0].first_request() == "こんにちは"
    assert "続き 1 ターン" in inp.statuses[-1] and "ブラウザ 開" in inp.statuses[-1]


def test_mention_attaches_file_with_rules(cfg, ws):
    sess, chat, inp, con = make(cfg, ws, [text_answer("見ました")], lines=["見て @src/calc.py"])
    sess.run()
    p = chat.prompts[0]
    assert "回答の書式（llmc/1）" in p and "llmc プロトコル" in p
    assert "見て src/calc.py" in p                      # @ を外したパスが要求の文に残る
    assert body_of(p, "src/calc.py") == "def add(a, b):\n    return a + b"
    assert sess.seen == {"SRC/CALC.PY": "full"}
    assert "calc.py 2 行" in shown(con)


def test_mention_of_secret_file_is_refused(cfg, ws):
    sess, chat, inp, con = make(cfg, ws, [], lines=["見て @.env"])
    sess.run()
    assert chat.prompts == []
    assert "NotAllowed" in shown(con)


def test_mention_outside_workspace_is_refused(cfg, ws):
    sess, chat, inp, con = make(cfg, ws, [], lines=["見て @../x.txt"])
    sess.run()
    assert chat.prompts == [] and "UsageError" in shown(con)


def test_secret_is_masked_in_prompt_and_restored_on_screen(cfg, ws):
    (ws / "conf.ini").write_text('password = "hunter2-kakuu-99"\n', encoding="utf-8")

    def step(prompt):
        tok = re.search(r"@@LLMC-MASK-\d+@@", prompt).group(0)
        return [Segment("text", f"値は {tok} です")]
    sess, chat, inp, con = make(cfg, ws, [step], lines=["確かめて @conf.ini"])
    sess.run()
    assert "hunter2-kakuu-99" not in chat.prompts[0]
    assert "値は hunter2-kakuu-99 です" in shown(con)           # 画面では戻す
    conv = H.listing(cfg.paths.history)[0]
    assert "hunter2-kakuu-99" not in conv.path.read_text(encoding="utf-8")   # 履歴には戻す前の文
    assert (sess.run_dir / "masks.json").exists()


def test_input_too_large_is_not_sent(cfg, ws):
    (ws / "big.txt").write_text("あ" * 200_000, encoding="utf-8")
    sess, chat, inp, con = make(cfg, ws, [], lines=["要約して @big.txt"])
    sess.run()
    assert chat.prompts == [] and "InputTooLarge" in shown(con)


# ---------------------------------------------------------------- 書き出し（5.2）

def edit_calc(prompt):
    t = tid_of(prompt)
    return proposal(t, {"src/calc.py": (sha_of(prompt, "src/calc.py"), "def add(a, b):\n    return a + b + 0\n")})


def test_write_proposal_confirmed_and_undone(cfg, ws):
    sess, chat, inp, con = make(cfg, ws, [edit_calc], lines=["直して @src/calc.py", "/undo"], keys=["y", "y"])
    sess.run()
    out = shown(con)
    assert "書き出しの提案があります（1 ファイル）" in out and "+1 −1" in out
    assert "ファイルの提案: src/calc.py" in out and "LLMC-FILE" not in out
    assert "1 ファイルを書きました" in out
    assert "戻しました" in out
    assert (ws / "src" / "calc.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a + b\n"
    assert "src/calc.py" in sess.dirty            # 戻したので、次のターンで付け直す


def test_write_declined(cfg, ws):
    sess, chat, inp, con = make(cfg, ws, [edit_calc], lines=["直して @src/calc.py"], keys=["n"])
    sess.run()
    assert (ws / "src" / "calc.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a + b\n"
    assert "書き出しませんでした" in shown(con)


def test_written_file_is_reattached_next_turn(cfg, ws):
    def second(prompt):
        assert "書き出した" not in prompt
        assert body_of(prompt, "src/calc.py") == "def add(a, b):\n    return a + b + 0"
        return [Segment("text", "了解")]
    sess, chat, inp, con = make(cfg, ws, [edit_calc, second], lines=["直して @src/calc.py", "ありがとう"], keys=["y"])
    sess.run()
    assert len(chat.prompts) == 2
    assert "書き出した calc.py" in shown(con)


def test_unseen_existing_file_is_not_written(cfg, ws):
    (ws / "other.py").write_text("x = 1\n", encoding="utf-8")

    def step(prompt):
        t = tid_of(prompt)
        return proposal(t, {"other.py": ("deadbeef", "x = 2\n")})
    sess, chat, inp, con = make(cfg, ws, [step], lines=["直して @src/calc.py"])
    sess.run()
    assert (ws / "other.py").read_text(encoding="utf-8") == "x = 1\n"
    assert "E_EXISTS_UNSEEN" in shown(con)


def test_new_file_is_created_and_choose_per_file(cfg, ws):
    def step(prompt):
        t = tid_of(prompt)
        return proposal(t, {"tests/test_calc.py": ("new", "def test_add():\n    assert True\n"),
                            "src/calc.py": (sha_of(prompt, "src/calc.py"), "# 書かない\n")})
    sess, chat, inp, con = make(cfg, ws, [step], lines=["テストを作って @src/calc.py"], keys=["e", "y", "n"])
    sess.run()
    assert (ws / "tests" / "test_calc.py").read_text(encoding="utf-8") == "def test_add():\n    assert True\n"
    assert (ws / "src" / "calc.py").read_text(encoding="utf-8").startswith("def add")


def test_write_into_git_or_protect_is_refused(cfg, ws):

    def step(prompt):
        t = tid_of(prompt)
        return proposal(t, {"docs/new.md": ("new", "x\n")})
    sess, chat, inp, con = make(cfg, ws, [step], lines=["書いて @src/calc.py"])
    sess.protect = ["docs/**"]
    sess.run()
    assert not (ws / "docs" / "new.md").exists()
    assert "E_PROTECTED" in shown(con)


def test_invalid_proposal_is_not_used(cfg, ws):
    def step(prompt):
        t = tid_of(prompt)
        segs = proposal(t, {"src/calc.py": (sha_of(prompt, "src/calc.py"), "x\n")})
        return segs[:-1]                                  # LLMC-DONE が無い
    sess, chat, inp, con = make(cfg, ws, [step], lines=["直して @src/calc.py"])
    sess.run()
    assert "途中で切れていた" in shown(con)
    assert (ws / "src" / "calc.py").read_text(encoding="utf-8").startswith("def add")


# ---------------------------------------------------------------- 読み取り（5.3）

def test_read_request_confirmed_then_proposal(cfg, ws):
    def ask_read(prompt):
        t = tid_of(prompt)
        return [Segment("code", f'LLMC-PLAN id={t} read="docs/メモ.md"\nLLMC-READ id={t} path="docs/メモ.md"'),
                Segment("code", f"LLMC-DONE v=1 id={t}")]

    def after(prompt):
        assert body_of(prompt, "docs/メモ.md") == "# 架空のメモ"
        assert "読み取りの要求への返答" in prompt
        t = tid_of(prompt)
        return proposal(t, {"docs/メモ.md": (sha_of(prompt, "docs/メモ.md"), "# 架空のメモ\n\n追記\n")})
    sess, chat, inp, con = make(cfg, ws, [ask_read, after], lines=["メモを直して @src/calc.py"], keys=["y", "y"])
    sess.run()
    out = shown(con)
    assert "AI がファイルを読みたがっています" in out
    assert (ws / "docs" / "メモ.md").read_text(encoding="utf-8") == "# 架空のメモ\n\n追記\n"


def test_read_of_secret_is_denied_without_asking(cfg, ws):
    def ask_read(prompt):
        t = tid_of(prompt)
        return [Segment("code", f'LLMC-PLAN id={t} read=".env"\nLLMC-READ id={t} path=".env"'),
                Segment("code", f"LLMC-DONE v=1 id={t}")]
    sess, chat, inp, con = make(cfg, ws, [ask_read], lines=["見て @src/calc.py"])
    sess.run()
    assert len(chat.prompts) == 1
    assert "送らないファイルなので断ります" in shown(con)


# ---------------------------------------------------------------- コマンド（4 章）

def test_new_chat_and_resume(cfg, ws):
    sess, chat, inp, con = make(cfg, ws, [text_answer("一"), text_answer("二"), text_answer("三")],
                                lines=["最初", "/new", "次", "/resume 2", "続き"])
    sess.run()
    assert chat.new_chats == 1           # /new のあとの送信で新しいチャット
    assert chat.opened == [URL]          # /resume で、会話の URL を開き直す
    assert "会話を続けます" in shown(con)


def test_unknown_command_and_help(cfg, ws):
    sess, chat, inp, con = make(cfg, ws, [], lines=["/nope", "/help", "/chats"])
    sess.run()
    out = shown(con)
    assert "知らないコマンドです" in out and "/resume" in out and "会話の履歴はまだありません" in out
    assert chat.prompts == []


def test_run_command_output_is_attached_and_not_unmasked(cfg, ws):
    cmd = f'"{sys.executable}" -c "print(\'password=kakuu-secret-42\')"'

    def step(prompt):
        assert "kakuu-secret-42" not in prompt
        tok = re.search(r"@@LLMC-MASK-\d+@@", prompt).group(0)
        return [Segment("text", f"出力は {tok}")]
    sess, chat, inp, con = make(cfg, ws, [step], lines=[f"/run {cmd} -- 見て"])
    sess.run()
    assert 'LLMC-CTX path="run.txt"' in chat.prompts[0]
    out = shown(con)
    assert re.search(r"出力は @@LLMC-MASK-\d+@@", out)    # exec が出どころの伏せ字は画面でも戻さない


def test_run_needs_separator(cfg, ws):
    sess, chat, inp, con = make(cfg, ws, [], lines=["/run git diff"])
    sess.run()
    assert "/run <コマンド> -- <要求>" in shown(con)


def test_ctrl_c_twice_quits_and_once_warns(cfg, ws):
    sess, chat, inp, con = make(cfg, ws, [], lines=[KeyboardInterrupt(), KeyboardInterrupt(), "まだ"])
    sess.run()
    assert "もう一度 Ctrl+C で終わります" in shown(con)
    assert inp.lines == ["まだ"]


def test_errors_keep_session_alive(cfg, ws):
    def boom(prompt):
        raise E.LoginRequired("ログインが要ります")
    sess, chat, inp, con = make(cfg, ws, [boom, text_answer("ok")], lines=["一", "二"])
    sess.run()
    out = shown(con)
    assert "LoginRequired" in out and "/login" in out
    assert len(chat.prompts) == 2


def test_browser_crash_reopens(cfg, ws):
    def crash(prompt):
        raise E.BrowserCrashed("落ちました")
    made = []
    sess, chat, inp, con = make(cfg, ws, [crash, text_answer("ok")], lines=["一", "二"])
    orig = sess.chat_factory
    sess.chat_factory = lambda: (made.append(1), orig())[1]
    sess.run()
    assert len(made) == 2


# ---------------------------------------------------------------- 部品

def test_split_mentions_and_args():
    t, ps, kept = S.split_mentions('見て @src/a.py と @"my file.txt" を。mail@example.com は別')
    assert ps == ["src/a.py", "my file.txt"] and kept == []
    assert t == "見て src/a.py と my file.txt を。mail@example.com は別"
    assert S.split_args('run "C:\\work\\loop.yaml" --dry-run') == ["run", "C:\\work\\loop.yaml", "--dry-run"]


def test_wrap_and_tail_count_wide_chars():
    assert wrap_cells("あいうえお", 4) == ["あい", "うえ", "お"]
    assert tail_rows("1\n2\nあいうえお", 4, 2) == ["うえ", "お"]


def test_history_roundtrip(tmp_path):
    c = H.Conversation.new(tmp_path, "copilot-m365")
    c.add("要求", "送った", "答え", ["a.py"], URL)
    c.mark_written(["a.py"])
    d = H.Conversation.load(c.path)
    assert d.url == URL and d.turns[0]["written"] == ["a.py"] and d.first_request() == "要求"
    (tmp_path / "broken.json").write_text("{", encoding="utf-8")
    assert len(H.listing(tmp_path)) == 1


def test_input_box_keys(ws):
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from llmc.tui.input import InputBox

    box = InputBox(ws, S.COMMANDS)

    def run(keys):
        with create_pipe_input() as inp:
            inp.send_text(keys)
            with create_app_session(input=inp, output=DummyOutput()):
                return box.read("状態")
    assert run("abc\ndef\r") == "abc\ndef"           # Ctrl+J（Ctrl+Enter）で改行、Enter で送る
    assert run("xyz\x03ok\r") == "ok"                # 文があるときの Ctrl+C は空にする
    with pytest.raises(KeyboardInterrupt):
        run("\x03")
    with pytest.raises(EOFError):
        run("\x04")
    files = box.files()
    assert "src/calc.py" in files and ".env" not in files


def test_no_command_without_tty_is_usage(monkeypatch, tmp_path):
    from llmc.cli import main as CLI
    monkeypatch.setenv("LLMC_HOME", str(tmp_path / "home"))
    assert CLI.main([]) == int(E.Exit.USAGE)


def test_choose_and_progress_render(ws):
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from llmc.tui.input import InputBox

    box = InputBox(ws, S.COMMANDS)
    with create_pipe_input() as inp:
        inp.send_text("e")
        with create_app_session(input=inp, output=DummyOutput()):
            assert box.choose("書き出しますか？", [("y", "はい"), ("e", "選ぶ")]) == "e"
    con = Console(record=True, width=40, height=10, file=io.StringIO(), color_system=None)
    pg = View(con).progress("生成中")
    pg.update(text="\n".join(f"行 {i}" for i in range(50)), seconds=3)
    con.print(pg._render())
    out = shown(con)
    assert "生成中 3 秒" in out and "行 49" in out and "行 40" not in out   # 末尾の（高さ − 6）行だけ


# ---------------------------------------------------------------- レビューの指摘（M4）

def test_at_word_that_is_not_a_file_is_sent_as_text(cfg, ws):
    sess, chat, inp, con = make(cfg, ws, [text_answer("違いは…")], lines=["@property と @types/node の違いは？"])
    sess.run()
    assert "@property と @types/node の違いは？" in chat.prompts[0]
    assert "回答の書式" not in chat.prompts[0]
    assert "文のまま送ります" in shown(con)


def test_control_chars_are_not_sent_to_terminal(cfg, ws):
    sess, chat, inp, con = make(cfg, ws, [text_answer("色\x1b[2J消す\x1b]52;c;eA==\x07")], lines=["一"])
    sess.run()
    out = shown(con)
    assert "\x1b" not in out and "\x07" not in out
    assert "⟦U+001B⟧" in out


def test_diff_title_is_not_markup(cfg, ws):
    def step(prompt):
        t = tid_of(prompt)
        return proposal(t, {"app/[id]/page.tsx": ("new", "x"), "a/[/x].py": ("new", "y")})
    sess, chat, inp, con = make(cfg, ws, [step], lines=["作って @src/calc.py"], keys=["y"])
    sess.run()
    out = shown(con)
    assert "app/[id]/page.tsx" in out and "2 ファイルを書きました" in out


def test_llmc_data_inside_workspace_is_not_read(tmp_path):
    ws = tmp_path / "home"
    cfg = Config.load(Paths(ws / "AppData" / "llmc"))
    (ws / "AppData" / "llmc" / "history").mkdir(parents=True)
    (ws / "AppData" / "llmc" / "history" / "x.json").write_text("{}", encoding="utf-8")
    (ws / "a.py").write_text("x = 1\n", encoding="utf-8")

    def ask_read(prompt):
        t = tid_of(prompt)
        p = "AppData/llmc/history/x.json"
        return [Segment("code", f'LLMC-PLAN id={t} read="{p}"\nLLMC-READ id={t} path="{p}"'),
                Segment("code", f"LLMC-DONE v=1 id={t}")]
    sess, chat, inp, con = make(cfg, ws, [ask_read], lines=["見て @a.py", "見て @AppData/llmc/history/x.json"])
    sess.run()
    out = shown(con)
    assert len(chat.prompts) == 1 and "送らないファイルなので断ります" in out
    assert "llmc のデータの中のファイル" in out


def test_undo_only_this_sessions_write(cfg, ws):
    sess, chat, inp, con = make(cfg, ws, [edit_calc], lines=["直して @src/calc.py"], keys=["y"])
    sess.run()
    other, _, inp2, con2 = make(cfg, ws, [], lines=["/undo"])
    other.run_id = "20261129-999999-OTHER1"
    other.write_ids = [other.run_id]
    other.run()
    assert "このセッションで戻せる書き出しはありません" in shown(con2)
    assert "+ 0" in (ws / "src" / "calc.py").read_text(encoding="utf-8")


def test_resume_does_not_reuse_old_mask_numbers(cfg, ws):
    c = H.Conversation.new(cfg.paths.history, "copilot-m365")
    c.add("前の要求 @@LLMC-MASK-0001@@", "送った @@LLMC-MASK-0001@@ @@LLMC-MASK-0002@@", "答え", [], URL)
    (ws / "conf.ini").write_text('password = "kakuu-new-value-7"\n', encoding="utf-8")
    seen = []

    def step(prompt):
        seen.extend(re.findall(r"@@LLMC-MASK-(\d+)@@", prompt))
        return [Segment("text", "ok")]
    sess, chat, inp, con = make(cfg, ws, [step], lines=["/resume 1", "見て @conf.ini"])
    sess.run()
    assert seen and all(int(n) > 2 for n in seen)


def test_login_failure_still_reopens_conversation(cfg, ws, monkeypatch):
    from llmc.cli import login as LG

    def fail(*a, **k):
        raise E.Cancelled("ログインの待ちをやめました")
    monkeypatch.setattr(LG, "run_login", fail)
    sess, chat, inp, con = make(cfg, ws, [text_answer("一"), text_answer("二")], lines=["一", "/login", "二"])
    sess.run()
    assert chat.opened == [URL]


def test_runtime_refuses_other_site_when_shared(cfg):
    from llmc.runtime.session import Runtime
    rt = Runtime(cfg, "session", lambda *a, **k: None)
    rt.driver, rt.site = object(), "copilot-m365"
    with pytest.raises(E.UsageError):
        rt.browser("copilot-consumer")
    assert rt.browser("copilot-m365") is rt.driver


def test_chat_rules_do_not_offer_read_ranges():
    from llmc.protocol import rules
    t = rules.text("chat", long=True)
    assert "LLMC-READ" in t and "grep=" not in t and "head=N" not in t


def test_input_works_while_playwright_loop_is_running(ws):
    """Playwright の同期 API はメインのスレッドに asyncio のループを持つ。その間も入力欄と確認が動くこと
    （組織の PC で、ブラウザを開いた後の確認が RuntimeError になった）。"""
    from playwright.sync_api import sync_playwright
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from llmc.tui.input import InputBox

    box = InputBox(ws, S.COMMANDS)

    def run(fn, keys):
        with create_pipe_input() as inp:
            inp.send_text(keys)
            with create_app_session(input=inp, output=DummyOutput()):
                return fn()
    pw = sync_playwright().start()
    try:
        assert run(lambda: box.choose("書き出しますか？", [("y", "はい"), ("n", "いいえ")]), "y") == "y"
        assert run(lambda: box.read("状態"), "abc\ndef\r") == "abc\ndef"
        with pytest.raises(KeyboardInterrupt):
            run(lambda: box.read("状態"), "\x03")
    finally:
        pw.stop()


# ---------------------------------------------------------------- 組織の PC で見つかった問題（M4 の後）

def test_undo_after_convert_in_session(cfg, ws, monkeypatch):
    """セッションの中の /convert の書き込みも /undo で戻せる（前は「このセッションで戻せる書き出しはありません」）。"""
    from llmc.cli import convert as CV
    from llmc.protocol import writer

    def fake_convert(args, cfg_, log, run_id, out):
        t = ws / "out.json"
        writer.apply([writer.Change("out.json", t, b"{}\n", orig=None, existed=False)], journal_dir=cfg_.paths.journal,
                     run_dir=cfg_.paths.run_dir("convert", run_id), run_id=run_id, workspace=ws)
        return {}
    monkeypatch.setattr(CV, "run_convert", fake_convert)
    sess, chat, inp, con = make(cfg, ws, [], lines=["/convert -i in.csv -o out.json JSON にして", "/undo"], keys=["y"])
    sess.run()
    assert "戻しました" in shown(con)
    assert not (ws / "out.json").exists()


def test_undo_command_does_not_take_ctrl_c_as_key(cfg, ws, monkeypatch):
    """llmc undo は input() で確かめるので、Ctrl+C をキーとして読む設定にしない（Enter で行が終わらず固まった）。"""
    from llmc.cli.convert import run_undo
    from llmc.runtime import keys as K

    class Boom:
        def __init__(self):
            raise AssertionError("CtrlCAsKey を使った")
    monkeypatch.setattr(K, "CtrlCAsKey", Boom)
    with pytest.raises(E.UsageError):       # 戻せる書き込みが無い、まで進めばよい
        run_undo(type("A", (), {"non_interactive": True, "yes": True, "force": False, "wait_busy": 0})(), cfg,
                 lambda *a, **k: None)


def test_loop_in_session_asks_approval_with_tui(cfg, ws, monkeypatch, tmp_path):
    import shutil

    import yaml

    from llmc.cli import loop as L
    from llmc.loop import definition as D
    example = Path(__file__).resolve().parents[1] / "examples" / "loop-tune-config"
    lw = tmp_path / "loopws"
    shutil.copytree(example, lw)
    d = yaml.safe_load((lw / "loop.yaml").read_text(encoding="utf-8"))
    d["run"]["commands"][0]["argv"][0] = sys.executable
    (lw / "loop.yaml").write_text(yaml.safe_dump(d, allow_unicode=True), encoding="utf-8")
    ran = []
    monkeypatch.setattr(L, "run_loop", lambda args, *a, **k: ran.append((args.non_interactive, args.approve_exec, args.site)) or {})
    defpath = str(lw / "loop.yaml")
    sess, chat, inp, con = make(cfg, ws, [], lines=[f'/loop run "{defpath}"', f'/loop run "{defpath}"'], keys=["n", "y"])
    sess.run()
    # 1 回目は承認しなかったので実行しない。2 回目は、記録した承認で動かす（--approve-exec は付けない）
    assert ran == [(True, False, "copilot-m365")]
    assert D.is_approved(D.load(lw / "loop.yaml"), cfg)
    assert "承認を記録しました" in shown(con)


def test_subcommands_use_session_site(cfg, ws, monkeypatch, tmp_path):
    import shutil

    import yaml

    from llmc.cli import convert as CV
    from llmc.cli import loop as L
    from llmc.loop import definition as D
    cfg.data["security"]["allowed_sites"] = ["copilot-m365", "copilot-consumer"]   # 許していても、セッションと違えば断る
    got = []
    monkeypatch.setattr(CV, "run_convert", lambda args, *a, **k: got.append(args.site) or {})
    example = Path(__file__).resolve().parents[1] / "examples" / "loop-tune-config"
    lw = tmp_path / "loopws"
    shutil.copytree(example, lw)
    d = yaml.safe_load((lw / "loop.yaml").read_text(encoding="utf-8"))
    d["backend"] = "copilot-consumer"
    d["run"]["commands"][0]["argv"][0] = sys.executable
    (lw / "loop.yaml").write_text(yaml.safe_dump(d, allow_unicode=True), encoding="utf-8")
    monkeypatch.setattr(L, "run_loop", lambda *a, **k: pytest.fail("別のサイトのループを動かした"))
    defpath = str(lw / "loop.yaml")
    sess, chat, inp, con = make(cfg, ws, [], lines=[
        "/convert -i a.csv -o a.json JSON にして", "/convert --site copilot-consumer -o b.json x",
        f'/loop run "{defpath}"', f'/loop approve "{defpath}"'], keys=["y"])
    sess.run()
    out = shown(con)
    assert got == ["copilot-m365"]                       # --site が無ければセッションのサイト
    assert "セッションのサイト（copilot-m365）と違う" in out   # 別のサイトの convert と loop run は断る
    assert D.is_approved(D.load(lw / "loop.yaml"), cfg)     # 承認だけなら、サイトが違っても記録できる
