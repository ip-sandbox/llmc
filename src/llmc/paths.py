"""llmc のデータの置き場所（spec-security 5.1 が原本）。"""
from __future__ import annotations

import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

# ターン ID・run ID の文字（spec-agent。読み違えやすい文字を除く）
ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
RUN_KINDS = ("loop", "convert", "ask", "session")


def new_token(n: int = 6) -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(n))


def new_run_id(now: float | None = None) -> str:
    """`YYYYMMDD-HHMMSS-<6 文字>`（spec-security 5.1）。"""
    t = time.localtime(now if now is not None else time.time())
    return time.strftime("%Y%m%d-%H%M%S", t) + "-" + new_token()


@dataclass(frozen=True)
class Paths:
    root: Path

    @classmethod
    def default(cls) -> "Paths":
        override = os.environ.get("LLMC_HOME")  # テストと、利用者が置き場所を変えたいときだけ
        if override:
            return cls(Path(override))
        base = os.environ.get("LOCALAPPDATA")
        if not base:
            raise RuntimeError("LOCALAPPDATA が見つかりません（Windows で使ってください）")
        return cls(Path(base) / "llmc")

    @property
    def config(self) -> Path:
        return self.root / "config.yaml"

    @property
    def masking(self) -> Path:
        return self.root / "masking"

    @property
    def approvals(self) -> Path:
        return self.root / "approvals"

    @property
    def recipes(self) -> Path:
        return self.root / "recipes"

    @property
    def sites(self) -> Path:
        return self.root / "sites"

    def profile(self, site: str) -> Path:
        return self.root / "profiles" / site

    def run_dir(self, kind: str, run_id: str) -> Path:
        if kind not in RUN_KINDS:
            raise ValueError(kind)
        return self.root / "runs" / kind / run_id

    @property
    def journal(self) -> Path:
        return self.root / "journal"

    def diag(self, run_id: str) -> Path:
        return self.root / "diag" / run_id

    @property
    def state(self) -> Path:
        return self.root / "state"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def lock_file(self) -> Path:
        return self.state / "llmc.lock"

    @property
    def sends(self) -> Path:
        return self.state / "sends.jsonl"

    @property
    def rate_limit(self) -> Path:
        return self.state / "rate_limit.json"

    @property
    def history(self) -> Path:
        return self.root / "history"
