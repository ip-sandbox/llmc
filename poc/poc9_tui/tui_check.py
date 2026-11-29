"""PoC-9: TUI の部品（prompt_toolkit と Rich）が、組織の PC のターミナルで使えるかを確かめる。

Copilot にもブラウザにも接続しない。入力した文そのものは記録しない（一致したか・行数・文字数だけ）。
記録は out\\poc9-report.md（チャットに貼る）。

使い方（poc フォルダで。M4 で使うのと同じ、古いコマンドプロンプトの窓で）:
  .\\.venv\\Scripts\\python.exe poc9_tui\\tui_check.py            全部を順に
  .\\.venv\\Scripts\\python.exe poc9_tui\\tui_check.py --step render   一部だけ（env・render・input・live）

確かめること:
  env    ターミナルの種類、コードページ、VT の処理、フォント、ライブラリの版
  render 枠線（日本語を入れたときに右の線がそろうか）、記号（スピナーなど）、Markdown、差分の色
  input  枠付きの入力欄で、IME の入力、改行のキー（Alt+Enter・Ctrl+Enter・Ctrl+J）、複数行の貼り付け、
         長い行の折り返し、/ と @ の補完、下の案内の行、Ctrl+C
  live   生成中の表示（スピナーと流れる文）、そのあいだの Esc・Ctrl+C、画面より長い回答、
         終わったあとの Markdown への差し替えと、スクロールで見返せるか
"""
from __future__ import annotations

import argparse
import ctypes
import msvcrt
import os
import platform
import sys
import time
from ctypes import wintypes
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from common.report import Report, first_line  # noqa: E402

try:
    import prompt_toolkit
    import rich
    from importlib.metadata import version as _pkg_version
    from prompt_toolkit.application import Application
    from prompt_toolkit.completion import Completer, Completion
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import Float, FloatContainer, HSplit, Layout, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.layout.dimension import Dimension
    from prompt_toolkit.layout.menus import CompletionsMenu
    from prompt_toolkit.styles import Style
    from prompt_toolkit.widgets import Frame, TextArea
    from rich import box
    from rich.console import Console, Group
    from rich.live import Live
    from rich.markdown import Markdown
    from rich.panel import Panel
    from rich.spinner import Spinner
    from rich.syntax import Syntax
    from rich.text import Text
except ImportError as e:  # pragma: no cover
    print(f"ライブラリがありません: {e}\n  .\\.venv\\Scripts\\python.exe -m pip install -r requirements.txt",
          file=sys.stderr)
    sys.exit(2)

S_ENV, S_RENDER, S_INPUT, S_LIVE = "env: 環境", "render: 表示", "input: 入力", "live: 生成中の表示"
SAMPLE = ROOT / "out" / "poc9" / "sample"
CLIP_TEXT = ("架空の貼り付けの試験 1 行目\n"
             "def add(a, b):\n"
             "    return a + b\n"
             "\n"
             "  （空行の次。先頭に空白が 2 つ）\n"
             "最後の行")

k32 = ctypes.windll.kernel32
u32 = ctypes.windll.user32
con = Console(highlight=False)


# ---------------------------------------------------------------- 共通

def ask(rep: Report, section: str, item: str, question: str) -> bool | None:
    """y/n/s を聞いて記録する。s は確かめられなかった（SKIP）。"""
    while True:
        try:
            a = input(f"  {question} [y/n/s] ").strip().lower()
        except EOFError:
            a = "s"
        if a in ("y", "n", "s"):
            break
    status = {"y": "OK", "n": "NG", "s": "SKIP"}[a]
    rep.add(section, item, status)
    return {"y": True, "n": False, "s": None}[a]


def ask_text(question: str) -> str:
    try:
        return input(f"  {question} ").strip()
    except EOFError:
        return ""


def heading(title: str) -> None:
    print()
    print("=" * 60)
    print(title)
    print("=" * 60)


class COORD(ctypes.Structure):
    _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]


