"""規則の文（spec-agent 2 章）。原本は v1/rules.yaml。"""
from __future__ import annotations

import hashlib
from functools import lru_cache
from importlib import resources

import yaml

PROTOCOL = "llmc/1"


@lru_cache(maxsize=1)
def _load() -> dict:
    return yaml.safe_load(resources.files("llmc.protocol.rules.v1").joinpath("rules.yaml").read_text(encoding="utf-8"))


def rev() -> str:
    """規則の版: 原本の中身の SHA-256 の先頭 6 文字（2.2）。"""
    t = resources.files("llmc.protocol.rules.v1").joinpath("rules.yaml").read_text(encoding="utf-8").replace("\r\n", "\n")
    return hashlib.sha256(t.encode("utf-8")).hexdigest()[:6]


def text(use: str, long: bool = True, extra: tuple = ()) -> str:
    """use の節を並べる。extra は追加で入れる用途（loop_read: 読み取りを許したループ）。"""
    d = _load()
    uses = {use, *extra}
    parts = ["# 回答の書式（llmc/1）" if long else "# 回答の書式（llmc/1、前回と同じ）"]
    for s in d["sections"]:
        if uses & set(s["uses"]):
            parts.append((s["long"] if long else s["short"]).rstrip())
    if long:
        parts.append(d["example"].rstrip())
    return "\n".join(parts)


def header(tid: str) -> str:
    """プロンプトの冒頭と末尾に書く、版と ID（spec-file-protocol 5 章。指示行の完成形は書かない）。"""
    return f"llmc プロトコル: {PROTOCOL}（規則の版 {rev()}）\nこのターンの ID: {tid}"
