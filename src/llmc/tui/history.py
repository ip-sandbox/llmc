"""会話の履歴（spec-tui 7 章）。`%LOCALAPPDATA%\\llmc\\history\\<開始の時刻>-<短い ID>.json`。"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..paths import new_token

VERSION = 1


@dataclass
class Conversation:
    path: Path
    site: str
    url: str | None = None
    started: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)
    turns: list = field(default_factory=list)

    @classmethod
    def new(cls, root: Path, site: str) -> "Conversation":
        t = time.time()
        name = time.strftime("%Y%m%d-%H%M%S", time.localtime(t)) + "-" + new_token(4) + ".json"
        return cls(path=root / name, site=site, started=t, updated=t)

    @classmethod
    def load(cls, path: Path) -> "Conversation":
        d = json.loads(path.read_text(encoding="utf-8"))
        if d.get("llmc_history") != VERSION:
            raise ValueError("知らない版の履歴")
        return cls(path=path, site=d.get("site") or "", url=d.get("url"), started=float(d.get("started") or 0),
                   updated=float(d.get("updated") or 0), turns=list(d.get("turns") or []))

    def add(self, request: str, sent: str, answer: str, files: list[str], url: str | None = None) -> None:
        """request: 要求の文（伏せ字の後）。sent: 送った本文（伏せ字の後。規則は除く）。answer: 取り出した回答（伏せ字を戻す前）。"""
        self.turns.append({"at": time.time(), "request": request, "sent": sent, "answer": answer, "files": files,
                           "written": []})
        if url:
            self.url = url
        self.updated = time.time()
        self.save()

    def mark_written(self, written: list[str]) -> None:
        if self.turns:
            self.turns[-1]["written"] = list(self.turns[-1].get("written") or []) + written
            self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        d = {"llmc_history": VERSION, "site": self.site, "url": self.url, "started": self.started,
             "updated": self.updated, "turns": self.turns}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def first_request(self) -> str:
        """一覧に出す、最初の要求の 1 行目（ターン ID の行と規則を除く）。"""
        if not self.turns:
            return ""
        for line in (self.turns[0].get("request") or self.turns[0].get("sent") or "").split("\n"):
            s = line.strip()
            if s and not s.startswith(("このターンの ID", "llmc プロトコル", "#")):
                return s[:40]
        return ""


def listing(root: Path, limit: int = 20) -> list[Conversation]:
    """新しい順。読めないファイルは飛ばす。"""
    out = []
    try:
        files = sorted(root.glob("*.json"), key=lambda p: p.name, reverse=True)
    except OSError:
        return []
    for p in files:
        try:
            c = Conversation.load(p)
        except (OSError, ValueError):
            continue
        if c.turns:
            out.append(c)
        if len(out) >= limit:
            break
    out.sort(key=lambda c: c.updated, reverse=True)
    return out