class CONSOLE_FONT_INFOEX(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_ulong), ("nFont", ctypes.c_ulong), ("dwFontSize", COORD),
                ("FontFamily", ctypes.c_uint), ("FontWeight", ctypes.c_uint),
                ("FaceName", ctypes.c_wchar * 32)]


class KeyPoll:
    """生成中のキーを読む（本体の CtrlCAsKey と同じく ENABLE_PROCESSED_INPUT を外す）。"""

    def __enter__(self):
        self.h = k32.GetStdHandle(-10)
        m = wintypes.DWORD()
        self.ok = bool(k32.GetConsoleMode(self.h, ctypes.byref(m)))
        self.old = m.value
        if self.ok:
            k32.SetConsoleMode(self.h, m.value & ~0x0001)
        while msvcrt.kbhit():
            msvcrt.getwch()
        return self

    def poll(self) -> str | None:
        if msvcrt.kbhit():
            return msvcrt.getwch()
        return None

    def __exit__(self, *a):
        if self.ok:
            k32.SetConsoleMode(self.h, self.old)


def set_clipboard(text: str) -> bool:
    k32.GlobalAlloc.restype = ctypes.c_void_p
    k32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [ctypes.c_void_p]
    k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    u32.SetClipboardData.restype = ctypes.c_void_p
    u32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    data = text.replace("\n", "\r\n").encode("utf-16-le") + b"\0\0"
    h = k32.GlobalAlloc(0x0002, len(data))
    p = k32.GlobalLock(h)
    ctypes.memmove(p, data, len(data))
    k32.GlobalUnlock(h)
    for _ in range(20):
        if u32.OpenClipboard(None):
            break
        time.sleep(0.1)
    else:
        return False
    try:
        u32.EmptyClipboard()
        return bool(u32.SetClipboardData(13, h))  # CF_UNICODETEXT
    finally:
        u32.CloseClipboard()


# ---------------------------------------------------------------- env

def step_env(rep: Report) -> None:
    heading("env: 環境を調べます（入力は要りません）")
    term = "Windows Terminal" if os.environ.get("WT_SESSION") else (
        "ConEmu" if os.environ.get("ConEmuPID") else "その他（コマンドプロンプトの窓など）")
    rep.add(S_ENV, "ターミナル", "INFO", term)
    rep.add(S_ENV, "コードページ", "INFO", {"input": k32.GetConsoleCP(), "output": k32.GetConsoleOutputCP()})
    hout = k32.GetStdHandle(-11)
    m = wintypes.DWORD()
    k32.GetConsoleMode(hout, ctypes.byref(m))
    before = m.value
    vt_ok = bool(k32.SetConsoleMode(hout, before | 0x0004))
    k32.SetConsoleMode(hout, before)
    rep.add(S_ENV, "VT の処理（ENABLE_VIRTUAL_TERMINAL_PROCESSING）", "OK" if vt_ok else "NG",
            {"有効にできる": vt_ok, "もとから有効": bool(before & 0x0004)})
    f = CONSOLE_FONT_INFOEX()
    f.cbSize = ctypes.sizeof(CONSOLE_FONT_INFOEX)
    if k32.GetCurrentConsoleFontEx(hout, False, ctypes.byref(f)):
        rep.add(S_ENV, "フォント", "INFO", {"名前": f.FaceName, "高さ": f.dwFontSize.Y, "幅": f.dwFontSize.X})
    else:
        rep.add(S_ENV, "フォント", "WARN", "取れない")
    sz = os.get_terminal_size()
    rep.add(S_ENV, "窓の大きさ", "INFO", {"columns": sz.columns, "lines": sz.lines})
    try:
        from prompt_toolkit.output.defaults import create_output
        out_cls = type(create_output()).__name__
    except Exception as e:  # noqa: BLE001
        out_cls = first_line(e)
    rep.add(S_ENV, "ライブラリ", "INFO", {
        "python": platform.python_version(), "rich": _pkg_version("rich"),
        "prompt_toolkit": prompt_toolkit.__version__, "prompt_toolkit の出力": out_cls,
        "rich の色": con.color_system, "rich の legacy_windows": con.legacy_windows,
        "rich の encoding": con.encoding})


