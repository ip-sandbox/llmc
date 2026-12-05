"""`llmc browser status`・`llmc browser stop`（spec-runtime 12.5）。"""
from __future__ import annotations

from .. import errors as E
from ..io import console


def run_status(args, cfg, log) -> dict:
    """ロックを取らない（読むだけ）。常駐プロセスは起動しない。"""
    from ..runtime import winpipe
    from ..runtime.remote import connect
    mode = cfg.get("runtime.browser") or "daemon"
    out = {"mode": mode, "running": False, "busy": False, "site": None, "pid": None}
    try:
        conn = connect(cfg.paths, log, start=False, busy_wait_s=0, check_build=False)
    except winpipe.NotRunning:
        console.err("常駐プロセスは動いていません" + ("" if mode == "daemon" else "（runtime.browser: process）"))
        return out
    except E.Busy:
        console.err("常駐プロセスは動いていて、ほかの llmc が使っています")
        return {**out, "running": True, "busy": True}
    try:
        info = conn.info
    finally:
        conn.close()
    from ..runtime.ipc import PROTO, build_id
    stale = info.get("proto") != PROTO or info.get("build") != build_id()
    out.update(running=True, site=info.get("site"), pid=info.get("pid"), stale=stale)
    if stale:
        console.err("常駐プロセスは、いまの llmc より古いコードで動いています（次のコマンドで入れ替えます）")
    console.err(f"常駐プロセスが動いています（PID {info.get('pid')}）。ブラウザ: "
                + (f"{info['site']} を開いています" if info.get("site") else "閉じています")
                + f"。何もしない時間が {cfg.get('runtime.daemon_idle_min') or 120} 分続くと終わります")
    return out


def run_stop(args, cfg, log) -> dict:
    """ロックを取ってから（ほかの llmc が使っている間は止めない）、常駐プロセスに終わるよう頼む。Edge も閉じる。"""
    from ..runtime import winpipe
    from ..runtime.remote import connect
    from ..runtime.session import scope
    with scope(cfg, "browser", log, args.wait_busy or 0, ctrl_c_as_key=False):
        try:
            conn = connect(cfg.paths, log, start=False, busy_wait_s=5, check_build=False)  # 古い版でも止められるように
        except winpipe.NotRunning:
            console.err("常駐プロセスは動いていません")
            return {"stopped": False}
        try:
            conn.request("shutdown")
        finally:
            conn.close()
        console.err("常駐プロセスを止めました（Edge も閉じました）")
        log("daemon_stop", ok=True)
        return {"stopped": True}
