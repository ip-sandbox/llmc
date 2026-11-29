"""`llmc login`（spec-auth 4 章）。利用者が Edge の画面でログインする。llmc は何も入力しない。"""
from __future__ import annotations

import time

from .. import errors as E
from ..io import console


def run_login(args, cfg, log) -> dict:
    from ..runtime.keys import CtrlCAsKey
    from ..runtime.session import Runtime

    site = args.site or cfg.get("default_site")
    cfg.check_site_allowed(site)
    with CtrlCAsKey() as keys, Runtime(cfg, "login", log, wait_busy=args.wait_busy or 0) as rt:
        drv = rt.browser(site, minimize=False)
        drv.keys = keys
        try:
            drv.open(resume=True)
            console.err("ログインできています")
            return {"state": "logged_in", "site": site}
        except E.LoginRequired:
            pass
        rt.show_window()
        console.err("開いた Edge のウィンドウでログインしてください。終わると自動で閉じます（Ctrl+C でやめる）")
        t0 = time.time()
        while time.time() - t0 < 600:
            if keys.pressed():
                raise E.Cancelled("ログインの待ちをやめました")
            if drv.state() == "logged_in" and not drv._signin_visible():
                log("login_done", seconds=round(time.time() - t0))
                console.err("ログインできました")
                return {"state": "logged_in", "site": site}
            drv.page.wait_for_timeout(1000)
        raise E.LoginRequired("10 分でログインが終わりませんでした")
