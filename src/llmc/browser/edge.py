"""画面ありの Edge の起動（spec-runtime 4.1、spec-security 6 章）。

起動の引数はこのファイルの中だけで決める（サイト別プロファイルからは足せない）。
リモートデバッグのポートは開かない（Playwright はパイプでつなぐ）。
"""
from __future__ import annotations

import json
from pathlib import Path

# 「応答のコピー」の書き込みを横取りする（OS のクリップボードには書かない。spec-browser-driver 7.1）
CLIP_HOOK = r"""
(() => {
  if (window.__llmc) return;
  const st = window.__llmc = {armed: false, got: []};
  const save = (kind, v) => { st.got.push({kind, v}); };
  const c = navigator.clipboard;
  if (c) {
    const ow = c.writeText && c.writeText.bind(c), ox = c.write && c.write.bind(c);
    c.writeText = async (t) => { if (st.armed) { save('writeText', String(t)); return; } return ow(t); };
    c.write = async (items) => {
      if (!st.armed) return ox(items);
      for (const it of items) for (const ty of it.types) {
        const b = await it.getType(ty); save('write:' + ty, await b.text());
      }
    };
  }
  const oexec = document.execCommand.bind(document);
  document.execCommand = (cmd, ...a) => {
    if (st.armed && String(cmd).toLowerCase() === 'copy') {
      const dt = new DataTransfer();
      const ev = new ClipboardEvent('copy', {clipboardData: dt, bubbles: true, cancelable: true});
      (document.activeElement || document.body).dispatchEvent(ev);
      for (const ty of dt.types) save('execCommand:' + ty, dt.getData(ty));
      return true;
    }
    return oexec(cmd, ...a);
  };
  const osd = DataTransfer.prototype.setData;
  DataTransfer.prototype.setData = function (ty, v) { if (st.armed) save('setData:' + ty, v); return osd.call(this, ty, v); };
  document.addEventListener('copy', (e) => { if (st.armed) e.preventDefault(); }, true);
})();
"""


def fix_exit_type(profile: Path) -> dict:
    """前回が強制終了でも「ページを復元」を出させない（spec-runtime 2.3。PoC-8 の (c) で効いた）。
    毎回の起動の前に見て、Normal でなければ直す。読めない・壊れているときは直さずに起動する。"""
    pref = profile / "Default" / "Preferences"
    if not pref.exists():
        return {"exists": False}
    try:
        d = json.loads(pref.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"error": "unreadable"}
    prof = d.get("profile", {})
    out = {"exit_type": prof.get("exit_type")}
    if prof.get("exit_type") != "Normal" or prof.get("exited_cleanly") is False:
        prof["exit_type"], prof["exited_cleanly"] = "Normal", True
        d["profile"] = prof
        try:
            pref.write_text(json.dumps(d, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            out["fixed"] = True
        except OSError:
            out["fixed"] = False
    return out


def launch(pw, profile: Path, minimize: bool = True):
    """Edge を起動する。戻り値は (context, page)。"""
    profile.mkdir(parents=True, exist_ok=True)
    fix_exit_type(profile)
    ctx = pw.chromium.launch_persistent_context(
        str(profile),
        channel="msedge",
        headless=False,            # 組織の PC ではヘッドレスがポリシーで禁止されている。回避しない
        handle_sigint=False,       # Ctrl+C でブラウザを閉じさせない（spec-runtime 5 章）
        handle_sigterm=False,
        handle_sighup=False,
        accept_downloads=False,    # ダウンロードは M5 で、関所（spec-security 9.1）を通したときだけ
        locale="ja-JP",
        viewport={"width": 1280, "height": 900},
    )
    ctx.add_init_script(CLIP_HOOK)
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    if minimize:
        set_window(ctx, page, "minimized")
    return ctx, page


def set_window(ctx, page, state: str) -> bool:
    """Browser.setWindowBounds で最小化・元に戻す（normal）。"""
    try:
        cdp = ctx.new_cdp_session(page)
        wid = cdp.send("Browser.getWindowForTarget")["windowId"]
        cdp.send("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": state}})
        return True
    except Exception:  # noqa: BLE001  最小化できなくても動作は続ける
        return False
