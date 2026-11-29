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
    def __init__(self, cfg: Config, command: str, log, wait_busy: float = 0):
        self.cfg, self.paths, self.command, self.log = cfg, cfg.paths, command, log
        self.wait_busy = wait_busy
        self.lock = Lock(self.paths.lock_file)
        self._pw = None
        self.ctx = None
        self.driver: Driver | None = None
        self.site: str | None = None

    def __enter__(self):
        ensure_private_dir(self.paths.root)
        self.lock.acquire(self.command, self.wait_busy)
        ok, why = join_own_job()
        self.log("own_job", ok=ok, detail=why)
        return self

    def browser(self, site: str, minimize: bool = True) -> Driver:
        """ブラウザは送信が要るときにはじめて開く（spec-runtime 2.1）。"""
        if self.driver is not None:
            if self.site != site:   # 対話のセッションで共有するとき、別のサイトに送らない
                raise UsageError(f"ブラウザは {self.site} を開いています。{site} は、このセッションの中では使えません")
            return self.driver
        prof = load_profile(site, self.paths)
        if prof.get("automation") != "auto":
            raise UsageError(f"サイト {site} は人が送信する方式です（M6 で作ります）")
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self.ctx, page = launch(self._pw, self.paths.profile(site), minimize=minimize)
        self.driver = Driver(self.ctx, page, prof, log=self.log)
        self.site = site
        self.log("browser_open", site=site)
        return self.driver

    def show_window(self) -> None:
        if self.driver is not None:
            set_window(self.ctx, self.driver.page, "normal")
            try:
                self.driver.page.bring_to_front()
            except Exception:  # noqa: BLE001
                pass

    def minimize(self) -> None:
        if self.driver is not None:
            set_window(self.ctx, self.driver.page, "minimized")

    def close(self) -> None:
        try:
            if self.ctx is not None:
                self.ctx.close()
        except Exception:  # noqa: BLE001  ブラウザが先に閉じられた
            pass
        finally:
            self.ctx = None
            self.driver = None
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
