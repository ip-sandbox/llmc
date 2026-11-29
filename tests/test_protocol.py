"""書式 llmc/1（解析、パス、文字コード、文字の戻し、書き込み）。中身はすべて架空。"""
from __future__ import annotations

import pytest

from llmc.browser.markdown import Segment
from llmc.protocol import chars, paths, textfile, writer
from llmc.protocol.parse import parse

TID = "K7Q2MX"


def T(s):
    return Segment("text", s)


def C(s):
    return Segment("code", s)


def ok_answer(body="workers: 8", path="config/app.yaml", base="new"):
    return [C(f'LLMC-PLAN id={TID} write="{path}"'),
            C(f'LLMC-FILE id={TID} path="{path}" base={base}\n{body}\nLLMC-END id={TID} path="{path}"'),
            T("## 変更点\n- 架空の変更"),
            C(f"LLMC-DONE v=1 id={TID} rev=abc123")]


# ---- 解析（6 章） ----

def test_complete():
    p = parse(ok_answer(), TID, rev="abc123")
    assert p.kind == "complete", p.errors
    assert p.files[0].path == "config/app.yaml" and p.files[0].lines == ["workers: 8"]


def test_no_protocol_and_empty():
    assert parse([T("ふつうの回答")], TID).kind == "no_protocol"
    assert parse([C(f"LLMC-DONE v=1 id={TID}")], TID).kind == "empty"


def test_truncated_without_end_or_done():
    segs = ok_answer()[:2]
    assert parse(segs, TID).kind == "truncated"
    segs = [C(f'LLMC-PLAN id={TID} write="a.txt"'), C(f'LLMC-FILE id={TID} path="a.txt" base=new\nx')]
    p = parse(segs, TID)
    assert p.kind == "truncated" and p.unfinished


def test_file_outside_code_is_rendered_directive():
    segs = [C(f'LLMC-PLAN id={TID} write="a.txt"'), T(f'LLMC-FILE id={TID} path="a.txt" base=new\nx\nLLMC-END id={TID} path="a.txt"'),
            C(f"LLMC-DONE v=1 id={TID}")]
    p = parse(segs, TID)
    assert p.kind == "invalid" and "E_RENDERED_DIRECTIVE" in p.error_codes()


def test_id_mismatch_and_multiple_done():
    segs = ok_answer()
    segs[0] = C('LLMC-PLAN id=<ID> write="config/app.yaml"')
    assert "E_ID_MISMATCH" in parse(segs, TID).error_codes()
    segs = ok_answer() + [C(f"LLMC-DONE v=1 id={TID}")]
    assert "E_MULTIPLE_DONE" in parse(segs, TID).error_codes()


def test_plan_mismatch_and_no_plan():
    segs = ok_answer()
    segs[0] = C(f'LLMC-PLAN id={TID} write="other.yaml"')
    p = parse(segs, TID)
    assert p.kind == "invalid" and "E_PLAN_MISMATCH" in p.error_codes()
    p = parse(ok_answer()[1:], TID)
    assert "E_NO_PLAN" in p.error_codes()


def test_plan_in_text_is_warning():
    segs = ok_answer()
    segs[0] = T(f'`LLMC-PLAN id={TID} write="config/app.yaml"`')
    p = parse(segs, TID)
    assert p.kind == "complete" and any(w.code == "W_PLAN_IN_TEXT" for w in p.warnings)


def test_nested_fences_and_foreign_end_are_content():
    body = "```\ninner\n```\nLLMC-END id=ZZZZZZ path=\"x\"\nLLMC-FILE is text"
    p = parse(ok_answer(body=body), TID)
    assert p.kind == "complete"
    assert p.files[0].lines == body.split("\n")


def test_elided_line_is_error():
    p = parse(ok_answer(body="a: 1\n...\nz: 9"), TID)
    assert p.kind == "invalid" and "E_ELIDED" in p.error_codes()


def test_delete_in_file_accepted_only_when_planned():
    segs = [C(f'LLMC-PLAN id={TID} delete="old.txt"'),
            C(f'LLMC-FILE id={TID} path="old.txt" base=new\nLLMC-DELETE id={TID} path="old.txt"\nLLMC-END id={TID} path="old.txt"'),
            C(f"LLMC-DONE v=1 id={TID}")]
    p = parse(segs, TID)
    assert p.kind == "complete" and p.deletes == ["old.txt"]