# ---------------------------------------------------------------- render

def step_render(rep: Report) -> None:
    heading("render: 表示を確かめます")
    body = "作業フォルダ  C:\\work\\app\n/help でコマンドの一覧 · ブラウザは最初の送信で開きます"
    styles = [("1 丸い角", box.ROUNDED), ("2 四角", box.SQUARE), ("3 太線", box.HEAVY), ("4 ASCII", box.ASCII)]
    for name, b in styles:
        con.print(Panel(body, title=f"{name} · llmc 0.4.0", box=b, expand=False))
    ans = ask_text("右の縦線と角がそろって正しく見える枠の番号を、空白で区切って（例: 2 4。無ければ 0）:")
    good = [n for n in ans.split() if n in "1234"]
    rep.add(S_RENDER, "枠線（日本語入り）", "OK" if good else "NG", {"そろって見えた番号": good or ans})

    print()
    print("  記号: 1 [⠋⠙⠹⠸⠼⠴]  2 [● ✗ ✓ ›]  3 [─ ╭ ╮ ╰ ╯ │]  4 [⎿ ▌ … ·]  5 [- \\ | /]  6 [+ − ±]")
    ans = ask_text("□・?・空白・幅のずれなどで、正しく見えない組の番号を（例: 1 4。無ければ 0）:")
    bad = [n for n in ans.split() if n in "123456"]
    rep.add(S_RENDER, "記号", "OK" if not bad else "WARN", {"見えない組": bad})

    md = (
        "## 見出し\n\n"
        "境界値として次の 3 つを考えます。\n\n"
        "1. 0 のとき\n2. 負の数のとき\n3. **とても大きい**数のとき（`int` の上限）\n\n"
        "| 入力 | 期待 | 備考 |\n|---|---|---|\n| 0 | 0 | 境界 |\n| -1 | エラー | 負の数 |\n\n"
        "```python\ndef add(a: int, b: int) -> int:\n    # 足し算（架空）\n    return a + b\n```\n")
    con.print(Markdown(md))
    ask(rep, S_RENDER, "Markdown（見出し・番号・表・色付きのコード）", "上の Markdown は崩れずに見えますか")

    diff = ("--- a/src/calc.py\n+++ b/src/calc.py\n@@ -10,6 +10,9 @@\n"
            " def check(x):\n-    if x < 0:\n+    if x <= 0:\n+        # 0 も外す\n         raise ValueError\n")
    con.print(Panel(Syntax(diff, "diff", theme="ansi_dark", background_color="default"),
                    title="src/calc.py", box=box.SQUARE, expand=False))
    ask(rep, S_RENDER, "差分の色", "差分の行が色分けされて読めますか（- が赤、+ が緑など）")


# ---------------------------------------------------------------- input

SLASH = [("/new", "新しいチャット"), ("/chats", "会話の履歴の一覧"), ("/resume", "履歴の会話を続ける"),
         ("/run", "コマンドの出力を入力にする"), ("/paste", "クリップボードを入力にする"),
         ("/undo", "直前の書き出しを戻す"), ("/login", "ログインし直す"), ("/quit", "終わる")]


class LlmcCompleter(Completer):
    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        if text.startswith("/") and " " not in text:
            for cmd, meta in SLASH:
                if cmd.startswith(text):
                    yield Completion(cmd, start_position=-len(text), display_meta=meta)
            return
        word = document.get_word_before_cursor(WORD=True)
        if word.startswith("@"):
            prefix = word[1:].replace("\\", "/")
            for p in sorted(SAMPLE.rglob("*")):
                if p.is_file():
                    rel = p.relative_to(SAMPLE).as_posix()
                    if rel.lower().startswith(prefix.lower()) or ("/" not in prefix and p.name.lower().startswith(prefix.lower())):
                        yield Completion("@" + rel, start_position=-len(word), display_meta="ファイル")


