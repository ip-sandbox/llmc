"""ブラウザを使わない部分（入出力、送る本文、ロック、終了コード、秘密のファイル）。値はすべて架空。"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from llmc import errors as E
from llmc.cli.ask import build_prompt, decode_file, unmask
from llmc.io.console import decode_input, looks_lossy
from llmc.runtime.process import Lock
from llmc.security import masking as M
from llmc.security.secretfiles import is_secret_file

ROOT = Path(__file__).parents[1]


def test_exit_codes_match_spec():
    """spec-shell-integration 4 章の表と、errors.Exit が同じであること。"""
    doc = (ROOT / "docs/spec-shell-integration.md").read_text(encoding="utf-8")
    rows = re.findall(r"^\| (\d+) \| `EXIT_([A-Z_]+)` \|", doc, re.M)
    assert rows, "表が見つからない"
    assert {name: int(n) for n, name in rows} == {e.name: int(e) for e in E.Exit}


def test_decode_input():
    assert decode_input("日本語".encode("utf-8"))[1] == "utf-8"
    assert decode_input(b"\xef\xbb\xbfabc") == ("abc", "utf-8-sig")
    assert decode_input("日本語".encode("cp932"))[0] == "日本語"
    assert looks_lossy("??? ?? ?????\n???")
    assert not looks_lossy("日本語 ? ok")


def test_decode_file_rejects_binary():
    with pytest.raises(E.UsageError):
        decode_file(b"PK\x03\x04\x00\x00")
    assert decode_file("あ".encode("cp932")) == "あ"


def test_prompt_hides_paths_and_masks():
    from llmc.cli.ask import Item
    m = M.Masker(M.builtin_rules(env={}))
    it = Item(name="input1.yaml", text="password: Kz9-fictional\n", raw=b"password: Kz9-fictional\n", source="file:conf.yaml")
    p = build_prompt("説明して", [it], m)
    assert "Kz9-fictional" not in p.text
    assert 'LLMC-CTX path="input1.yaml"' in p.text and "masked=1" in p.text
    assert p.tid in p.text
    assert unmask("値は @@LLMC-MASK-0001@@ です", m.table) == "値は Kz9-fictional です"


def test_lock_refuses_second(tmp_path):
    p = tmp_path / "llmc.lock"
    with Lock(p) as a:
        a.acquire("ask")
        code = ("import sys; sys.path.insert(0, r'%s'); from llmc.runtime.process import Lock; from llmc.errors import Busy\n"
                "try:\n  Lock(__import__('pathlib').Path(r'%s')).acquire('x')\nexcept Busy as e:\n  print('busy', e.message)\n") % (ROOT / "src", p)
        r = subprocess.run([sys.executable, "-X", "utf8", "-c", code], capture_output=True, text=True, encoding="utf-8")
        assert r.stdout.startswith("busy")
        assert "ask" in r.stdout
    with Lock(p) as b:  # 外した後は取れる
        b.acquire("ask")


@pytest.mark.parametrize("path,secret", [
    (".env", True), ("a/.env.example", True), ("k/.ssh/known_hosts", True), ("app.py", False), ("docs/env.md", False),
])
def test_secret_files(path, secret):
    assert is_secret_file(path) is secret


# ---- レビューの指摘に対応したテスト ----

def test_utf16_file_is_accepted():
    """PowerShell 5.1 の `git diff > d.txt` は BOM 付きの UTF-16LE で書く。"""
    assert decode_file("\ufeffdiff --git a/x\n日本語".encode("utf-16-le")) == "diff --git a/x\n日本語"
    with pytest.raises(E.UsageError):
        decode_file(b"\x82\xa0\xff\xfe\x00zz")  # 厳密に復号できないものは送らない


def test_login_watch_waits_before_login_required():
    from llmc.browser.driver import LoginWatch
    t = [0.0]
    w = LoginWatch(10, now=lambda: t[0])
    assert w.update(True, False) is None          # 転送の途中で一瞬ログインの画面
    t[0] = 3
    assert w.update(False, False) is None         # 戻った
    t[0] = 5
    assert w.update(True, False) is None
    t[0] = 16
    assert w.update(True, False) == "login_required"   # 10 秒ずっといた
    assert LoginWatch(10).update(False, True) == "login_required"  # 資格情報の入力はすぐ


def test_readback_compares_lines():
    from llmc.browser.driver import readback_matches
    assert readback_matches("a\n  b\n", "a\n  b")
    assert readback_matches("a\u00a0b", "a b")
    assert not readback_matches("a\n  b", "a\nb")      # 行頭の空白（インデント）の崩れは見逃さない


def test_markdown_from_copy_html():
    from llmc.browser.markdown import segments, to_markdown
    h = ("<!--StartFragment--><h2>題</h2><p>文の<strong>強調</strong></p><ol><li>一</li><li>二</li></ol>"
         "<pre><code>if x &lt; 2:\n    y()</code></pre><!--EndFragment-->")
    md = to_markdown(segments(h))
    assert md.startswith("## 題")
    assert "**強調**" in md and "1. 一" in md and "2. 二" in md
    assert "```\nif x < 2:\n    y()\n```" in md


def _run_main(args, home, monkeypatch, capsys):
    import io
    from llmc.cli import main as cli_main
    monkeypatch.setenv("LLMC_HOME", str(home))
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b""), encoding="utf-8"))
    rc = cli_main.main(args)
    return rc, capsys.readouterr()


def test_main_dry_run_json(tmp_path, monkeypatch, capsys):
    import json
    f = tmp_path / "conf.yaml"
    f.write_text("password: Kz9-fictional-x\n", encoding="utf-8")
    rc, cap = _run_main(["ask", "--dry-run", "--json", "--no-stdin", "-i", str(f), "review Kz9-fictional-x"],
                        tmp_path / "home", monkeypatch, capsys)
    d = json.loads(cap.out)
    assert rc == 0 and d["status"] == "ok" and d["exit_code"] == 0
    assert "Kz9-fictional-x" not in d["prompt"]        # 要求の文の側も伏せる（部分をまたいだ漏れが無い）
    assert str(tmp_path) not in d["prompt"]            # 利用者のパスを送らない
    assert d["prompt"].startswith("このターンの ID: ")


def test_main_usage_json(tmp_path, monkeypatch, capsys):
    import json
    rc, cap = _run_main(["ask", "--json", "--no-stdin"], tmp_path / "home", monkeypatch, capsys)
    d = json.loads(cap.out)
    assert rc == 2 and d["status"] == "usage" and d["error"]["code"] == "UsageError"


def test_doctor_on_fresh_home_creates_nothing(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    rc, _ = _run_main(["doctor"], home, monkeypatch, capsys)
    assert rc == 0
    assert not home.exists()


def test_acl_private_dir(tmp_path):
    from llmc.security.acl import ensure_private_dir, is_private
    d = tmp_path / "data"
    ensure_private_dir(d)
    assert is_private(d)
    (d / "x.txt").write_text("a")
    assert is_private(d / "x.txt", require_protected=False)


def test_profile_override_cannot_change_url(tmp_path):
    from llmc.config import load_profile
    from llmc.paths import Paths
    p = Paths(tmp_path)
    p.sites.mkdir(parents=True)
    (p.sites / "copilot-m365.yaml").write_text("url: https://copilot.microsoft.com\n", encoding="utf-8")
    with pytest.raises(E.UsageError):        # 個人版のホストには向けられない
        load_profile("copilot-m365", p)
    (p.sites / "copilot-m365.yaml").write_text("url: https://m365.cloud.microsoft/chat\n", encoding="utf-8")
    assert load_profile("copilot-m365", p)["url"] == "https://m365.cloud.microsoft/chat"   # 組織版のホストなら変えられる
    assert load_profile("copilot-consumer", p)["url"].startswith("https://copilot.microsoft.com")
