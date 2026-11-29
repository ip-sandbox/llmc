"""ログと送信の記録（spec-runtime 6・7 章）。本文・回答・会話の題名・利用者のパスは書かない。"""
from __future__ import annotations

import json
import os
import time

from ..errors import LocalLimit, RateLimited
from ..paths import Paths


LOG_KEYS = {"command", "ok", "detail", "site", "chars", "inputs", "masked", "by_id", "method", "seconds", "kind",
            "cancelled", "code", "stage"}


class Log:
    """JSON Lines。1 行に時刻、run ID、イベントの名前、数値などの項目だけ。"""

    def __init__(self, paths: Paths, run_id: str):
        self.dir = paths.logs
        self.run_id = run_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self._prune()

    def __call__(self, event: str, **kw) -> None:
        rec = {"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "run": self.run_id, "event": event}
        for k, v in kw.items():
            if k not in LOG_KEYS:  # 書いてよい項目だけ（本文や値をうっかり書かないため）
                continue
            if isinstance(v, (int, float, bool)) or v is None:
                rec[k] = v
            elif isinstance(v, str) and len(v) <= 80:  # 短い符号（エラーの名前、方式の名前）だけ
                rec[k] = v
        p = self.dir / f"llmc-{time.strftime('%Y%m%d')}.jsonl"
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def _prune(self, days: int = 7) -> None:
        cutoff = time.time() - days * 86400
        for p in self.dir.glob("llmc-*.jsonl"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
            except OSError:
                pass


class Sends:
    """送信の時刻（NFR-14）。送信のボタンを押す前に追記する。"""

    def __init__(self, paths: Paths):
        self.path = paths.sends
        self.rate_path = paths.rate_limit

    def _times(self, since: float) -> list[float]:
        out = []
        try:
            with open(self.path, encoding="utf-8") as f:
                for line in f:
                    try:
                        t = json.loads(line)["t"]
                    except (ValueError, KeyError):
                        continue
                    if t >= since:
                        out.append(t)
        except FileNotFoundError:
            pass
        return out

    def check(self, per_hour: int | None, per_day: int | None) -> None:
        now = time.time()
        if per_hour and len(self._times(now - 3600)) >= per_hour:
            raise LocalLimit(f"送信の上限（1 時間に {per_hour} 回）に達しました")
        if per_day and len(self._times(now - 86400)) >= per_day:
            raise LocalLimit(f"送信の上限（1 日に {per_day} 回）に達しました")

    def record(self, site: str, run_id: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": time.time(), "site": site, "run": run_id}) + "\n")

    # 画面の 1 日の上限（spec-runtime 6 章）
    def check_rate_limited(self, site: str) -> None:
        try:
            d = json.loads(self.rate_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        until = d.get(site, {}).get("until", 0)
        if until > time.time():
            raise RateLimited(f"利用の上限の表示を受けたため、{time.strftime('%H:%M', time.localtime(until))} まで送りません"
                              "（--ignore-rate-limit で確かめ直せます）")

    def mark_rate_limited(self, site: str, until: float | None = None) -> None:
        try:
            d = json.loads(self.rate_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            d = {}
        d[site] = {"until": until or time.time() + 3600, "at": time.time()}
        self.rate_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.rate_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(d), encoding="utf-8")
        os.replace(tmp, self.rate_path)
