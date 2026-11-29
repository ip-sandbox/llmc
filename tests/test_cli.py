"""ブラウザを使わない部分（入出力、送る本文、ロック、終了コード、秘密のファイル）。値はすべて架空。"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from llmc import errors as E
from llmc.cli.ask import build_prompt, decode_file, extract_code, unmask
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


def test_extract_code():
    html = "<p>a</p><pre><code>print(1)<br>x &lt; 2</code></pre>"
    assert extract_code(html, "") == "print(1)\nx < 2"
    assert extract_code(None, "a\n```py\nprint(2)\n```\n") == "print(2)"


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
