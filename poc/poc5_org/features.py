"""PoC-5: 組織版の機能（plan 5.6 の 7）。組織版の自動の方式（最小化した画面ありの Edge）で確かめる。

サブコマンド（送る内容はすべて架空。レポートには社内の情報（ホスト名、会話の題名、エージェントの名前）を書かない）
  probe       送信しない。(b) 「職場 / Web」の表示、添付の入口、エージェントの入口を、決まった文言に一致する
              ラベルだけ記録する
  limit-snap  送信しない。(a) 利用の上限に達したときに実行し、画面の通知の文言と入力欄の状態を記録する
  stop        送信 1 回。(c) 長い回答を途中で停止ボタンで止め、その後のコピーの形を記録する
  mask        送信 1 回。(f) マスクの文字列 @@LLMC-MASK-0001@@ がそのまま書き返されるか
  attach      送信 1 回。(d) 架空の CSV（1,000 行、先頭・中ほど・末尾に合言葉）を添付し、AI が全文を読むか
              ※ 添付したファイルは利用者の OneDrive にコピーされることがある（架空のデータだけを使う）
  file        送信 1 回。(d) テキストのファイル（既定 .json。--file-ext で csv・yaml・txt）を作らせ、ダウンロードのリンクの形を記録し、押さずにページの中の fetch で取り出す。
              続けて、回答の後ろの「その他のアクション」（…）の「ダウンロードする」を押して受け取り、中身を確かめる
              --click を付けたときだけ、リンクを押してダウンロードを受け取る（blob: で Edge が落ちた報告があるため既定では押さない）

使い方（組織の PC）:
  .\\.venv\\Scripts\\python.exe poc5_org\\features.py probe --url $env:POC_URL
  .\\.venv\\Scripts\\python.exe poc5_org\\features.py stop --url $env:POC_URL
結果: out\\poc5-<サブコマンド>-report.md（生データは out\\poc5\\）
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for p in (ROOT, ROOT / "poc6_io", ROOT / "poc3_auto", ROOT / "poc2_page", ROOT / "poc1_login", ROOT / "manual"):
    sys.path.insert(0, str(p))
from common.report import OUT_DIR, Report  # noqa: E402

OUT = OUT_DIR / "poc5"
STOP_BTN = "button[aria-label*='停止'], button[aria-label*='Stop'], button[aria-label*='stop']"

# 決まった文言に一致するラベルだけを返す（それ以外の画面の文字は持ち出さない）
PROBE_JS = r"""() => {
  const vis = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
                     return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const label = e => (e.getAttribute('aria-label') || e.getAttribute('title') || e.innerText || '').trim().replace(/\s+/g, ' ');
  const inSide = e => !!e.closest('nav, aside, [role=navigation], [role=complementary]');
  const clickable = Array.from(document.querySelectorAll('button, [role=tab], [role=radio], [role=switch], [role=menuitem], [role=option], a[href]'));
  const MODE = /^(職場|仕事|Work|Web)$|職場|Work\b|\bWeb\b/i;
  const mode = clickable.filter(e => MODE.test(label(e)) && label(e).length <= 30 && !inSide(e)).map(e => ({
      label: label(e).slice(0, 30), tag: e.tagName.toLowerCase(), role: e.getAttribute('role'), visible: vis(e),
      pressed: e.getAttribute('aria-pressed'), selected: e.getAttribute('aria-selected'), checked: e.getAttribute('aria-checked')}));
  const ATT = /添付|アップロード|ファイル|画像|Attach|Upload|File|Add content|コンテンツの追加|追加|\+/i;
  const attach = clickable.filter(e => ATT.test(label(e)) && label(e).length <= 40 && !inSide(e)).map(e => ({label: label(e).slice(0, 40), visible: vis(e)}));
  const inputs = Array.from(document.querySelectorAll('input[type=file]')).map(e => ({accept: (e.getAttribute('accept') || '').slice(0, 200), multiple: e.multiple}));
  const AG = /エージェント|Agent/i;
  const agents = clickable.filter(e => AG.test(label(e)));
  const CREATE = /エージェントを作成|エージェントの作成|新しいエージェント|Create (an )?agent|New agent/i;
  return {mode, attach, file_inputs: inputs, agent_entries: agents.length, agent_create: agents.some(e => CREATE.test(label(e)))};
}"""

# 通知らしい要素の文字（会話の本文と一覧は除く）。利用の上限の表示の文言を集める
NOTICE_JS = r"""() => {
  const sel = '[role=alert], [role=status], [aria-live], [class*=banner i], [class*=notice i], [class*=error i], [class*=MessageBar i], [class*=toast i]';
  const skip = e => e.closest('nav, aside, [role=navigation], [role=complementary], [data-testid=chatQuestion]');
  const out = [];
  for (const e of document.querySelectorAll(sel)) {
    if (skip(e)) continue;
    const t = (e.innerText || '').trim().replace(/\s+/g, ' ');
    if (t && t.length <= 300 && !out.includes(t)) out.push(t);
  }
  const box = document.querySelector('span[role=textbox][contenteditable]');
  return {notices: out.slice(0, 10), input_exists: !!box, input_editable: box ? box.getAttribute('contenteditable') : null,
          input_disabled: box ? box.getAttribute('aria-disabled') : null};
}"""

# 最後の利用者のメッセージより後ろのリンク（ホスト名は記録せず、形だけ）
LINKS_JS = r"""() => {
  const qs = Array.from(document.querySelectorAll('[data-testid=chatQuestion]'));
  const q = qs[qs.length - 1];
  const after = el => !q || (q.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING);
  const kind = h => /^blob:/.test(h) ? 'blob' : /^data:/.test(h) ? 'data' : /sharepoint|onedrive|1drv/i.test(h) ? 'sharepoint' :
                    /^https?:/.test(h) ? (new URL(h).origin === location.origin ? 'same_origin' : 'other_https') : 'other';
  const links = Array.from(document.querySelectorAll('a[href]')).filter(after).filter(a => !a.closest('nav, aside'));
  links.forEach((a, i) => a.setAttribute('data-llmc-link', String(i)));
  const btns = Array.from(document.querySelectorAll('button')).filter(after)
    .filter(b => /ダウンロード|Download|開く|Open|保存|Save/i.test(b.getAttribute('aria-label') || b.innerText || ''));
  return {links: links.map((a, i) => ({i, kind: kind(a.href), download_attr: a.hasAttribute('download'),
                                       ext: ((a.getAttribute('download') || a.innerText || '').match(/\.([a-z0-9]{2,5})\s*$/i) || [])[1] || null,
                                       target: a.getAttribute('target')})),
          dl_buttons: btns.map(b => (b.getAttribute('aria-label') || b.innerText || '').trim().slice(0, 30))};
}"""

FETCH_JS = r"""async (i) => {
  const a = document.querySelector(`a[data-llmc-link="${i}"]`);
  if (!a) return {error: 'no link'};
  try {
    const r = await fetch(a.href, {credentials: 'include'});
    const b = new Uint8Array(await r.arrayBuffer());
    let s = ''; for (let k = 0; k < b.length; k += 0x8000) s += String.fromCharCode.apply(null, b.subarray(k, k + 0x8000));
    return {status: r.status, type: (r.headers.get('content-type') || '').slice(0, 80), size: b.length, b64: btoa(s)};
  } catch (e) { return {error: String(e).slice(0, 120)}; }
}"""


def open_sender(a):
    from common6 import AutoSender
    return AutoSender(a.url, a.variant, timeout=a.timeout)


def tid_line(tid: str) -> str:
    return f"このターンの ID: {tid}（架空の確認です）\n"


def finish(sender, rep, tid: str) -> dict:
    """送信して回答を待ち、コピーを取る。共通の記録も行う。"""
    w = sender.drv.send_and_wait(timeout=sender.timeout, tid=tid)
    if not w["ok"]:
        rep.add("回答", "待ち", "NG", {"事象": w.get("error")})
        return {}
    if w.get("no_copy_button"):
        r = sender.drv.tail(tid, full=True)
        return {"text": r.get("text") or "", "html": r.get("html") or "", "seconds": w["seconds"], "extract": "dom"}
    t, h = sender.drv.copy_last(tid=tid)
    return {"text": t or "", "html": h or "", "seconds": w["seconds"], "extract": "copy"}


def save(name: str, data: str | bytes) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    p = OUT / name
    if isinstance(data, bytes):
        p.write_bytes(data)
    else:
        p.write_text(data, encoding="utf-8")
    return p


# ---------------------------------------------------------------- 送信しないもの

def c_probe(a, rep):
    s = open_sender(a)
    try:
        r = s.page.evaluate(PROBE_JS)
        rep.add("(b) 職場 / Web", "表示", "INFO" if r["mode"] else "WARN", {"候補": r["mode"]} if r["mode"] else "一致する表示が無い")
        rep.add("(d) 添付", "入口", "INFO", {"ボタン": r["attach"][:8], "input[type=file]": r["file_inputs"]})
        rep.add("(e) エージェント", "入口", "INFO", {"一致した要素の数": r["agent_entries"], "作成の入口": r["agent_create"]})
        if a.open_menu:
            rep.add("(d) 添付", "メニューを開いた後", "INFO", open_attach_menu(s.page))
    finally:
        s.close()


# メニューの項目。名前は決まった文言に一致するものだけを返す（最近のファイルの名前などを持ち出さない）
MENU_JS = r"""() => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const label = e => (e.getAttribute('aria-label') || e.innerText || '').trim().replace(/\s+/g, ' ');
  const items = Array.from(document.querySelectorAll('[role=menuitem], [role=menuitemradio], [role=menuitemcheckbox], [role=option], button, [role=button]'))
    .filter(vis).filter(e => !e.closest('nav, aside, [role=navigation], [role=complementary], [data-testid=chatQuestion]'));
  const OK = /アップロード|このデバイス|デバイス|コンピューター|ファイル|画像|OneDrive|SharePoint|Upload|device|computer|File|Image|添付|Attach/i;
  // 役割の無い要素の文字も見る（葉の要素だけ）
  const leaves = Array.from(document.querySelectorAll('div, span, li, p')).filter(e => !e.children.length && vis(e))
    .filter(e => !e.closest('nav, aside, [role=navigation], [role=complementary], [data-testid=chatQuestion], main [data-testid*=message i]'));
  return {items: items.length,
          labels: Array.from(new Set(items.map(label).filter(t => t.length <= 40 && OK.test(t)))).slice(0, 12),
          text_labels: Array.from(new Set(leaves.map(label).filter(t => t.length <= 30 && /アップロード|Upload/i.test(t)))).slice(0, 6),
          file_inputs: document.querySelectorAll('input[type=file]').length};
}"""


def open_attach_menu(page) -> dict:
    """添付のボタン（「追加」など）を押してメニューを開き、項目を記録して閉じる。ファイルの選択の画面が開いたら、何も選ばずに閉じる。"""
    btn = attach_button(page)
    res = {}
    try:
        with page.expect_file_chooser(timeout=3000) as fc:
            btn.click(timeout=5000, force=True)
        res["chooser_on_button"] = True  # ボタンだけでファイルの選択になった
        fc.value  # 選ばずに捨てる
    except Exception:  # noqa: BLE001
        res["chooser_on_button"] = False
    page.wait_for_timeout(1200)
    res.update(page.evaluate(MENU_JS))
    if res.get("file_inputs", 0) == 0 and not res["chooser_on_button"]:
        # メニューの項目を押して、ファイルの選択の画面を受け取れるか（何も選ばない。OS のダイアログは開かない）
        item, role = find_upload_item(page)
        res["upload_item_role"] = role
        if item is not None:
            try:
                with page.expect_file_chooser(timeout=10000):
                    item.click(timeout=5000, force=True)
                res["chooser_on_item"] = True
            except Exception as e:  # noqa: BLE001
                res["chooser_on_item"] = False
                res["chooser_error"] = type(e).__name__
            res["file_inputs_after_item"] = page.locator("input[type=file]").count()
    page.keyboard.press("Escape")
    return res


def c_limit_snap(a, rep):
    s = open_sender(a)
    try:
        r = s.page.evaluate(NOTICE_JS)
        print("記録する通知の文言（社内の情報を含んでいたら、レポートを貼る前に消してください）:", file=sys.stderr)
        for t in r["notices"]:
            print("  - " + t, file=sys.stderr)
        rep.add("(a) 利用の上限", "画面の通知", "INFO", r)
    finally:
        s.close()


# ---------------------------------------------------------------- 送信するもの

def c_stop(a, rep):
    import roundtrip as R
    s = open_sender(a)
    try:
        tid = R.new_tid()
        s.drv.new_chat()
        s.drv.put(tid_line(tid) + "1 から 1500 までの数を、1 行に 1 つずつ、1 つのコードブロックで書いてください。省略しないでください。", "paste_text")
        s.page.locator(R.SEND_BTN).first.click(timeout=10000)
        t0 = time.time()
        res = {"stop_found": False}
        labels = lambda: s.page.evaluate(STOP_LABELS_JS)  # noqa: E731  名前に「停止」を含むボタンの名前（画面の部品の名前だけ）
        while time.time() - t0 < 180:
            s.drv.scroll_bottom()
            t = s.drv.tail(tid)
            if t.get("text_len", 0) > 400 and s.page.locator(STOP_BTN).count() > 0:
                res["len_at_stop"] = t["text_len"]
                res["sec_at_stop"] = round(time.time() - t0, 1)
                res["labels_before"] = labels()
                # 生成の停止らしい名前のボタンを優先する（読み上げの停止などと取り違えない）
                gen = s.page.locator("button[aria-label*='応答の停止'], button[aria-label*='生成を停止'], button[aria-label*='Stop generating'], "
                                     "button[aria-label*='Stop responding']")
                (gen.first if gen.count() > 0 else s.page.locator(STOP_BTN).first).click(timeout=5000, force=True)
                res["clicked"] = "生成の停止" if gen.count() > 0 else "最初の停止"
                res["stop_found"] = True
                break
            if t.get("text_len", 0) > 400 and not t.get("stop") and time.time() - t0 > 30:
                break  # 止める前に終わった、または停止ボタンが見つからない
            s.page.wait_for_timeout(300)
        # 止めた後、30 秒まで 5 秒ごとに記録する（コピーのボタンが遅れて出るか、回答が伸び続けるか）
        timeline = []
        for k in range(7):
            for _ in range(4):
                s.drv.scroll_bottom()
                s.page.wait_for_timeout(250)
            ar = s.page.evaluate(R.Driver.AFTER_JS, [R.COPY_BTN, tid])
            tl = s.drv.tail(tid)
            timeline.append({"s": 5 * k, "len": tl.get("text_len"), "copy": ar["n"] > 0, "stop": s.page.locator(STOP_BTN).count()})
            if k < 6:
                s.page.wait_for_timeout(4000)
        res["timeline"] = timeline
        res["labels_after"] = labels()
        after = s.page.evaluate(R.Driver.AFTER_JS, [R.COPY_BTN, tid])
        tail = s.drv.tail(tid, full=True)
        res.update({"stop_buttons_after": s.page.locator(STOP_BTN).count(), "copy_button": after["n"] > 0,
                    "dom_len": tail.get("text_len"), "dom_pres": tail.get("n_pre"),
                    "dom_code_like": bool(re.search(r"<(pre|code)[\s>]", tail.get("html") or "")),
                    "stopped_notice": bool(re.search(r"停止|中止|Stopped|stopped|キャンセル", tail.get("text") or ""))})
        if after["n"] > 0:
            t, h = s.drv.copy_last(tid=tid)
            t = t or ""
            nums = re.findall(r"^\s*(\d+)\s*$", t, re.M)
            res.update({"copy_len": len(t), "copy_html": bool(h), "copy_has_pre": "<pre" in (h or ""),
                        "copy_code_closed": t.count("```") % 2 == 0, "last_number": int(nums[-1]) if nums else None,
                        "copy_vs_dom": "同じくらい" if abs(len(t) - (tail.get("text_len") or 0)) < 200 else "違う"})
            save(f"stop-{tid}-copy.txt", t)
            save(f"stop-{tid}-copy.html", h or "")
        save(f"stop-{tid}-dom.html", tail.get("html") or "")
        ok = res["stop_found"] and res["copy_button"]
        rep.add("(c) 停止の後", "記録", "OK" if ok else "WARN", res)
    finally:
        s.close()


STOP_LABELS_JS = r"""() => Array.from(document.querySelectorAll('button')).map(b => b.getAttribute('aria-label') || '')
  .filter(t => /停止|Stop/i.test(t)).map(t => t.slice(0, 30))"""


MASKS = ["@@LLMC-MASK-0001@@", "@@LLMC-MASK-0002@@", "@@LLMC-MASK-0003@@", "@@LLMC-MASK-0004@@"]


def c_mask(a, rep):
    import roundtrip as R
    s = open_sender(a)
    try:
        tid = R.new_tid()
        # URL の形（://）は HTML になる（PoC-6 の E7）ので混ぜない。下線・引用符・行の途中に隣り合う形を入れる
        body = (f"host = {MASKS[0]}\nuser = {MASKS[1]}\nport = 5432\ndsn = server={MASKS[0]};db={MASKS[2]}\n"
                f"password = \"{MASKS[3]}\"\n# 注釈 {MASKS[1]}_backup\n")
        text = (tid_line(tid) + "次の架空の設定ファイルの port を 8080 に変え、ファイル全体を 1 つのコードブロックで出力してください。"
                "「@@LLMC-MASK-」で始まり「@@」で終わる文字列は伏せ字です。1 文字も変えずに書き写してください。"
                "最後に、新しい行 `replica = ` の後に host と同じ伏せ字を書いた行を足してください。\n\n" + body)
        s.drv.new_chat()
        s.drv.put(text, "paste_text")
        got = finish(s, rep, tid)
        if not got:
            return
        t = got["text"]
        counts = {m[-6:-2]: t.count(m) for m in MASKS}
        expect = {"0001": 3, "0002": 2, "0003": 1, "0004": 1}  # 書き写し 2+1+1+1+1、足した行 1
        broken = re.findall(r"@@?LLMC-?MASK[^@\s]{0,8}@?@?", t)
        broken = [x for x in broken if x not in MASKS]
        html_bold = bool(re.search(r"<(strong|em|b|i)>[^<]*LLMC", got["html"] or ""))
        ok = counts == expect and not broken
        rep.add("(f) マスクの文字列", "書き返し", "OK" if ok else "NG",
                {"数": counts, "期待": expect, "形の崩れ": broken[:5], "強調に変わった": html_bold, "port_8080": "port = 8080" in t,
                 "抽出": got["extract"], "秒": got["seconds"]})
        save(f"mask-{tid}.txt", t)
    finally:
        s.close()


ATTACH_BTN = re.compile(r"添付|アップロード|ファイル|Attach|Upload|Add content|コンテンツの追加|^追加$|^\+$", re.I)
ATTACH_SEL = "[data-testid=chat-input-attach-button]"  # 個人版の「追加」に付いていた印（組織版も同じ部品と見られる）


def attach_button(page):
    """添付のボタン。最小化したウィンドウでは、ボタンの動きが止まったと判定されずに click が時間切れになる（PoC-5）ので、
    呼び出し側で force=True で押す。"""
    page.wait_for_timeout(1500)  # 画面の描画が落ち着くのを待つ
    loc = page.locator(ATTACH_SEL)
    return loc.first if loc.count() > 0 else page.get_by_role("button", name=ATTACH_BTN).first


# 押す項目の候補。上から順に探す（組織版は「画像とファイルのアップロード」、個人版は「ファイルのアップロード」。PoC-5）
UPLOAD_ITEMS = [re.compile(r"アップロード|Upload", re.I), re.compile(r"このデバイス|デバイスから|コンピューター|this device|from device|computer", re.I),
                re.compile(r"ファイル|File", re.I)]


def find_upload_item(page):
    for rx in UPLOAD_ITEMS:
        for role in ("menuitem", "option", "button"):
            item = page.get_by_role(role, name=rx)
            if item.count() > 0:
                return item.first, role
    # 役割の無い要素で作られたメニュー（個人版の「ファイルのアップロード」は role で見つからなかった）
    for rx in UPLOAD_ITEMS[:1]:
        item = page.get_by_text(rx)
        for i in range(min(item.count(), 5)):
            if item.nth(i).is_visible():
                return item.nth(i), "text"
    return None, None


def attach_by_chooser(page, path: Path) -> str:
    """input[type=file] が最初から無い場合: 添付のボタンを押し、出たメニューの「アップロード」を押して、
    ファイルの選択の画面（file chooser）を Playwright で受け取る。OS のダイアログは開かない。"""
    btn = attach_button(page)
    try:
        with page.expect_file_chooser(timeout=5000) as fc:
            btn.click(timeout=5000, force=True)
        fc.value.set_files(str(path))
        return "chooser(ボタン)"
    except Exception:  # noqa: BLE001  メニューが開いた
        pass
    page.wait_for_timeout(800)
    if page.locator("input[type=file]").count() > 0:  # メニューを開いたら現れた（個人版はこの形）
        page.locator("input[type=file]").first.set_input_files(str(path))
        page.keyboard.press("Escape")
        return "input(メニューの後)"
    item, role = find_upload_item(page)
    if item is not None:
        with page.expect_file_chooser(timeout=10000) as fc:
            item.click(timeout=5000, force=True)
        fc.value.set_files(str(path))
        return f"chooser(メニューの {role})"
    raise RuntimeError("添付の入口が見つからない（probe の結果のボタンの名前を確かめる）")


def c_attach(a, rep):
    import roundtrip as R
    s = open_sender(a)
    try:
        tid = R.new_tid()
        n = a.rows
        words = {"head": f"{tid}-ALPHA", "mid": f"{tid}-BRAVO", "tail": f"{tid}-CHARLIE"}
        rows = ["id,name,score,memo"]
        for i in range(1, n + 1):
            memo = words["head"] if i == 1 else words["mid"] if i == n // 2 else words["tail"] if i == n else ""
            rows.append(f"{i},架空の名前{i:04d},{(i * 37) % 100},{memo}")
        path = save(f"attach-{tid}.{a.ext}", "\n".join(rows) + "\n")
        s.drv.new_chat()
        inputs = s.page.locator("input[type=file]")
        res = {"file_inputs": inputs.count(), "size": path.stat().st_size, "ext": a.ext, "rows": n}
        try:
            if inputs.count() > 0:
                inputs.first.set_input_files(str(path))
                res["how"] = "input"
            else:
                res["how"] = attach_by_chooser(s.page, path)
        except Exception as e:  # noqa: BLE001
            rep.add("(d) 添付", "ファイルを入れる", "NG", {**res, "事象": f"{type(e).__name__}: {str(e)[:120]}"})
            return
        t0 = time.time()
        chip = False
        while time.time() - t0 < 60:  # アップロードの完了の印（ファイル名の表示）を待つ
            chip = s.page.get_by_text(path.name).count() > 0
            if chip and s.page.locator(R.SEND_BTN).first.is_enabled():
                break
            s.page.wait_for_timeout(500)
        res.update({"chip_shown": chip, "upload_s": round(time.time() - t0, 1)})
        s.page.wait_for_timeout(2000)
        s.drv.put(tid_line(tid) + "添付した架空の CSV の memo の列に、合言葉が 3 つあります。それぞれの id と合言葉、データの行数（見出しを除く）を、"
                  "次の形の 1 行で答えてください。推測はせず、読めなかったものは none と書いてください。\n"
                  f"LLMC-DONE id={tid} first=<id>:<合言葉> middle=<id>:<合言葉> last=<id>:<合言葉> rows=<行数>", "paste_text")
        got = finish(s, rep, tid)
        if not got:
            return
        t = got["text"]
        m = re.search(rf"LLMC-DONE id={tid}(.*)", t)
        line = m.group(1) if m else ""
        found = {k: (w in line) for k, w in words.items()}
        rows_m = re.search(r"rows=(\d+)", line)
        res.update({"答えの行": bool(m), "合言葉": found, "rows": int(rows_m.group(1)) if rows_m else None,
                    "id_mid_ok": f"{n // 2}:{words['mid']}" in line, "秒": got["seconds"]})
        st = "OK" if all(found.values()) and res["rows"] == n else "WARN"
        rep.add("(d) 添付", f"{n} 行の .{a.ext}", st, res)
        save(f"attach-{tid}-answer.txt", t)
    finally:
        s.close()


MORE_RX = re.compile(r"その他のアクション|その他|More actions|More options|More|…|⋯", re.I)
DL_RX = re.compile(r"ダウンロード|Download", re.I)
MENU_LABELS_JS = r"""() => { const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const items = Array.from(document.querySelectorAll('[role=menuitem], [role=menuitemradio], [role=option], [role=menu] button, [role=menu] [role=button]')).filter(vis);
  return {n: items.length, labels: items.map(e => (e.getAttribute('aria-label') || e.innerText || '').trim().replace(/\s+/g, ' '))
    .filter(t => t.length <= 30 && /ダウンロード|Download|Excel|開く|Open|コピー|Copy|共有|Share|保存|Save|CSV|xlsx/i.test(t)).slice(0, 8)}; }"""

# 「Excelで開く」の付いた部分や、ファイル名（sample.*）の出ている部分にマウスを重ねた扱いにして、重ねたときだけ出るボタンを出させる
HOVER_JS = r"""() => { let n = 0;
  for (const b of document.querySelectorAll('button, a, [role=button], span, div')) {
    if (b.children.length > 3) continue;
    if (!/Excel|sample\./i.test(b.getAttribute('aria-label') || b.innerText || '')) continue;
    for (let e = b, k = 0; e && k < 6; e = e.parentElement, k++) {
      for (const t of ['pointerover', 'pointerenter', 'mouseover', 'mouseenter', 'mousemove'])
        e.dispatchEvent(new MouseEvent(t, {bubbles: t.endsWith('over') || t === 'mousemove', cancelable: true}));
      n++;
    }
  }
  return n; }"""

# 最後の利用者のメッセージより後ろの候補のボタン。「Excelで開く」と同じ部分にあるものを先にする
CANDIDATES_JS = r"""([rx]) => { const qs = Array.from(document.querySelectorAll('[data-testid=chatQuestion]'));
  const q = qs[qs.length - 1]; const re = new RegExp(rx, 'i');
  const lab = b => (b.getAttribute('aria-label') || b.getAttribute('title') || (b.innerText || '').trim()).slice(0, 30);
  document.querySelectorAll('[data-llmc-more]').forEach(e => e.removeAttribute('data-llmc-more'));
  const excel = Array.from(document.querySelectorAll('button, a, [role=button], span, div')).filter(b => b.children.length <= 3 && /Excel|sample\./i.test(lab(b) || b.innerText || ''));
  const near = b => excel.some(x => { for (let e = x, k = 0; e && k < 6; e = e.parentElement, k++) if (e.contains(b)) return true; return false; });
  const bs = Array.from(document.querySelectorAll('button, [role=button]'))
    .filter(b => !q || (q.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING))
    .filter(b => !/Excel/i.test(lab(b)))
    .filter(b => re.test(lab(b)) || (b.getAttribute('aria-haspopup') && near(b)))
    .map(b => ({b, near: near(b)})).sort((x, y) => (y.near ? 1 : 0) - (x.near ? 1 : 0));
  bs.forEach((x, i) => x.b.setAttribute('data-llmc-more', String(i)));
  return bs.map(x => ({label: lab(x.b), near_excel: x.near, haspopup: x.b.getAttribute('aria-haspopup')})); }"""


def find_download_item(page):
    for role in ("menuitem", "menuitemradio", "option", "button"):
        loc = page.get_by_role(role, name=DL_RX)
        for i in range(min(loc.count(), 5)):
            if loc.nth(i).is_visible():
                return loc.nth(i), role
    loc = page.get_by_text(DL_RX)  # 役割の無い要素のメニュー
    for i in range(min(loc.count(), 5)):
        if loc.nth(i).is_visible():
            return loc.nth(i), "text"
    return None, None


def download_from_menu(page, tid: str, check=None) -> dict:
    """回答の後ろの「その他のアクション」（…）を順に押し、メニューの「ダウンロードする」でファイルを受け取る（組織版。利用者の確認）。
    blob: のリンクを直接押すのではなく、画面のメニューの操作として押す。"""
    out = {"hovered": page.evaluate(HOVER_JS)}
    page.wait_for_timeout(800)
    for loc in [page.get_by_text(re.compile(r"sample\.", re.I)).nth(i) for i in range(2)]:
        try:
            loc.hover(timeout=3000, force=True)  # 本物のマウスの移動も試す
        except Exception:  # noqa: BLE001
            pass
    page.wait_for_timeout(800)
    cands = page.evaluate(CANDIDATES_JS, [MORE_RX.pattern])
    out["candidates"] = cands[:8]
    tries = []
    for i in range(min(len(cands), 6)):
        tr = {"label": cands[i]["label"], "near_excel": cands[i]["near_excel"]}
        tries.append(tr)
        try:
            btn = page.locator(f'[data-llmc-more="{i}"]')
            btn.click(timeout=5000, force=True)
            page.wait_for_timeout(1200)
            tr["expanded"] = btn.get_attribute("aria-expanded", timeout=2000)
            tr["menu"] = page.evaluate(MENU_LABELS_JS)
            dl, role = find_download_item(page)
            tr["download_item"] = role
            if dl is None:
                page.keyboard.press("Escape")
                page.wait_for_timeout(500)
                continue
            with page.expect_download(timeout=60000) as d:
                dl.click(timeout=5000, force=True)
            dv = d.value
            dp = OUT / f"file-{tid}-menu.bin"
            OUT.mkdir(parents=True, exist_ok=True)
            dv.save_as(str(dp))
            bts = dp.read_bytes()
            name = dv.suggested_filename or ""
            out.update({"downloaded": True, "ext": Path(name).suffix.lower()[:8], "size": len(bts),
                        "url_kind": "blob" if dv.url.startswith("blob:") else "data" if dv.url.startswith("data:") else "https"})
            if check:
                out["content"] = check(bts)
            out["tries"] = tries
            return out
        except Exception as e:  # noqa: BLE001
            tr["error"] = f"{type(e).__name__}: {str(e)[:80]}"
            try:
                page.keyboard.press("Escape")
            except Exception:  # noqa: BLE001
                pass
    out["tries"] = tries
    out["downloaded"] = False
    return out


# 作らせるファイル（llmc が Copilot に作らせるのはテキストの形式。Excel・Word は画面の右側に Office の Web 版が開き、DOM が大きく変わるので使わない）
def file_spec(ext: str, tid: str) -> tuple[str, list[str]]:
    """依頼の文と、ファイルに入っているべき文字列の一覧を返す。"""
    rows = [("りんご", 3), ("みかん", 5), ("ぶどう", 2)]
    if ext == "csv":
        ask = f"見出しの行は「品目,数量,合言葉」、データは {', '.join(f'{n} {q}' for n, q in rows)} の 3 行で、合言葉の列はすべて {tid}-OK"
        must = ["品目,数量,合言葉"] + [f"{n},{q},{tid}-OK" for n, q in rows]
    elif ext == "json":
        ask = (f"キー id の値は \"{tid}\"、キー items の値は、品目 name と数量 qty を持つオブジェクトの配列で、"
               f"{', '.join(f'{n} {q}' for n, q in rows)} の 3 つ")
        must = [tid] + [n for n, _ in rows]
    elif ext == "yaml":
        ask = f"キー id の値は {tid}、キー items の下に、name と qty を持つ項目を {', '.join(f'{n} {q}' for n, q in rows)} の 3 つ"
        must = [f"id: {tid}", "items:"] + [n for n, _ in rows]
    else:  # txt
        ask = f"1 行目は「合言葉 {tid}-OK」、2 行目から 4 行目は {', '.join(f'「{n} {q}」' for n, q in rows)}"
        must = [f"合言葉 {tid}-OK"] + [f"{n} {q}" for n, q in rows]
    text = (f"架空のデータで、テキストのファイル sample.{ext} を作って、ダウンロードできる形で渡してください。"
            f"中身は、{ask}にしてください。回答の本文にファイルの中身を書く必要はありません。")
    return text, must


def content_check(ext: str, must: list[str]):
    def check(b: bytes) -> dict:
        t = b.decode("utf-8-sig", "replace")
        r = {"chars": len(t), "lines": t.count("\n") + (0 if t.endswith("\n") else 1), "bom": b[:3] == b"\xef\xbb\xbf",
             "crlf": "\r\n" in t, "found": {m[:12]: (m in t) for m in must}}
        if ext == "json":
            import json
            try:
                d = json.loads(t)
                r["json_ok"] = True
                r["json_items"] = len(d.get("items", [])) if isinstance(d, dict) else None
            except Exception as e:  # noqa: BLE001
                r["json_ok"] = False
                r["json_error"] = type(e).__name__
        r["ok"] = all(r["found"].values()) and r.get("json_ok", True)
        return r
    return check


def c_file(a, rep):
    import base64

    import roundtrip as R
    s = open_sender(a)
    try:
        tid = R.new_tid()
        ext = a.file_ext
        text, must = file_spec(ext, tid)
        check = content_check(ext, must)
        s.drv.new_chat()
        s.drv.put(tid_line(tid) + text, "paste_text")
        got = finish(s, rep, tid)
        if not got:
            return
        for _ in range(6):
            s.drv.scroll_bottom()
            s.page.wait_for_timeout(500)
        ln = s.page.evaluate(LINKS_JS)
        res = {"秒": got["seconds"], "リンク": ln["links"][:8], "ダウンロードのボタン": ln["dl_buttons"][:5],
               "本文に中身": check(got["text"].encode("utf-8"))["found"],
               "コード実行の跡": bool(re.search(r"import |open\(|with open|コードを実行|Code Interpreter|python", got["text"], re.I))}
        cand = [x for x in ln["links"] if x["kind"] in ("blob", "data", "same_origin", "sharepoint") or x["download_attr"] or x["ext"] == ext]
        if cand:
            f = s.page.evaluate(FETCH_JS, cand[0]["i"])
            if "b64" in f:
                b = base64.b64decode(f.pop("b64"))
                f["content"] = check(b)
                save(f"file-{tid}-fetched.{ext}", b)
            res["fetch"] = f
        if a.click and cand:
            try:
                with s.page.expect_download(timeout=60000) as d:
                    s.page.locator(f'a[data-llmc-link="{cand[0]["i"]}"]').click(timeout=10000, force=True)
                dp = OUT / f"file-{tid}-clicked.{ext}"
                d.value.save_as(str(dp))
                res["click"] = {"saved": True, "content": check(dp.read_bytes())}
            except Exception as e:  # noqa: BLE001
                res["click"] = {"saved": False, "error": str(e)[:120]}
        res["menu"] = download_from_menu(s.page, tid, check)
        res["edge_alive"] = not s.page.is_closed()
        ok = any(res.get(k, {}).get("content", {}).get("ok") for k in ("fetch", "click", "menu"))
        rep.add("(d) ファイルの作成", f".{ext}", "OK" if ok else "WARN", res)
        save(f"file-{tid}-answer.txt", got["text"])
    finally:
        s.close()


CASES = {"probe": c_probe, "limit-snap": c_limit_snap, "stop": c_stop, "mask": c_mask, "attach": c_attach, "file": c_file}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("case", choices=list(CASES))
    ap.add_argument("--url", required=True, help="組織版の URL（例: $env:POC_URL）")
    ap.add_argument("--variant", default="msedge-headed")
    ap.add_argument("--timeout", type=float, default=600)
    ap.add_argument("--rows", type=int, default=1000, help="attach: CSV の行数")
    ap.add_argument("--ext", default="csv", choices=["csv", "txt"], help="attach: 拡張子")
    ap.add_argument("--click", action="store_true", help="file: リンクを押してダウンロードも試す")
    ap.add_argument("--file-ext", default="json", choices=["json", "csv", "yaml", "txt"], help="file: 作らせるファイルの形式")
    ap.add_argument("--open-menu", action="store_true", help="probe: 添付のボタンを押してメニューを開き、項目を記録する（送信しない）")
    a = ap.parse_args()
    rep = Report(f"poc5-{a.case}", f"PoC-5: 組織版の機能（{a.case}）")
    try:
        CASES[a.case](a, rep)
    except Exception as e:  # noqa: BLE001
        rep.add("実行", "例外", "NG", f"{type(e).__name__}: {str(e)[:200]}")
    print(f"\nレポート: {rep.write()}", file=sys.stderr)
    from common.digest import show
    show([rep.name])
    return 0


if __name__ == "__main__":
    sys.exit(main())