def test_split_block_is_truncated():
    segs = [C(f'LLMC-PLAN id={TID} write="a.txt"'), C(f'LLMC-FILE id={TID} path="a.txt" base=new\nx'),
            C(f'y\nLLMC-END id={TID} path="a.txt"'), C(f"LLMC-DONE v=1 id={TID}")]
    p = parse(segs, TID)
    assert p.kind == "truncated" and "E_SPLIT_BLOCK" in p.error_codes()


# ---- パス（8 章） ----

@pytest.mark.parametrize("p", ["", "src/", "C:\\x", "C:x", "/x", "\\\\srv\\x", "src/../x", "a.py:hidden", "tests./x",
                               "nul.txt", "COM1", "TESTS~1/a", "a|b"])
def test_invalid_paths(p):
    assert paths.check_path(p) is not None


@pytest.mark.parametrize("pat,yes,no", [
    ("config/app.yaml", "config/app.yaml", "sub/config/app.yaml"),
    ("*.yaml", "a.yaml", "config/a.yaml"),
    ("config/*.yaml", "config/a.yaml", "config/x/a.yaml"),
    ("config/**/*.yaml", "config/x/y/a.yaml", "a.yaml"),
    ("**/conftest.py", "tests/conftest.py", "tests/conftest.pyc"),
    ("tests/", "tests/a/b.py", "tests"),
])
def test_patterns(pat, yes, no):
    assert paths.matches(yes, [pat]) and not paths.matches(no, [pat])


def test_allow_write_order():
    assert paths.allow_write("src/a.py", ["src/"]).ok
    assert paths.allow_write("SRC\\A.PY", ["src/"]).ok              # 大文字小文字と \ の違いを許す
    assert paths.allow_write(".git/config", ["**"]).code == "E_PATH_DENIED"
    assert paths.allow_write("app/.env", ["app/"]).code == "E_PATH_DENIED"
    assert paths.allow_write("tests/t.py", ["**"], protect=["tests/"]).code == "E_PROTECTED"
    assert paths.allow_write("other.py", ["src/"]).code == "E_PATH_DENIED"


def test_real_target_rejects_readonly(tmp_path):
    import os
    import stat
    f = tmp_path / "ro.txt"
    f.write_text("x")
    os.chmod(f, stat.S_IREAD)
    try:
        with pytest.raises(ValueError):
            paths.real_target(tmp_path, "ro.txt")
    finally:
        os.chmod(f, stat.S_IWRITE | stat.S_IREAD)
    assert paths.real_target(tmp_path, "new/dir/x.txt") == tmp_path.resolve() / "new" / "dir" / "x.txt"


# ---- 文字コードと改行（9 章） ----

def test_detect_and_render_keep_format():
    for b, enc, nl in [(b"a\r\nb\r\n", "ascii", "\r\n"), ("あ\nい".encode("utf-8"), "utf-8", "\n"),
                       ("あ\r\n".encode("cp932"), "cp932", "\r\n"), (b"\xef\xbb\xbfx\n", "utf-8-sig", "\n")]:
        info = textfile.detect(b, "f.txt")
        assert (info.encoding, info.newline) == (enc, nl)
        out = textfile.render(info.text.rstrip("\n").split("\n"), "f.txt", info)
        assert out == b
    assert textfile.detect(b"\x00\x01", "x.dat").kind == "binary"
    assert textfile.detect(b"\xff\xfeA\x00", "x.txt").encoding == "utf-16-le"


def test_render_new_file_defaults_and_ascii_upgrade():
    assert textfile.render(["Write-Output 'あ'"], "a.ps1", None).startswith(b"\xef\xbb\xbf")
    assert textfile.render(["echo"], "a.bat", None) == b"echo\r\n"
    info = textfile.detect(b"x = 1\n", "a.ps1")
    assert textfile.render(["x = 'あ'"], "a.ps1", info).startswith(b"\xef\xbb\xbf")  # ASCII の .ps1 に日本語
    info = textfile.detect("あ\n".encode("cp932"), "a.txt")
    with pytest.raises(textfile.EncodeError):
        textfile.render(["\u2603\ufe0f"], "a.txt", info)


def test_final_newline_follows_original():
    info = textfile.detect(b"a\nb", "f.txt")
    assert textfile.render(["a", "c"], "f.txt", info) == b"a\nc"


