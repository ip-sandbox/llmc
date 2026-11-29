"""実行器（spec-loop 7 章）。ループ定義に書いたコマンドだけを、専用のジョブの中で順に動かす。"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from .. import errors as E
from ..protocol.paths import norm_path
from ..runtime import execjob
from .definition import Command, LoopDef, resolve_exe

PS_PREFIX = ("[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
             "$OutputEncoding = [System.Text.Encoding]::UTF8; ")


@dataclass
class CmdResult:
    label: str
    returncode: int | None
    stdout: str
    stderr: str
    seconds: float
    timed_out: bool = False
    truncated: bool = False
    skipped: bool = False


@dataclass
class ExecRun:
    """1 回の実行（全部のコマンド）。"""
    results: list = field(default_factory=list)
    started: bool = True          # 1 つ目のコマンドを起動できたか（基準で使う）
    cancelled: bool = False

    @property
    def ok_exit(self) -> bool:
        return all(r.returncode == 0 for r in self.results if not r.skipped) and not self.cancelled

    @property
    def last(self) -> CmdResult | None:
        ran = [r for r in self.results if not r.skipped]
        return ran[-1] if ran else None

    @property
    def returncode(self) -> int | None:
        """失敗した最初のコマンドの終了コード。すべて成功なら 0。"""
        for r in self.results:
            if not r.skipped and r.returncode != 0:
                return r.returncode
        return 0

    @property
    def stdout(self) -> str:
        return "\n".join(r.stdout for r in self.results if not r.skipped)

    @property
    def stderr(self) -> str:
        return "\n".join(r.stderr for r in self.results if not r.skipped)

    @property
    def seconds(self) -> float:
        return round(sum(r.seconds for r in self.results), 3)


def decode(b: bytes, encoding: str) -> str:
    """auto: UTF-8 として正しければ UTF-8、そうでなければ CP932。復号できないバイトは \\xNN（7.4）。
    改行は LF にそろえる（成功の条件の正規表現の $ が、CRLF の行末にも当たるように）。"""
    if encoding != "auto":
        t = b.decode(encoding, "backslashreplace")
    else:
        try:
            t = b.decode("utf-8")
        except UnicodeDecodeError as e:
            if e.start >= len(b) - 3:   # 8 MB での切り詰めで、最後の文字だけが欠けた
                t = b.decode("utf-8", "backslashreplace")
            else:
                t = b.decode("cp932", "backslashreplace")
    return t.replace("\r\n", "\n")


def child_env(defn: LoopDef, c: Command, base: dict | None = None) -> dict:
    env = dict(os.environ if base is None else base)
    for k in list(env):
        if k.upper().startswith("LLMC_"):  # llmc 自身の値は渡さない（7.3、spec-security 7.2）
            del env[k]
    # cmd.exe などが、カレントディレクトリ（ワークスペース）の実行ファイルを PATH より先に探さないように
    env["NoDefaultCurrentDirectoryInExePath"] = "1"
    if defn.python_utf8:
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
    for k in c.env_remove:
        env.pop(k, None)
    env.update(c.env)
    return env


def argv_for(defn: LoopDef, c: Command) -> list[str]:
    if c.argv:
        exe = resolve_exe(c.argv[0], defn.workspace)
        if exe is None:
            raise E.UsageError(f"コマンドが見つかりません: {c.argv[0]}")
        return [exe] + c.argv[1:]
    sysdir = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"   # 名前だけで起動すると、起動したフォルダを先に探す
    if c.shell == "powershell":
        return [str(sysdir / "WindowsPowerShell" / "v1.0" / "powershell.exe"), "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-Command", PS_PREFIX + c.command]
    return [str(sysdir / "cmd.exe"), "/d", "/s", "/c", c.command]


def run_all(defn: LoopDef, out_dir: Path | None, keys=None, runner=execjob.run) -> ExecRun:
    """run.commands を順に起動する。失敗したら後のコマンドは起動しない（continue_on_error を除く）。"""
    er = ExecRun()
    failed = False
    for i, c in enumerate(defn.commands):
        if failed:
            er.results.append(CmdResult(c.label(), None, "", "", 0, skipped=True))
            continue
        cwd = defn.workspace if c.cwd in (".", "") else defn.workspace / norm_path(c.cwd)
        try:
            argv = argv_for(defn, c)
            r = runner(argv, timeout=c.timeout_s, keys=keys, cwd=str(cwd), env=child_env(defn, c))
        except (FileNotFoundError, OSError, E.UsageError) as e:   # AI がスクリプトを消した場合など
            if i == 0:
                er.started = False
            er.results.append(CmdResult(c.label(), None, "", f"起動できませんでした: {e}", 0))
            failed = True
            continue
        res = CmdResult(c.label(), r.returncode, decode(r.stdout, defn.encoding), decode(r.stderr, defn.encoding),
                        r.seconds, r.timed_out, r.truncated)
        er.results.append(res)
        if out_dir is not None:
            d = out_dir / f"{i + 1:02d}"
            d.mkdir(parents=True, exist_ok=True)
            (d / "stdout.bin").write_bytes(r.stdout)
            (d / "stderr.bin").write_bytes(r.stderr)
            (d / "result.json").write_text(json.dumps({"command": c.label(), "returncode": r.returncode, "seconds": r.seconds,
                                                       "timed_out": r.timed_out, "truncated": r.truncated}, ensure_ascii=False),
                                           encoding="utf-8")
        if r.cancelled:
            er.cancelled = True
            break
        if r.returncode != 0 and not c.continue_on_error:
            failed = True
    return er