def make_sample() -> None:
    for rel, body in [("src/calc.py", "def add(a, b):\n    return a + b\n"),
                      ("tests/test_calc.py", "def test_add():\n    assert True\n"),
                      ("docs/メモ.md", "# 架空のメモ\n")]:
        p = SAMPLE / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")


def read_input(status: str = "新しいチャット · 送信 今日 0・1 時間 0/20 · ブラウザ 閉") -> tuple[str, list[str]]:
    """枠付きの入力欄で 1 回読む。返り値は（文、押された改行のキーの名前の列）。"""
    seen: list[str] = []
    ta = TextArea(multiline=True, wrap_lines=True, completer=LlmcCompleter(), complete_while_typing=True,
                  prompt="› ", height=Dimension(min=1, max=10), dont_extend_height=True,
                  get_line_prefix=lambda lineno, wrap: "  " if (lineno > 0 or wrap > 0) else "")
    kb = KeyBindings()

    @kb.add("enter")
    def _enter(e):
        b = ta.buffer
        cs = b.complete_state
        if cs and cs.current_completion:
            b.apply_completion(cs.current_completion)
            return
        e.app.exit(result=b.text)

    @kb.add("tab")
    def _tab(e):
        b = ta.buffer
        if b.complete_state:
            b.complete_next()
        else:
            b.start_completion(select_first=True)

    @kb.add("s-tab")
    def _stab(e):
        if ta.buffer.complete_state:
            ta.buffer.complete_previous()

    @kb.add("escape", "enter")
    def _alt_enter(e):
        seen.append("Alt+Enter")
        ta.buffer.insert_text("\n")

    @kb.add("escape", "c-j")
    def _ctrl_enter(e):  # 古いコンソールでは Ctrl+Enter が Esc と Ctrl+J になる
        seen.append("Ctrl+Enter")
        ta.buffer.insert_text("\n")

    @kb.add("c-j")
    def _ctrl_j(e):
        seen.append("Ctrl+J")
        ta.buffer.insert_text("\n")

    @kb.add("c-c")
    def _cc(e):
        e.app.exit(exception=KeyboardInterrupt())

    @kb.add("c-d")
    def _cd(e):
        if not ta.text:
            e.app.exit(exception=EOFError())

    hint = Window(FormattedTextControl([("class:hint", "  Enter 送信 · Alt+Enter 改行 · / コマンド · @ ファイル")]),
                  height=1)
    stat = Window(FormattedTextControl([("class:status", "  " + status)]), height=1)
    body = FloatContainer(
        content=HSplit([Frame(ta), hint, stat]),
        floats=[Float(xcursor=True, ycursor=True, content=CompletionsMenu(max_height=8, scroll_offset=1))])
    style = Style.from_dict({"hint": "#888888", "status": "#888888 reverse", "frame.border": "#5f87af"})
    app = Application(layout=Layout(body, focused_element=ta), key_bindings=kb, style=style,
                      full_screen=False, erase_when_done=False, mouse_support=False)
    return app.run(), seen


def try_input(rep: Report, item: str, instruction: str, check) -> None:
    print()
    print(f"■ {item}")
    print(f"  {instruction}")
    try:
        text, keys = read_input()
    except KeyboardInterrupt:
        rep.add(S_INPUT, item, "SKIP", "Ctrl+C で飛ばした")
        return
    except EOFError:
        rep.add(S_INPUT, item, "SKIP", "Ctrl+D で飛ばした")
        return
    except Exception as e:  # noqa: BLE001
        rep.add(S_INPUT, item, "NG", first_line(e))
        return
    ok, detail = check(text, keys)
    detail.update({"行数": text.count("\n") + 1, "文字数": len(text), "改行のキー": keys})
    rep.add(S_INPUT, item, "OK" if ok else "NG", detail)


