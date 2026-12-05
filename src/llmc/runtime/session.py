"""1 回の実行の形（spec-runtime 2・3 章）: ロック → 自分用のジョブ → （送信が要るときだけ）Edge。"""
from __future__ import annotations

from contextlib import contextmanager

from ..browser.driver import Driver
from ..browser.edge import launch, set_window
from ..config import Config, load_profile
from ..errors import UsageError
from ..security.acl import ensure_private_dir
from .process import Lock, join_own_job


class Runtime:
    """1 回のコマンド（または対話のセッション）の実行の形: ロック → 自分用のジョブ → （送信が要るときだけ）ブラウザ。

    ブラウザの持ち方は `runtime.browser`（spec-runtime 12 章）:
    - `daemon`（既定）: 常駐プロセスが Edge を持ち続ける。ここではつなぐだけで、終わっても Edge は閉じない
    - `process`: このプロセスが Edge を開き、終わりに閉じる（v1 の初めの形）
    """

    def __init__(self, cfg: Config, command: str, log, wait_busy: float = 0):
        self.cfg, self.paths, self.command, self.log = cfg, cfg.paths, command, log
        self.wait_busy = wait_busy
        self.lock = Lock(self.paths.lock_file)
        mode = cfg.get("runtime.browser") or "daemon"
        if mode not in ("daemon", "process"):
            raise UsageError(f"runtime.browser は daemon か process にしてください: {mode}")
        self.mode = mode
        self._pw = None
        self.ctx = None
        self._conn = None
        self.driver = None
        self.site: str | None = None

    def __enter__(self):
        ensure_private_dir(self.paths.root)
        self.lock.acquire(self.command, self.wait_busy)
        ok, why = join_own_job()
        self.log("own_job", ok=ok, detail=why)
        return self

    def browser(self, site: str, minimize: bool = True):
        """ブラウザは送信が要るときにはじめて開く（spec-runtime 2.1）。戻り値は Driver か RemoteDriver（同じ操作）。"""
        if self._conn is not None and self._conn.lost:   # 常駐プロセスとのつながりが切れた。つなぎ直す
            self.close()
        if self.driver is not None and not getattr(self.driver, "_closed", False):
            if self.site != site:   # 対話のセッションで共有するとき、別のサイトに送らない
                raise UsageError(f"ブラウザは {self.site} を開いています。{site} は、このセッションの中では使えません")
            return self.driver
        if self.driver is not None:   # 閉じられた・落ちた。開き直す
            self.close_browser()
        prof = load_profile(site, self.paths)
        if prof.get("automation") != "auto":
            raise UsageError(f"サイト {site} は人が送信する方式です（M6 で作ります）")
        if self.mode == "daemon":
            from .remote import RemoteDriver, connect
            if self._conn is None:
                from ..io import console
                self._conn = connect(self.paths, self.log, warn=console.err)
            r = self._conn.request("browser", {"site": site, "minimize": minimize}) or {}
            self.driver = RemoteDriver(self._conn)
            self.log("browser_open", site=site, kind="daemon", ok=bool(r.get("opened")))
        else:
            from .remote import running
            if running(self.paths):   # 常駐プロセスが同じプロファイルを使っている（spec-runtime 12.7）
                raise UsageError("常駐プロセスが Edge を使っています。runtime.browser: process で使うには、"
                                 "先に llmc browser stop で止めてください")
            from playwright.sync_api import sync_playwright
            self._pw = sync_playwright().start()
            self.ctx, page = launch(self._pw, self.paths.profile(site), minimize=minimize)
            self.driver = Driver(self.ctx, page, prof, log=self.log)
            self.log("browser_open", site=site, kind="process")
        self.site = site
        return self.driver

    def _window(self, state: str) -> None:
        if self.driver is None:
            return
        if self.mode == "daemon":
            try:
                self._conn.request("window", {"state": state})
            except Exception:  # noqa: BLE001  ウィンドウの操作の失敗で止めない
                pass
            return
        set_window(self.ctx, self.driver.page, state)
        if state == "normal":
            try:
                self.driver.page.bring_to_front()
            except Exception:  # noqa: BLE001
                pass

    def show_window(self) -> None:
        self._window("normal")

    def minimize(self) -> None:
        self._window("minimized")

    def close_browser(self) -> None:
        """ブラウザを閉じる（/browser close、ブラウザが落ちた後）。常駐の形では、常駐プロセスに閉じさせる。"""
        if self.mode == "daemon" and self._conn is not None:
            try:
                self._conn.request("close_browser")
            except Exception:  # noqa: BLE001  常駐プロセスがいなくなっていれば、閉じたのと同じ
                pass
        self.close()

    def close(self) -> None:
        """このプロセスの持ち物を片付ける。常駐の形では、接続を切るだけ（Edge は開いたまま）。"""
        if self.mode == "daemon":
            if self._conn is not None:
                self._conn.close()
            self._conn = None
            self.driver = None
            self.site = None
            return
        try:
            if self.ctx is not None:
                self.ctx.close()
        except Exception:  # noqa: BLE001  ブラウザが先に閉じられた
            pass
        finally:
            self.ctx = None
            self.driver = None
            self.site = None
            if self._pw is not None:
                try:
                    self._pw.stop()
                except Exception:  # noqa: BLE001
                    pass
                self._pw = None

    def __exit__(self, *exc):
        self.close()
        self.lock.release()
        return False


_shared: tuple | None = None   # 対話のセッションが持つ (keys, Runtime)。セッションの中のコマンドはこれを使う（spec-tui 4 章）


def share(keys, rt) -> None:
    global _shared
    _shared = (keys, rt) if rt is not None else None


@contextmanager
def scope(cfg: Config, command: str, log, wait_busy: float = 0, ctrl_c_as_key: bool = True):
    """(keys, Runtime) を返す。対話のセッションの中なら、セッションのもの（ロックとブラウザ）をそのまま使う。
    ctrl_c_as_key=False: Ctrl+C をキーとして読まない（ブラウザを使わず、input() で確かめるコマンド。
    ENABLE_PROCESSED_INPUT を外すと、Enter で行が終わらず input() が戻らない）。keys は None。"""
    if _shared is not None:
        yield _shared
        return
    if not ctrl_c_as_key:
        with Runtime(cfg, command, log, wait_busy=wait_busy) as rt:
            yield None, rt
        return
    from .keys import CtrlCAsKey
    with CtrlCAsKey() as keys, Runtime(cfg, command, log, wait_busy=wait_busy) as rt:
        yield keys, rt
