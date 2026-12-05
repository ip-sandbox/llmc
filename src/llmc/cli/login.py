"""`llmc login`（spec-auth 4 章）。利用者が Edge の画面でログインする。llmc は何も入力しない。"""
from __future__ import annotations

import time

from .. import errors as E
from ..io import console


def run_login(args, cfg, log) -> dict:
    from ..runtime.session import scope

    site = args.site or cfg.get("default_site")
    cfg.check_site_allowed(site)
    with scope(cfg, "login", log, args.wait_busy or 0) as (keys, rt):
        drv = rt.browser(site, minimize=False)
        drv.keys = keys
        try:
            drv.open(resume=True)
            rt.minimize()
            console.err("ログインできています")
            return {"state": "logged_in", "site": site}
        except E.LoginRequired:
            pass
        rt.show_window()
        console.err("開いた Edge のウィンドウでログインしてください。終わると自動で最小化に戻します（Ctrl+C でやめる）")
        t0 = time.time()
        try:
            while time.time() - t0 < 600:
                if keys.pressed():
                    raise E.Cancelled("ログインの待ちをやめました")
                if drv.logged_in():
                    log("login_done", seconds=round(time.time() - t0))
                    console.err("ログインできました")
                    return {"state": "logged_in", "site": site}
                drv.pause(1000)
            raise E.LoginRequired("10 分でログインが終わりませんでした")
        finally:
            rt.minimize()   # 常駐の形では、取り消し・時間切れのときもウィンドウが残るので最小化に戻す
