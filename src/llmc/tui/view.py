"""表示（spec-tui 3 章）。Rich で、ふつうのターミナルの中に上から順に出す。"""
from __future__ import annotations

import difflib
import re
import time

from rich import box
from rich.cells import cell_len
from rich.console import Console, Group
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.spinner import Spinner
from rich.syntax import Syntax
from rich.text import Text

CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
DIFF_LINES = 60      # 1 ファイルの差分を一度に出す行数（5.2）
STOP_HINT = "Esc か Ctrl+C で止める"


def safe(s: str) -> str:
    """端末の制御文字（ESC など。改行とタブは除く）を見える形にする。回答やファイルから端末を操作させないため。"""
    return CTRL_RE.sub(lambda m: f"⟦U+{ord(m.group(0)):04X}⟧", s)


def wrap_cells(line: str, width: int) -> list[str]:
    """表示の幅（全角は 2）で折り返す。生成中の表示で、窓の高さを超えないように数えるため。"""
    if width <= 0:
        return [line]
    out, cur, w = [], "", 0
    for ch in line:
        cw = cell_len(ch)
        if w + cw > width and cur:
            out.append(cur)
            cur, w = "", 0
        cur += ch
        w += cw
    out.append(cur)
    return out


def tail_rows(text: str, width: int, rows: int) -> list[str]:
    """末尾の rows 行（折り返した後の行で数える）。"""
    out: list[str] = []
    for line in reversed(text.split("\n")):
        out[:0] = wrap_cells(line, width)
        if len(out) >= rows:
            break
    return out[-rows:] if rows > 0 else []


class Progress:
    """生成中の表示（3.3）。終わったら消える（transient）。"""

    def __init__(self, console: Console, phase: str):
        self.c = console
        self.phase = phase
        self.text = ""
        self.t0 = time.monotonic()
        self.seconds: float | None = None
        self.live = Live(console=console, refresh_per_second=8, transient=True, get_renderable=self._render)

    def __enter__(self):
        self.live.start()
        return self

    def __exit__(self, *exc):
        self.live.stop()
        return False

    def update(self, phase: str | None = None, text: str | None = None, seconds: float | None = None) -> None:
        if phase is not None:
            self.phase = phase
        if text is not None:
            self.text = text
        if seconds is not None:
            self.seconds = seconds

    def _render(self):
        sec = self.seconds if self.seconds is not None else time.monotonic() - self.t0
        head = f"{self.phase} {sec:.0f} 秒"
        if self.text:
            head += f" · {len(self.text):,} 字"
        spin = Spinner("dots", text=Text(f"{head}        {STOP_HINT}", style="dim"))
        if not self.text:
            return spin
        rows = max(3, self.c.size.height - 6)
        lines = tail_rows(safe(self.text.strip("\n")), max(10, self.c.size.width - 4), rows)
        return Group(spin, Text("\n".join("  " + s for s in lines)))


class View:
    def __init__(self, console: Console | None = None):
        self.c = console or Console(highlight=False)

    # ------------------------------------------------------------ 起動・入力の控え（3.1・3.3）

    def banner(self, version: str, site_label: str, workspace: str) -> None:
        body = Text.assemble(("作業フォルダ  ", "dim"), workspace, "\n",
                             ("/help でコマンドの一覧 · ブラウザは最初の送信で開きます", "dim"))
        self.c.print(Panel(body, title=f"llmc {version} · {site_label}", title_align="left", box=box.ROUNDED,
                           expand=False, border_style="blue"))

    def user(self, text: str, note: str = "") -> None:
        lines = safe(text).split("\n")
        t = Text()
        for i, line in enumerate(lines):
            t.append(("› " if i == 0 else "  ") + line + ("\n" if i < len(lines) - 1 else ""), style="dim")
        self.c.print(t)
        if note:
            self.c.print(Text(f"  （{safe(note)}）", style="dim"))

    def progress(self, phase: str) -> Progress:
        return Progress(self.c, phase)

    # ------------------------------------------------------------ 回答（3.4）

    def answer(self, markdown: str, footer: str, warnings: list | None = None, stopped: bool = False) -> None:
        self.c.print()
        if markdown.strip():
            self.c.print(Markdown(safe(markdown), code_theme="ansi_dark"))
        if stopped:
            self.c.print(Text("  （止めました。途中までです）", style="yellow"))
        self.c.print(Text(f"  ── {footer}", style="dim"))
        for w in warnings or []:
            self.c.print(Text(f"  ! {safe(str(w.get('message') or w.get('code')))}", style="yellow"))
        self.c.print()

    # ------------------------------------------------------------ 知らせ（3.5）

    def error(self, message: str, code: str | None = None, hint: str | None = None) -> None:
        t = Text("✗ ", style="bold red")
        t.append(safe(message))
        if code:
            t.append(f"（{code}）", style="red")
        self.c.print(t)
        if hint:
            self.c.print(Text("  " + safe(hint), style="dim"))

    def info(self, message: str) -> None:
        self.c.print(Text(safe(message), style="dim"))

    def ok(self, message: str) -> None:
        self.c.print(Text("✓ ", style="green") + Text(safe(message)))

    def warn(self, message: str) -> None:
        self.c.print(Text("! ", style="yellow") + Text(safe(message)))

    def heading(self, message: str) -> None:
        self.c.print(Text("● ", style="cyan") + Text(safe(message), style="bold"))

    def plain(self, text: str) -> None:
        self.c.print(Text(safe(text)))

    def markdown(self, text: str) -> None:
        self.c.print(Markdown(safe(text), code_theme="ansi_dark"))

    # ------------------------------------------------------------ 書き出しの確認（5.2）

    def changes(self, rows: list[tuple[str, str, int, int]]) -> None:
        """rows: (M/A, 相対パス, 足した行, 消した行)"""
        width = max((cell_len(r[1]) for r in rows), default=0)
        for op, rel, plus, minus in rows:
            t = Text(f"  {op} ", style="green" if op == "A" else "yellow")
            t.append(safe(rel) + " " * (width - cell_len(rel) + 3))
            t.append(f"+{plus}", style="green")
            if minus:
                t.append(f" −{minus}", style="red")
            self.c.print(t)

    def diff(self, rel: str, lines: list[str], start: int = 0) -> int:
        """差分を start 行目から DIFF_LINES 行出す。出し終えた位置を返す。"""
        chunk = lines[start:start + DIFF_LINES]
        if not chunk:
            return start
        body = Syntax(safe("\n".join(chunk)), "diff", theme="ansi_dark", background_color="default", word_wrap=True)
        self.c.print(Panel(body, title=Text(safe(rel)), title_align="left", box=box.ROUNDED, expand=False, border_style="blue"))
        end = start + len(chunk)
        if end < len(lines):
            self.c.print(Text(f"  残り {len(lines) - end} 行（d で続きを出します）", style="dim"))
        return end

    # ------------------------------------------------------------ 一覧

    def table(self, rows: list[str]) -> None:
        for r in rows:
            self.c.print(Text("  " + safe(r)))


def diff_lines(rel: str, before: str | None, after: str) -> tuple[list[str], int, int]:
    """(unified diff の行, 足した行, 消した行)"""
    a = [] if before is None else before.split("\n")
    b = after.split("\n")
    lines = list(difflib.unified_diff(a, b, fromfile=f"a/{rel}", tofile=f"b/{rel}", lineterm="", n=3))
    plus = sum(1 for x in lines if x.startswith("+") and not x.startswith("+++"))
    minus = sum(1 for x in lines if x.startswith("-") and not x.startswith("---"))
    return lines[2:] if len(lines) >= 2 else lines, plus, minus
