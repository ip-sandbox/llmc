"""文字の代わりの記号と戻し（spec-file-protocol 9.6・9.7、spec-security 4.6）。

送る側（マスキングの後に、文脈ファイル・実行結果・読み取りの返答にかける）:
  - U+00A0 → ⟦U+00A0⟧（送信の時点で空白になる。PoC-6 の E1）
  - 「[」英数字と _ だけ「]」の直後の「:」→ ⟦U+003A⟧（回答の描画で消える。E4〜E6）
  - http:// と https:// の「:」→ ⟦U+003A⟧（送信の時点でリンクの HTML になる。E7・E10）
  - 元からある &lt; &gt; の「&」→ ⟦U+0026⟧（受け取る側で &lt; を戻すときに、戻しすぎないため。E9）
受け取る側（ファイルの中身）: LF にそろえる → 空行の代わりの行 → &lt; &gt; → ⟦U+XXXX⟧ → 伏せ字（呼び出し元）
"""
from __future__ import annotations

import re

PH_RE = re.compile(r"⟦U\+([0-9A-F]{4})⟧")
KNOWN = {"00A0": " ", "003A": ":", "0026": "&"}
_BRACKET_COLON = re.compile(r"(\[[A-Za-z0-9_]+\]):")
_URL_COLON = re.compile(r"\b(https?):(?=//)", re.I)
_ENTITY = re.compile(r"&(lt|gt);")


class PlaceholderInSource(ValueError):
    """元の文字列に ⟦U+ が元からある（戻すときに区別できないので送らない。9.7）。"""


def encode(text: str) -> str:
    if "⟦U+" in text:
        raise PlaceholderInSource()
    t = text.replace(" ", "⟦U+00A0⟧")
    t = _ENTITY.sub(lambda m: "⟦U+0026⟧" + m.group(1) + ";", t)
    t = _BRACKET_COLON.sub(lambda m: m.group(1) + "⟦U+003A⟧", t)
    t = _URL_COLON.sub(lambda m: m.group(1) + "⟦U+003A⟧", t)
    return t


def restore_lines(lines: list[str], filler: str | None) -> tuple[list[str], list[dict]]:
    """ファイルの中身（行の並び。LF でそろえたもの）を戻す。(戻した行, 警告)"""
    warnings: list[dict] = []
    out = []
    n_filler = 0
    for line in lines:
        if filler is not None and line == filler:
            out.append("")
            n_filler += 1
        else:
            out.append(line)
    if n_filler:
        warnings.append({"code": "W_SPACE_LINE_RESTORED", "count": n_filler})
    text = "\n".join(out)
    n_ent = len(_ENTITY.findall(text))
    text = text.replace("&lt;", "<").replace("&gt;", ">")
    if n_ent:
        warnings.append({"code": "W_ENTITY_RESTORED", "count": n_ent})
    unknown = set()

    def rep(m):
        code = m.group(1)
        if code in KNOWN:
            return KNOWN[code]
        unknown.add(code)
        return m.group(0)
    text = PH_RE.sub(rep, text)
    if unknown:
        warnings.append({"code": "W_UNKNOWN_PLACEHOLDER", "codes": sorted(unknown)})
    return text.split("\n"), warnings


def suspect_link_html(text: str) -> bool:
    """URL がリンクの HTML になって書き返された（E_LINK_HTML）。"""
    return "fai-ChatInputEntity" in text
