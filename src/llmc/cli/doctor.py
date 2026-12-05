"""`llmc doctor`（送信しない確かめ）。M1: データの権限、Edge と Playwright、プロファイル、サイトの許可。"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from ..io import console


def _check(name: str, ok: bool, detail: str = "") -> dict:
    console.err(("OK   " if ok else "注意 ") + name + (f": {detail}" if detail else ""))
    return {"name": name, "ok": ok, "detail": detail}


def run_doctor(args, cfg, out) -> dict:
    from ..security.acl import is_private

    checks = []
    root = cfg.paths.root
    checks.append(_check("Python", sys.version_info[:2] == (3, 11), sys.version.split()[0]))
    try:
        from importlib.metadata import version
        pv = version("playwright")
        checks.append(_check("Playwright", pv.startswith("1.65"), pv))
    except Exception as e:  # noqa: BLE001
        checks.append(_check("Playwright", False, type(e).__name__))
    # 置き場所はパスを出さない（利用者名を含むため）。LLMC_HOME で変えたかどうかだけ（spec-security 5.1.1）
    checks.append(_check("データの置き場所", True,
                         "LLMC_HOME で指定" if os.environ.get("LLMC_HOME") else "既定（%LOCALAPPDATA%\\llmc）"))
    mode = cfg.get("runtime.browser") or "daemon"
    checks.append(_check("ブラウザの持ち方", mode in ("daemon", "process"),
                         {"daemon": "常駐プロセスが Edge を持ち続ける（llmc browser status で状態を見られます）",
                          "process": "コマンドごとに Edge を開いて閉じる"}.get(mode, f"知らない値: {mode}")
                         + f"。決めたもの: {cfg.get('runtime.browser_source') or 'config.yaml'}"))
    edge = [Path(os.environ.get(k, "")) / "Microsoft/Edge/Application/msedge.exe" for k in ("ProgramFiles(x86)", "ProgramFiles")]
    checks.append(_check("Edge", any(p.exists() for p in edge) or bool(shutil.which("msedge")), ""))
    if root.exists():
        try:
            checks.append(_check("データの権限（本人と SYSTEM だけ）", is_private(root), "llmc のデータのフォルダ"))
        except OSError as e:
            checks.append(_check("データの権限", False, str(e)))
    else:
        checks.append(_check("データのフォルダ", True, "まだ無い（最初の実行で作る）"))
    allowed = cfg.get("security.allowed_sites") or []
    checks.append(_check("送ってよいサイト", True, ", ".join(allowed)
                         + ("（個人版を含む。会社のデータを送らないこと）" if "copilot-consumer" in allowed else "")))
    checks.append(_check("添付・ダウンロード", True, f"添付 {'有効' if cfg.get('security.allow_attach') else '無効'}、"
                         f"ダウンロード {'有効' if cfg.get('security.allow_download') else '無効'}"))
    site = cfg.get("default_site")
    prof = cfg.paths.profile(site)
    checks.append(_check("ブラウザのプロファイル", True, "あり" if prof.exists() else "まだ無い（llmc login で作る）"))
    od = os.environ.get("OneDrive") or os.environ.get("OneDriveCommercial")
    inside = bool(od) and str(root).lower().startswith(str(Path(od)).lower())
    checks.append(_check("OneDrive の同期の外", not inside, ""))
    checks.append(_check("リモートデバッグのポート", True, "llmc は Edge の起動の引数にポートを付けない（パイプで接続する）"))
    ok = all(c["ok"] for c in checks)
    return {"status": "ok" if ok else "error", "ok": ok, "checks": checks}
