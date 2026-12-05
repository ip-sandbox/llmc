"""設定（spec-security 5.2）とサイト別プロファイル（spec-browser-driver 3.2）の読み込み。"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

import yaml

from .errors import NotAllowed, UsageError
from .paths import Paths

DEFAULTS = {
    "default_site": "copilot-m365",
    "security": {
        "allowed_sites": ["copilot-m365"],
        "allow_attach": False,
        "allow_download": False,
        "secret_files_allow": [],
    },
    "limits": {"sends_per_hour": None, "sends_per_day": None},
    "io": {"output_encoding": None, "input_encoding": None},
    "auth": {"recheck_idle_min": 60},
    # browser: daemon（常駐プロセスが Edge を持ち続ける）/ process（コマンドごとに開いて閉じる）。spec-runtime 12 章
    "runtime": {"prevent_sleep": False, "browser": "daemon", "daemon_idle_min": 120},
    # 保存の期間（日）。null なら消さない。llmc runs prune が使う（spec-security 5.5）
    "retention": {"runs_days": 30, "history_days": None},
}
BROWSER_MODES = ("daemon", "process")
# config.yaml からだけ変えられるキー（spec-security 5.2）
SECURITY_KEYS = ("security", "convert.python")
# サイト別プロファイルの上書きで変えられない項目（spec-security 6 章）
LOCKED_PROFILE_KEYS = ("browser", "site", "automation", "allowed_hosts")
# サイトごとに、url の上書きで向けてよいホスト（コードの中で固定する。個人版に向けて allowed_sites を回り込ませないため）
ALLOWED_HOSTS = {
    "copilot-m365": {"copilot.cloud.microsoft", "m365.cloud.microsoft", "www.microsoft365.com", "microsoft365.com"},
    "copilot-consumer": {"copilot.microsoft.com"},
}


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _load_yaml(p: Path) -> dict:
    try:
        d = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise UsageError(f"{p.name} を読めません: {e}") from None
    if d is None:
        return {}
    if not isinstance(d, dict):
        raise UsageError(f"{p.name} の形が違います（キーと値の組にしてください）")
    return d


@dataclass
class Config:
    data: dict
    paths: Paths

    @classmethod
    def load(cls, paths: Paths | None = None) -> "Config":
        paths = paths or Paths.default()
        user = _load_yaml(paths.config) if paths.config.exists() else {}
        return cls(_merge(DEFAULTS, user), paths)

    def get(self, dotted: str, default=None):
        cur = self.data
        for k in dotted.split("."):
            if not isinstance(cur, dict) or k not in cur:
                return default
            cur = cur[k]
        return cur

    def apply_browser_mode(self, arg: str | None, env) -> tuple[str, str]:
        """Edge の持ち方を決める（spec-runtime 12.7）。引数 --browser > 環境変数 LLMC_BROWSER > config.yaml > 既定 daemon。
        決めた値を runtime.browser に、出どころを runtime.browser_source に入れる（Runtime・doctor・browser status が読む）。"""
        if arg:
            mode, source = arg, "引数 --browser"
        else:
            v = (env.get("LLMC_BROWSER") or "").strip().lower()
            if v:
                mode, source = v, "環境変数 LLMC_BROWSER"
            else:
                mode, source = (self.get("runtime.browser") or "daemon"), "config.yaml"
        if mode not in BROWSER_MODES:
            raise UsageError(f"{source} の値は daemon か process にしてください: {mode}")
        rt = self.data.setdefault("runtime", {})
        rt["browser"], rt["browser_source"] = mode, source
        return mode, source

    def check_site_allowed(self, site: str) -> None:
        if site not in (self.get("security.allowed_sites") or []):
            raise NotAllowed(f"サイト {site} は config.yaml の security.allowed_sites で許していません"
                             "（個人版に会社のデータを送らないため。spec-security 9.2）")


def load_profile(site: str, paths: Paths) -> dict:
    """同梱の既定に、%LOCALAPPDATA%\\llmc\\sites\\<site>.yaml を重ねる。"""
    try:
        base_text = resources.files("llmc.sites").joinpath(f"{site}.yaml").read_text(encoding="utf-8")
    except FileNotFoundError:
        raise UsageError(f"サイト {site} のプロファイルがありません") from None
    base = yaml.safe_load(base_text)
    over_p = paths.sites / f"{site}.yaml"
    if over_p.exists():
        over = _load_yaml(over_p)
        for k in LOCKED_PROFILE_KEYS:
            if k in over:
                raise UsageError(f"{over_p.name} では {k} を変えられません（spec-security 6 章）")
        base = _merge(base, over)
    check_url(site, base.get("url", ""))
    return base


def check_url(site: str, url: str) -> None:
    from urllib.parse import urlsplit
    u = urlsplit(url)
    host = (u.hostname or "").lower()
    if u.scheme != "https" or host not in ALLOWED_HOSTS.get(site, set()):
        raise UsageError(f"サイト {site} の url に {host or url} は使えません（https で、"
                         + "・".join(sorted(ALLOWED_HOSTS.get(site, set()))) + " のどれか）")
