"""コピーの HTML から、区分（文とコード）と Markdown を作る（spec-browser-driver 7.1）。

PoC: text/plain ではフェンスの行が消えることがある。HTML の <pre> がコードの区分の境目を正しく持つ。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser

BLOCK = {"p", "div", "section", "article", "blockquote", "table", "tr", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6"}
SKIP = {"script", "style", "button", "svg", "template"}


@dataclass
class Segment:
    kind: str      # text / code
    text: str


class _P(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.segs: list[Segment] = []
        self.buf: list[str] = []
        self.pre = 0
        self.code: list[str] = []
        self.skip = 0
        self.list_stack: list[list] = []   # [kind, n]
        self.heading = 0

    def _flush(self):
        t = "".join(self.buf)
        if t.strip():
            self.segs.append(Segment("text", t))
        self.buf = []

    def _nl(self, n: int = 1):
        cur = "".join(self.buf)
        need = n - (len(cur) - len(cur.rstrip("\n")))
        if cur and need > 0:
            self.buf.append("\n" * need)

    def handle_starttag(self, tag, attrs):
        if tag in SKIP:
            self.skip += 1
            return
        if self.skip:
            return
        if tag == "pre":
            self._flush()
            self.pre += 1
            self.code = []
            return
        if self.pre:
            if tag == "br":
                self.code.append("\n")
            return
        if tag == "br":
            self.buf.append("\n")
        elif tag in ("ul", "ol"):
            self._nl(1)
            self.list_stack.append([tag, 0])
        elif tag == "li":
            self._nl(1)
            depth = max(len(self.list_stack) - 1, 0)
            if self.list_stack and self.list_stack[-1][0] == "ol":
                self.list_stack[-1][1] += 1
                self.buf.append("  " * depth + f"{self.list_stack[-1][1]}. ")
            else:
                self.buf.append("  " * depth + "- ")
        elif re.fullmatch(r"h[1-6]", tag):
            self._nl(2)
            self.buf.append("#" * int(tag[1]) + " ")
            self.heading += 1
        elif tag in BLOCK:
            self._nl(2)
        elif tag in ("strong", "b"):
            self.buf.append("**")
        elif tag in ("em", "i"):
            self.buf.append("*")
        elif tag == "code":
            self.buf.append("`")
        elif tag in ("td", "th"):
            self.buf.append(" | ")

    def handle_endtag(self, tag):
        if tag in SKIP:
            self.skip = max(self.skip - 1, 0)
            return
        if self.skip:
            return
        if tag == "pre" and self.pre:
            self.pre -= 1
            self.segs.append(Segment("code", "".join(self.code).strip("\n")))
            return
        if self.pre:
            return
        if tag in ("ul", "ol") and self.list_stack:
            self.list_stack.pop()
            self._nl(2)
        elif re.fullmatch(r"h[1-6]", tag):
            self._nl(2)
        elif tag in BLOCK or tag == "li":
            self._nl(1 if tag in ("li", "tr") else 2)
        elif tag in ("strong", "b"):
            self.buf.append("**")
        elif tag in ("em", "i"):
            self.buf.append("*")
        elif tag == "code":
            self.buf.append("`")

    def handle_data(self, data):
        if self.skip:
            return
        if self.pre:
            self.code.append(data)
        else:
            self.buf.append(re.sub(r"[ \t\r\n]+", " ", data) if not data.isspace() else (" " if self.buf else ""))

    def close(self):
        super().close()
        self._flush()


def fragment(html: str) -> str:
    """CF_HTML の StartFragment〜EndFragment があればその中、無ければ全体。"""
    m = re.search(r"<!--StartFragment-->(.*)<!--EndFragment-->", html, re.S)
    return m.group(1) if m else html


def segments(html: str) -> list[Segment]:
    p = _P()
    p.feed(fragment(html))
    p.close()
    return p.segs


def fence_for(code: str) -> str:
    longest = max((len(m) for m in re.findall(r"`+", code)), default=0)
    return "`" * max(3, longest + 1)


def to_markdown(segs: list[Segment]) -> str:
    out = []
    for s in segs:
        if s.kind == "code":
            f = fence_for(s.text)
            out.append(f"{f}\n{s.text}\n{f}")
        else:
            t = "\n".join(line.rstrip() for line in s.text.strip("\n").split("\n"))
            t = re.sub(r"\n{3,}", "\n\n", t)
            out.append(t.strip())
    return "\n\n".join(x for x in out if x)


def code_blocks(segs: list[Segment]) -> list[str]:
    return [s.text for s in segs if s.kind == "code"]
