"""Edge の持ち方の決め方（spec-runtime 12.7）。引数 > 環境変数 LLMC_BROWSER > config.yaml > 既定。どの OS でも動く。"""
import pytest

from llmc.config import Config
from llmc.errors import UsageError
from llmc.paths import Paths


def cfg_with(tmp_path, text=None):
    p = Paths(tmp_path)
    if text is not None:
        p.root.mkdir(parents=True, exist_ok=True)
        p.config.write_text(text, encoding="utf-8")
    return Config.load(p)


def test_default_is_daemon(tmp_path):
    c = cfg_with(tmp_path)
    assert c.apply_browser_mode(None, {}) == ("daemon", "config.yaml")
    assert c.get("runtime.browser") == "daemon"


def test_config_yaml(tmp_path):
    c = cfg_with(tmp_path, "runtime:\n  browser: process\n")
    assert c.apply_browser_mode(None, {}) == ("process", "config.yaml")
    assert c.get("runtime.daemon_idle_min") == 120          # ほかの runtime のキーは残る


def test_env_beats_config(tmp_path):
    c = cfg_with(tmp_path, "runtime:\n  browser: daemon\n")
    assert c.apply_browser_mode(None, {"LLMC_BROWSER": " Process "}) == ("process", "環境変数 LLMC_BROWSER")
    assert c.get("runtime.browser") == "process"


def test_arg_beats_env(tmp_path):
    c = cfg_with(tmp_path, "runtime:\n  browser: process\n")
    assert c.apply_browser_mode("daemon", {"LLMC_BROWSER": "process"}) == ("daemon", "引数 --browser")
    assert c.get("runtime.browser_source") == "引数 --browser"


def test_empty_env_is_ignored(tmp_path):
    c = cfg_with(tmp_path)
    assert c.apply_browser_mode(None, {"LLMC_BROWSER": ""})[0] == "daemon"


@pytest.mark.parametrize("text,env", [("runtime:\n  browser: headless\n", {}), (None, {"LLMC_BROWSER": "edge"})])
def test_bad_values(tmp_path, text, env):
    with pytest.raises(UsageError):
        cfg_with(tmp_path, text).apply_browser_mode(None, env)
