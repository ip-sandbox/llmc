"""変換の方式 A（llmc convert・llmc ask -o）。中身はすべて架空。"""
from __future__ import annotations

import json
import types

import pytest

from llmc import errors as E
from llmc.browser.markdown import Segment, segments
from llmc.cli import convert as CV
from llmc.cli.ask import Item
from llmc.protocol import rules
from llmc.protocol.parse import parse
from llmc.security import masking as M

TID = "K7Q2MX"


def masker():
    return M.Masker(M.builtin_rules(env={}))


def answer(body, path="output.json", tid=TID, base="new"):
    return [Segment("code", f'LLMC-PLAN id={tid} write="{path}"'),
            Segment("code", f'LLMC-FILE id={tid} path="{path}" base={base}\n{body}\nLLMC-END id={tid} path="{path}"'),
            Segment("text", "架空の説明"), Segment("code", f"LLMC-DONE v=1 id={tid}")]


def test_prompt_has_rules_header_and_encoded_context():
    m = masker()
    it = Item(name="input1.yaml", text="url: https://example.invalid/x\npassword: Kz9-fictional\n", raw=b"x", source="file:conf.yaml")
    p, sent = CV.build_convert_prompt("JSON にして", [it], m, "output.json", TID)
    assert p.startswith(rules.header(TID)) and p.rstrip().endswith(rules.header(TID))
    assert "LLMC-FILE id=<ID>" in p                     # 規則の見本（完成形の指示行は書かない）
    assert "LLMC-DONE v=1 id=" + TID not in p
    assert "Kz9-fictional" not in p and "https⟦U+003A⟧//" in p
    assert "conf.yaml" not in p and 'path="input1.yaml"' in p


def test_accept_restores_masks_from_inputs_only():
    m = masker()
    m.collect("password: Kz9-fictional", "file:conf.yaml")
    m.collect("token: Req-only-secret", "request")
    tok_in = m.table.by_value["Kz9-fictional"].token
    tok_req = m.table.by_value["Req-only-secret"].token
    prop = parse(answer(f'{{"pw": "{tok_in}"}}'), TID)
    text = CV._accept(prop, "output.json", None, m, {"file:conf.yaml"}, ".json", 14000)
    assert json.loads(text) == {"pw": "Kz9-fictional"}
    prop = parse(answer(f'{{"pw": "{tok_req}"}}'), TID)
    with pytest.raises(CV._Retry) as ei:
        CV._accept(prop, "output.json", None, m, {"file:conf.yaml"}, ".json", 14000)
    assert ei.value.code == "E_MASK_MOVED"


@pytest.mark.parametrize("segs,code", [
    ([Segment("text", "ふつうの回答")], "E_NO_PROTOCOL"),
    (answer("{bad json"), "E_INVALID_OUTPUT"),
    (answer('{"a": 1}', path="other.json"), "E_PATH_DENIED"),
    (answer('{"a": 1}', base="1a2b3c4d"), "E_STALE_BASE"),
    (answer('{"a": 1}\n...\n'), "E_ELIDED"),
    (answer('{"a": "LLMC-MASK-0001"}'), "E_MASK_MALFORMED"),
    (answer('{"a": 1}')[:2], "E_NO_DONE"),
])
def test_accept_rejections(segs, code):
    with pytest.raises(CV._Retry) as ei:
        CV._accept(parse(segs, TID), "output.json", None, masker(), set(), ".json", 14000)
    assert ei.value.code == code


def test_accept_restores_filler_and_entities():
    body = '{\n "a": "x &lt; y"\n \n}'
    text = CV._accept(parse(answer(body), TID), "output.json", " ", masker(), set(), ".json", 14000)
    assert text == '{\n "a": "x < y"\n\n}'


def _args(**kw):
    d = dict(force=False, encoding=None, newline=None, non_interactive=True)
    d.update(kw)
    return types.SimpleNamespace(**d)


def test_save_and_undo(tmp_path, monkeypatch):
    from llmc.config import Config
    from llmc.paths import Paths
    from llmc.protocol import writer
    cfg = Config.load(Paths(tmp_path / "home"))
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "out.json"
    res = types.SimpleNamespace(conversation_url=None)
    run_dir = cfg.paths.run_dir("convert", "R1")
    r = CV._save(_args(), cfg, "R1", run_dir, ws, "out.json", target, '{"a": 1}', None, 1, res)
    assert r["changed"] and target.read_bytes() == b'{"a": 1}\n'
    j = writer.last_done(cfg.paths.journal)
    writer.undo(j)
    assert not target.exists()


def test_output_exists_is_refused_before_sending(tmp_path, monkeypatch):
    from llmc.config import Config
    from llmc.paths import Paths
    (tmp_path / "out.json").write_text("{}")
    cfg = Config.load(Paths(tmp_path / "home"))
    args = types.SimpleNamespace(output=str(tmp_path / "out.json"), force=False, method="text", site=None,
                                 input=None, request="x", wait_busy=0)
    with pytest.raises(E.Exists):
        CV.run_convert(args, cfg, lambda *a, **k: None, "R2", None)


def test_binary_output_is_refused(tmp_path):
    from llmc.config import Config
    from llmc.paths import Paths
    cfg = Config.load(Paths(tmp_path / "home"))
    args = types.SimpleNamespace(output=str(tmp_path / "a.xlsx"), force=False, method="text", site=None,
                                 input=None, request="x", wait_busy=0)
    with pytest.raises(E.UsageError):
        CV.run_convert(args, cfg, lambda *a, **k: None, "R3", None)


# ---- 架空のチャットの画面で、コピーの HTML → 区分 → 解析 ----

def test_fake_page_llmc_roundtrip(request):
    pw_mod = pytest.importorskip("playwright.sync_api")
    from tests import test_driver as TD
    pw = pw_mod.sync_playwright().start()
    try:
        try:
            b = pw.chromium.launch(channel="msedge", headless=True)
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"Edge を起動できない: {e}")
        d = TD.make(b, "llmc")
        d.open()
        d.new_chat()
        tid = "LMC7Q2"
        m = masker()
        m.collect("token: Kz9-fictional-tk", "file:in.yaml")
        filler = d.put(f"{rules.header(tid)}\n\n依頼\n\n{rules.header(tid)}")
        d.send(tid)
        res = d.wait(tid)
        prop = parse(segments(res.html or ""), tid)
        assert prop.kind == "complete", [e.code for e in prop.errors]
        text = CV._accept(prop, "output.json", filler, m, {"file:in.yaml"}, ".json", 14000)
        assert json.loads(text) == {"name": "架空", "token": "Kz9-fictional-tk"}
        b.close()
    finally:
        pw.stop()
