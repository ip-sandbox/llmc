"""ドライバを、架空のチャットの画面（tests/fixtures/fake_copilot.html）で確かめる。実物の Copilot には送らない。"""
from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml

from llmc import errors as E
from llmc.browser.driver import Driver
from llmc.browser.edge import CLIP_HOOK

FIX = Path(__file__).parent / "fixtures" / "fake_copilot.html"
BASE = yaml.safe_load((Path(__file__).parents[1] / "src/llmc/sites/copilot-m365.yaml").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def browser():
    pw_mod = pytest.importorskip("playwright.sync_api")
    pw = pw_mod.sync_playwright().start()
    try:
        b = pw.chromium.launch(channel="msedge", headless=True)
    except Exception as e:  # noqa: BLE001
        pw.stop()
        pytest.skip(f"Edge を起動できない: {e}")
    yield b
    b.close()
    pw.stop()


def make(browser, mode: str) -> Driver:
    ctx = browser.new_context()
    ctx.add_init_script(CLIP_HOOK)
    page = ctx.new_page()
    prof = copy.deepcopy(BASE)
    prof["url"] = FIX.as_uri() + f"?mode={mode}"
    prof["completion"].update({"stable_s": 1, "stable_no_done_s": 2, "first_token_s": 10, "total_s": 30})
    prof["login"]["wait_ready_s"] = 5
    return Driver(ctx, page, prof)


def roundtrip(d: Driver, text="架空の質問\n\n2 行目（空行の後）", tid="T3ST9Q"):
    d.open()
    d.new_chat()
    d.put(text + f"\n（llmc のターン ID: {tid}）")
    d.send(tid)
    return d.wait(tid)


def test_normal_copy(browser):
    r = roundtrip(make(browser, "normal"))
    assert r.extract_method == "copy_html"
    assert "架空の回答です。" in r.text and "以上。" in r.text
    assert "```\nprint(1)\n```" in r.text      # コピーの HTML の <pre> からフェンスを作る
    assert r.code_blocks == ["print(1)"]
    assert r.complete and not r.cancelled


def test_words_in_chat_are_not_errors(browser):
    """質問と回答の本文に、エラーや上限の語があっても、エラーにしない（会話の欄が aria-live でも）。"""
    r = roundtrip(make(browser, "bodyerror"), text="ログに「要求を完了できませんでした」と rate limit の語がある")
    assert r.complete and r.extract_method == "copy_html"  # RateLimited・GenerationFailed にならずに取れた


def test_no_copy_button_falls_back_to_dom(browser):
    r = roundtrip(make(browser, "nocopy"))
    assert r.extract_method == "dom"
    assert "架空の回答です。" in r.text
    assert any(w["code"] == "W_NO_COPY_BUTTON" for w in r.warnings)


def test_signin_button_is_pressed(browser):
    d = make(browser, "signin")
    info = d.open()
    assert info["relogin"] is True
    assert d.state() == "logged_in"


def test_cancel_returns_partial(browser):
    d = make(browser, "slow")
    d.open()
    d.new_chat()
    tid = "C4NC3L"
    d.put(f"長い架空の回答を（llmc のターン ID: {tid}）")
    d.send(tid)
    d.page.wait_for_timeout(1500)

    class Keys:
        def pressed(self):
            return True
    d.keys = Keys()
    r = d.wait(tid)
    assert r.cancelled and not r.complete
    assert r.extract_method == "dom" and r.text.strip()


def test_rate_limit_notice(browser):
    d = make(browser, "ratelimit")
    d.open()
    d.new_chat()
    d.put("架空（llmc のターン ID: R4T3LM）")
    d.send("R4T3LM")
    with pytest.raises(E.RateLimited):
        d.wait("R4T3LM")


def test_put_rejects_nonempty_box(browser):
    d = make(browser, "normal")
    d.open()
    d.new_chat()
    d.page.evaluate("document.getElementById('box').textContent = '利用者の入力'")
    with pytest.raises(E.InputBusy):
        d.put("架空")


def test_closed_page_is_browser_crashed(browser):
    d = make(browser, "slow")
    d.open()
    d.new_chat()
    d.put("架空（llmc のターン ID: CL0S3D）")
    d.send("CL0S3D")
    d.page.close()
    with pytest.raises(E.BrowserCrashed):
        d.wait("CL0S3D")


def test_language_fence_falls_back_to_dom(browser):
    """言語名つきのフェンスでコピーの HTML が崩れても、画面の <pre> からコードブロックを取る（PoC-3）。"""
    r = roundtrip(make(browser, "langfence"))
    assert r.code_blocks == ["print(1)\nprint(2)"]
    assert any(w["code"] == "W_LANG_FENCE" for w in r.warnings)
    assert "```\nprint(1)\nprint(2)\n```" in r.text