# ---- 文字の代わりの記号と戻し（9.6・9.7） ----

def test_chars_roundtrip():
    src = "$r = [math]::Round($x)\nurl https://example.invalid/x\nA\u00a0B\nx &lt; y\n"
    enc = chars.encode(src)
    assert "[math]⟦U+003A⟧:Round" in enc and "https⟦U+003A⟧//" in enc and "⟦U+00A0⟧" in enc and "⟦U+0026⟧lt;" in enc
    # AI が新しく書いた < が &lt; で返った場合も、書き写した ⟦U+0026⟧lt; も正しく戻る
    lines, w = chars.restore_lines((enc + "if (a &lt; b)").split("\n"), None)
    assert "\n".join(lines) == src + "if (a < b)"
    with pytest.raises(chars.PlaceholderInSource):
        chars.encode("x ⟦U+0041⟧")


def test_filler_restore():
    lines, w = chars.restore_lines(["a", " ", "b", "  "], " ")
    assert lines == ["a", "", "b", "  "]


# ---- 書き込み（10 章） ----

def test_apply_and_undo(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_bytes(b"old\n")
    run = tmp_path / "run"
    jdir = tmp_path / "journal"
    changes = [writer.Change("a.txt", ws / "a.txt", b"new\n", orig=b"old\n", existed=True),
               writer.Change("d/b.txt", ws / "d" / "b.txt", b"created\n")]
    j = writer.apply(changes, journal_dir=jdir, run_dir=run, run_id="R1", workspace=ws)
    assert j.state == "done" and (ws / "a.txt").read_bytes() == b"new\n" and (ws / "d/b.txt").exists()
    last = writer.last_done(jdir)
    writer.undo(last, journal_dir=jdir)
    assert (ws / "a.txt").read_bytes() == b"old\n" and not (ws / "d").exists()


def test_apply_rolls_back_on_failure(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_bytes(b"old\n")
    calls = {"n": 0}
    real = writer._create_new

    def boom(target, data):
        calls["n"] += 1
        raise PermissionError("架空の失敗")
    monkeypatch.setattr(writer, "_create_new", boom)
    monkeypatch.setattr(writer.time, "sleep", lambda s: None)
    changes = [writer.Change("a.txt", ws / "a.txt", b"new\n", orig=b"old\n", existed=True),
               writer.Change("b.txt", ws / "b.txt", b"x\n")]
    with pytest.raises(writer.WriteFailed):
        writer.apply(changes, journal_dir=tmp_path / "j", run_dir=tmp_path / "run", run_id="R2", workspace=ws)
    monkeypatch.setattr(writer, "_create_new", real)
    assert (ws / "a.txt").read_bytes() == b"old\n" and not (ws / "b.txt").exists()


def _writing_journal(tmp_path, cur: bytes | None, existed=True):
    ws = tmp_path / "ws"
    ws.mkdir()
    if cur is not None:
        (ws / "a.txt").write_bytes(cur)
    run = tmp_path / "run"
    (run / "snapshot").mkdir(parents=True)
    (run / "written").mkdir(parents=True)
    (run / "snapshot" / "0.bin").write_bytes(b"old\n")
    (run / "written" / "0.bin").write_bytes(b"llmc wrote\n")
    j = writer.Journal(tmp_path / "j", run, "R3", ws)
    item = {"n": 0, "rel": "a.txt", "target": str(ws / "a.txt"), "existed": existed, "op": "write", "done": False,
            "written": "0.bin", "made_dirs": []}
    if existed:
        item["snapshot"] = "0.bin"
    j.items = [item]
    j.state = "writing"
    j.save()
    return ws


def test_recover_restores_what_llmc_wrote(tmp_path):
    ws = _writing_journal(tmp_path, b"llmc wrote\n")
    assert writer.recover(tmp_path / "j", err=lambda m: None) == 1
    assert (ws / "a.txt").read_bytes() == b"old\n"
    assert writer.Journal.load(tmp_path / "j" / "R3.json").state == "rolled_back"


def test_recover_does_not_touch_files_changed_since(tmp_path):
    """強制終了の後に利用者が直したファイルは、古いスナップショットで上書きしない。"""
    ws = _writing_journal(tmp_path, b"user edited\n")
    msgs = []
    writer.recover(tmp_path / "j", err=msgs.append)
    assert (ws / "a.txt").read_bytes() == b"user edited\n"
    assert writer.Journal.load(tmp_path / "j" / "R3.json").state == "rollback_failed" and "a.txt" in msgs[0]


def test_recover_does_not_delete_file_made_by_others(tmp_path):
    """まだ作っていない新しいファイルの場所に、別のプロセスが作ったファイルを消さない。"""
    ws = _writing_journal(tmp_path, b"USER DATA\n", existed=False)
    writer.recover(tmp_path / "j", err=lambda m: None)
    assert (ws / "a.txt").read_bytes() == b"USER DATA\n"


def test_rollback_keeps_user_file_on_exists_race(tmp_path, monkeypatch):
    """新しいファイルを作る直前に利用者が同じ名前で作っていたら、書き込みは失敗し、利用者のファイルは残る。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    real = writer._write_tmp

    def racing(target, data):
        tmp = real(target, data)
        target.write_bytes(b"USER DATA\n")
        return tmp
    monkeypatch.setattr(writer, "_write_tmp", racing)
    with pytest.raises(writer.WriteFailed):
        writer.apply([writer.Change("a.txt", ws / "a.txt", b"llmc\n")], journal_dir=tmp_path / "j", run_dir=tmp_path / "r",
                     run_id="R5", workspace=ws)
    assert (ws / "a.txt").read_bytes() == b"USER DATA\n"
    assert [p.name for p in ws.iterdir()] == ["a.txt"]   # 一時ファイルが残らない


def test_new_dirs_are_removed_by_undo_even_after_retry(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    real = writer._create_new
    calls = {"n": 0}

    def flaky(target, data):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError("架空の一時的な失敗")
        return real(target, data)
    monkeypatch.setattr(writer, "_create_new", flaky)
    monkeypatch.setattr(writer.time, "sleep", lambda s: None)
    j = writer.apply([writer.Change("a/b/c.txt", ws / "a" / "b" / "c.txt", b"x\n")], journal_dir=tmp_path / "j",
                     run_dir=tmp_path / "r", run_id="R6", workspace=ws)
    writer.undo(j, journal_dir=tmp_path / "j")
    assert list(ws.iterdir()) == []


def test_undo_with_missing_snapshot_changes_nothing(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_bytes(b"old-a\n")
    (ws / "b.txt").write_bytes(b"old-b\n")
    j = writer.apply([writer.Change("a.txt", ws / "a.txt", b"new-a\n", existed=True),
                      writer.Change("b.txt", ws / "b.txt", b"new-b\n", existed=True)],
                     journal_dir=tmp_path / "j", run_dir=tmp_path / "r", run_id="R7", workspace=ws)
    (tmp_path / "r" / "snapshot" / "0.bin").unlink()
    with pytest.raises(writer.WriteFailed):
        writer.undo(j, journal_dir=tmp_path / "j")
    assert (ws / "a.txt").read_bytes() == b"new-a\n" and (ws / "b.txt").read_bytes() == b"new-b\n"


def test_unsupported_version_is_invalid():
    segs = ok_answer()
    segs[-1] = C(f"LLMC-DONE v=2 id={TID}")
    assert parse(segs, TID).kind == "invalid"


def test_python_stub_ellipsis_is_not_elision():
    p = parse(ok_answer(body="class P(Protocol):\n    def f(self): ...\n    ...", path="a.py"), TID)
    assert p.kind == "complete", [e.code for e in p.errors]


def test_empty_file_renders_empty():
    assert textfile.render([""], "a.txt", None) == b""


def test_xml_and_svg_validate():
    from llmc.protocol import validate
    assert validate.check("<r><a>1</a></r>", ".xml") is None
    assert validate.check('<svg xmlns="http://www.w3.org/2000/svg"/>', ".svg") is None
    assert validate.check("<r><a></r>", ".xml") is not None


def test_undo_refuses_if_changed_after(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    j = writer.apply([writer.Change("n.txt", ws / "n.txt", b"v1\n")], journal_dir=tmp_path / "j", run_dir=tmp_path / "r",
                     run_id="R4", workspace=ws)
    (ws / "n.txt").write_bytes(b"edited by user\n")
    with pytest.raises(writer.WriteFailed):
        writer.undo(j, journal_dir=tmp_path / "j")
    assert (ws / "n.txt").read_bytes() == b"edited by user\n"