def step_input(rep: Report) -> None:
    heading("input: 入力を確かめます（Ctrl+C でその項目を飛ばせます）")
    make_sample()

    try_input(rep, "IME の入力", "IME をオンにして「漢字かな交じりのテスト」と入力し、Enter で送ってください",
              lambda t, k: (t == "漢字かな交じりのテスト", {"一致": t == "漢字かな交じりのテスト"}))

    for key in ("Alt+Enter", "Ctrl+Enter", "Ctrl+J"):
        try_input(rep, f"改行のキー {key}",
                  f"abc と打ち、{key} で改行し、def と打って Enter で送ってください"
                  + ("（全画面に切り替わったら、もう一度 Alt+Enter で戻し、Ctrl+C で飛ばす）" if key == "Alt+Enter" else ""),
                  lambda t, k, key=key: (t == "abc\ndef" and key in k, {"一致": t == "abc\ndef"}))

    if set_clipboard(CLIP_TEXT):
        for how in ("Ctrl+V", "右クリック"):
            try_input(rep, f"複数行の貼り付け（{how}）",
                      f"架空の 6 行をクリップボードに入れました。{how} で貼り付け、そのまま Enter で送ってください"
                      "（貼っただけで送られてしまったら、続きの行が次の欄に入るので、Ctrl+C で飛ばす）",
                      lambda t, k: (t.replace("\r\n", "\n").rstrip("\n") == CLIP_TEXT,
                                    {"一致": t.replace("\r\n", "\n").rstrip("\n") == CLIP_TEXT,
                                     "期待の行数": CLIP_TEXT.count("\n") + 1}))
    else:
        rep.add(S_INPUT, "複数行の貼り付け", "SKIP", "クリップボードに入れられなかった")

    try_input(rep, "長い行の折り返し",
              "IME で、窓の幅を 2 回超えるくらいの長い日本語を打ってください。途中で ← → でカーソルを動かし、"
              "カーソルの位置が文字とずれないかを見て、Enter で送ってください",
              lambda t, k: (len(t) > 0, {}))
    ask(rep, S_INPUT, "長い行の折り返し（見た目）", "折り返しとカーソルの位置は正しく見えましたか")

    try_input(rep, "/ の補完", "/ を打つと出るメニューから、↓ で /resume を選んで Enter、もう一度 Enter で送ってください",
              lambda t, k: (t.strip() == "/resume", {"一致": t.strip() == "/resume"}))
    try_input(rep, "@ の補完", "見て と打ち、空白のあと @s と打って、メニューから @src/calc.py を選んで Enter、もう一度 Enter",
              lambda t, k: ("@src/calc.py" in t, {"含む": "@src/calc.py" in t}))
    try_input(rep, "@ の補完（日本語の名前）", "@docs/ と打って、メニューから @docs/メモ.md を選んで Enter、もう一度 Enter",
              lambda t, k: ("@docs/メモ.md" in t, {"含む": "@docs/メモ.md" in t}))
    ask(rep, S_INPUT, "枠と下の 2 行", "入力欄の枠と、下の案内の行・状態の行は崩れずに見えましたか")

    print()
    print("■ Ctrl+C")
    print("  何も打たずに Ctrl+C を押してください")
    try:
        read_input()
        rep.add(S_INPUT, "Ctrl+C", "NG", "Enter で終わった")
    except KeyboardInterrupt:
        rep.add(S_INPUT, "Ctrl+C", "OK", "受け取れた")
    except EOFError:
        rep.add(S_INPUT, "Ctrl+C", "NG", "Ctrl+D で終わった")


# ---------------------------------------------------------------- live

def fake_answer(n_lines: int) -> list[str]:
    lines = ["## 架空の回答", "", "境界値として次を考えます。", ""]
    i = 1
    while len(lines) < n_lines:
        lines.append(f"{i}. 架空の項目 {i}: 入力が {i * 10} のときは、結果が {i * 20} になることを確かめる")
        i += 1
    return lines


