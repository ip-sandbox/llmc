"""入力欄（spec-tui 3.2）。prompt_toolkit の、画面全体を切り替えない Application で、枠付きの複数行の入力を読む。"""
from __future__ import annotations

import os
import time
from pathlib import Path

from prompt_toolkit.application import Application
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import Float, FloatContainer, HSplit, Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import Frame, TextArea

from ..security.secretfiles import is_secret_file

HINT = "  Enter 送信 · Ctrl+Enter 改行 · / コマンド · @ ファイル"
SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache", ".pytest_cache",
             ".tox", "dist", "build", ".idea", ".vs"}
MAX_FILES = 2000
STYLE = Style.from_dict({"hint": "#888888", "status": "#888888 reverse", "frame.border": "#5f87af",
                         "choice": "bold"})


def _run(app: Application):
    """別のスレッドで動かし、終わるのを待つ。Playwright の同期 API がメインのスレッドに asyncio のループを
    持っているので、同じスレッドでは prompt_toolkit が動かない（asyncio.run() cannot be called from a running
    event loop）。Playwright を呼ぶのは、これまでどおりメインのスレッドだけ。Ctrl+C などの例外は、そのまま返る。"""
    return app.run(in_thread=True)


def flush_typeahead() -> None:
    """待ちの間に打たれたキーを捨てる。生成中や取り出しの間に打った y が、書き出しの確認の答えにならないように。"""
    import sys
    if not sys.stdin.isatty():
        return
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.GetStdHandle(-10)
        k32.FlushConsoleInputBuffer(h)
    except Exception:  # noqa: BLE001  コンソールでなければ何もしない
        pass


def scan_files(root: Path, secret_allow: list | None = None, limit: int = MAX_FILES) -> list[str]:
    """補完に出すファイル（作業フォルダからの相対パス、/ 区切り）。大きなフォルダと秘密の置き場所らしいものは出さない。"""
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        for f in sorted(filenames):
            rel = f if rel_dir == "." else f"{rel_dir}/{f}"
            if is_secret_file(rel, secret_allow):
                continue
            out.append(rel)
            if len(out) >= limit:
                return out
    return out


def quote_path(rel: str) -> str:
    return f'@"{rel}"' if " " in rel else "@" + rel


class LlmcCompleter(Completer):
    def __init__(self, commands: list[tuple[str, str]], files):
        self.commands = commands
        self.files = files          # () -> list[str]

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        if text.startswith("/") and " " not in text and "\n" not in text:
            for cmd, meta in self.commands:
                if cmd.startswith(text):
                    yield Completion(cmd, start_position=-len(text), display_meta=meta)
            return
        word = document.get_word_before_cursor(WORD=True)
        if not word.startswith("@"):
            return
        prefix = word[1:].strip('"').replace("\\", "/").lower()
        n = 0
        for rel in self.files():
            low = rel.lower()
            name = low.rsplit("/", 1)[-1]
            if low.startswith(prefix) or ("/" not in prefix and prefix and name.startswith(prefix)) or not prefix:
                yield Completion(quote_path(rel), start_position=-len(word), display=rel)
                n += 1
                if n >= 50:
                    return


class InputBox:
    def __init__(self, workspace: Path, commands: list[tuple[str, str]], secret_allow: list | None = None):
        self.ws = workspace
        self.secret_allow = secret_allow
        self.history = InMemoryHistory()      # 打った文には秘密が入りうるので、ファイルには残さない（1.1）
        self._files: list[str] = []
        self._files_at = 0.0
        self.completer = LlmcCompleter(commands, self.files)

    def files(self) -> list[str]:
        if time.monotonic() - self._files_at > 10:
            try:
                self._files = scan_files(self.ws, self.secret_allow)
            except OSError:
                self._files = []
            self._files_at = time.monotonic()
        return self._files

    def read(self, status: str, default: str = "") -> str:
        """1 回読む。Ctrl+C は KeyboardInterrupt（入力欄が空のとき）、Ctrl+D は EOFError。"""
        flush_typeahead()   # 先に打っておく入力は受けない（spec-tui 1.1）
        ta = TextArea(text=default, multiline=True, wrap_lines=True, completer=self.completer, complete_while_typing=True,
                      history=self.history, prompt="› ", height=Dimension(min=1, max=10), dont_extend_height=True,
                      get_line_prefix=lambda lineno, wrap: "  " if (lineno > 0 or wrap > 0) else "")
        kb = KeyBindings()

        @kb.add("enter")
        def _enter(e):
            b = ta.buffer
            cs = b.complete_state
            if cs and cs.current_completion:
                b.apply_completion(cs.current_completion)
                return
            if b.text.strip():
                b.append_to_history()
            e.app.exit(result=b.text)

        @kb.add("c-j")            # Windows Terminal は Ctrl+Enter を Ctrl+J として渡す（PoC-9）
        @kb.add("escape", "c-j")  # 古いコンソールでは Ctrl+Enter が Esc と Ctrl+J になる
        def _newline(e):
            ta.buffer.insert_text("\n")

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

        @kb.add("c-c")
        def _cc(e):
            if ta.text:
                ta.buffer.reset()
            else:
                e.app.exit(exception=KeyboardInterrupt())

        @kb.add("c-d")
        def _cd(e):
            if not ta.text:
                e.app.exit(exception=EOFError())

        hint = Window(FormattedTextControl([("class:hint", HINT)]), height=1)
        stat = Window(FormattedTextControl([("class:status", "  " + status + "  ")]), height=1)
        body = FloatContainer(content=HSplit([Frame(ta), hint, stat]),
                              floats=[Float(xcursor=True, ycursor=True,
                                            content=CompletionsMenu(max_height=8, scroll_offset=1))])
        app = Application(layout=Layout(body, focused_element=ta), key_bindings=kb, style=STYLE,
                          full_screen=False, erase_when_done=True, mouse_support=False)
        return _run(app)

    def choose(self, message: str, choices: list[tuple[str, str]], default: str = "n") -> str:
        """1 つのキーで選ばせる（書き出しの確認など）。Ctrl+C と Esc は default。"""
        flush_typeahead()
        kb = KeyBindings()
        for key, _label in choices:
            kb.add(key)(lambda e, k=key: e.app.exit(result=k))
        kb.add("c-c")(lambda e: e.app.exit(result=default))
        kb.add("escape", eager=True)(lambda e: e.app.exit(result=default))
        text = [("", "  " + message + "  ")]
        for key, label in choices:
            text += [("class:choice", key), ("", f" {label} · ")]
        text[-1] = ("", text[-1][1].rstrip(" ·"))
        app = Application(layout=Layout(Window(FormattedTextControl(text), height=1)), key_bindings=kb, style=STYLE,
                          full_screen=False, erase_when_done=False)
        return _run(app)

    def line(self, message: str) -> str:
        """1 行だけ読む（/resume の番号など）。Ctrl+C は空。"""
        flush_typeahead()
        kb = KeyBindings()
        ta = TextArea(multiline=False, prompt=message)

        @kb.add("enter")
        def _enter(e):
            e.app.exit(result=ta.text)

        kb.add("c-c")(lambda e: e.app.exit(result=""))
        app = Application(layout=Layout(ta), key_bindings=kb, style=STYLE, full_screen=False, erase_when_done=False)
        return _run(app)