def stream(rep: Report, item: str, n_lines: int, seconds: float, want_key: str | None) -> None:
    lines = fake_answer(n_lines)
    full = "\n".join(lines)
    t0 = time.monotonic()
    got, got_at = None, None
    rows = max(5, os.get_terminal_size().lines - 6)
    errs = None
    try:
        with KeyPoll() as kp, Live(console=con, refresh_per_second=8, transient=True) as live:
            while True:
                el = time.monotonic() - t0
                if el >= seconds:
                    break
                shown = full[: int(len(full) * el / seconds)]
                tail = shown.splitlines()[-rows:]
                hint = "Esc か Ctrl+C で止める"
                live.update(Group(Spinner("dots", text=Text(f"生成中 {el:4.1f} 秒 · {len(shown):,} 字   {hint}",
                                                             style="dim")),
                                  Text("\n".join("  " + s for s in tail))))
                k = kp.poll()
                if k in ("\x1b", "\x03"):
                    got, got_at = {"\x1b": "Esc", "\x03": "Ctrl+C"}[k], round(el, 1)
                    break
                time.sleep(0.05)
    except KeyboardInterrupt:
        errs = "KeyboardInterrupt（キーとして読めなかった）"
    con.print(Markdown(full))
    con.print(Text(f"  ── {time.monotonic() - t0:.1f} 秒 · {len(full):,} 字 · 架空", style="dim"))
    detail = {"押されたキー": got, "秒": got_at, "行数": n_lines}
    if errs:
        rep.add(S_LIVE, item, "NG", {**detail, "エラー": errs})
    elif want_key:
        rep.add(S_LIVE, item, "OK" if got == want_key else "NG", detail)
    else:
        rep.add(S_LIVE, item, "INFO", detail)


def step_live(rep: Report) -> None:
    heading("live: 生成中の表示を確かめます")
    input("  短い回答を 10 秒かけて流します。何も押さずに見てください。Enter で始めます ")
    stream(rep, "短い回答", 20, 10, None)
    ask(rep, S_LIVE, "スピナーと流れる文", "流している間、ちらつきや、行の重なり・残りが無く見えましたか")
    ask(rep, S_LIVE, "Markdown への差し替え", "終わったあと、流していた表示が消えて、Markdown の表示だけが残りましたか")

    input("  次は 20 秒流します。始まって数秒したら Esc を押してください。Enter で始めます ")
    stream(rep, "生成中の Esc", 40, 20, "Esc")
    input("  次は 20 秒流します。始まって数秒したら Ctrl+C を押してください。Enter で始めます ")
    stream(rep, "生成中の Ctrl+C", 40, 20, "Ctrl+C")

    input("  最後に、窓の高さより長い回答（120 行）を 12 秒で流します。何も押さずに見てください。Enter で始めます ")
    stream(rep, "長い回答", 120, 12, None)
    ask(rep, S_LIVE, "長い回答の流し方", "流している間、末尾の数十行だけが崩れずに見えていましたか")
    ask(rep, S_LIVE, "スクロールで見返す", "窓を上にスクロールすると、回答の 1 行目（## 架空の回答）から全部が見えますか")


# ---------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser(description="PoC-9: TUI の部品を確かめる")
    ap.add_argument("--step", choices=["all", "env", "render", "input", "live"], default="all")
    args = ap.parse_args()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("ターミナルの窓で直接実行してください（パイプ・リダイレクトでは動きません）", file=sys.stderr)
        return 2
    rep = Report("poc9" + ("" if args.step == "all" else "-" + args.step), "PoC-9: TUI の部品（prompt_toolkit と Rich）")
    steps = {"env": step_env, "render": step_render, "input": step_input, "live": step_live}
    try:
        for name, fn in steps.items():
            if args.step in ("all", name):
                try:
                    fn(rep)
                except KeyboardInterrupt:
                    rep.add(name, "（中断）", "SKIP", "Ctrl+C")
                except Exception as e:  # noqa: BLE001
                    rep.add(name, "（エラー）", "NG", first_line(e))
    finally:
        path = rep.write()
        print(f"\n記録: {path}\nこのファイルの中身をチャットに貼ってください")
    return 0


if __name__ == "__main__":
    sys.exit(main())
