"""ループ定義（spec-loop 3 章）の読み込み・検証・承認のハッシュ。"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .. import errors as E
from ..protocol.paths import WARN_WRITABLE, check_path, matches, norm_path

FORMAT_VERSION = 1
TOP_KEYS = {"llmc_loop", "name", "backend", "task", "workspace", "context", "write", "read", "run", "evaluate", "stop",
            "feedback", "chat", "masking", "on_finish", "limits", "scan"}
SCAN_EXCLUDE = [".git/", ".hg/", ".svn/", "**/__pycache__/", "**/node_modules/", "**/.venv/", "**/venv/", "**/.mypy_cache/",
                "**/.pytest_cache/", "**/.tox/"]
# write.allow のパターンが WARN_WRITABLE に当たるかを確かめるための、名前の例
WARN_SAMPLES = ["x.bat", "x.cmd", "x.ps1", "sub/x.ps1", "sub/x.bat", "pyproject.toml", "conftest.py", "sub/conftest.py",
                "setup.cfg", "tox.ini", "pytest.ini", "sitecustomize.py", "x.pth", "package.json", "Makefile",
                ".vscode/settings.json", ".github/workflows/x.yml", "x.exe", "x.dll"]
CODE_EXT = (".py", ".ps1", ".psm1", ".bat", ".cmd", ".js", ".ts", ".sh", ".rb", ".pl", ".vbs", ".sql")


@dataclass
class Command:
    argv: list | None          # シェルを通さないとき
    shell: str | None          # powershell / cmd
    command: str | None        # シェルに渡す文字列
    timeout_s: float = 300
    env: dict = field(default_factory=dict)
    env_remove: list = field(default_factory=list)
    cwd: str = "."
    continue_on_error: bool = False

    def label(self) -> str:
        return " ".join(self.argv) if self.argv else f"{self.shell}: {self.command}"


@dataclass
class LoopDef:
    path: Path
    raw: dict
    name: str
    backend: str | None
    goal: str
    constraints: list
    workspace: Path
    context_files: list
    resend_before_edit: bool
    omit_unchanged: bool
    write_allow: list
    write_protect: list
    write_delete: bool
    content_deny: list          # [(名前, 正規表現)]
    read_allow: list
    read_max_per_round: int
    commands: list
    python_utf8: bool
    encoding: str
    success: dict
    metric: dict | None
    same_failure_by: list
    stop: dict
    feedback: dict
    chat: dict
    masking: object
    restore: str
    limits: dict
    scan_exclude: list


def _fail(problems: list[str]) -> None:
    if problems:
        raise E.UsageError("ループ定義に誤りがあります:\n  - " + "\n  - ".join(problems))


def _list(v, name: str, problems: list) -> list:
    if v is None:
        return []
    if isinstance(v, str):
        return [v]
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        problems.append(f"{name} は文字列の配列にしてください")
        return []
    return v


def _regex(p: str, name: str, problems: list):
    try:
        return re.compile(p, re.M)
    except re.error as e:
        problems.append(f"{name} の正規表現が誤っています: {e}")
        return None


def load(path: str | Path) -> LoopDef:
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as e:
        raise E.UsageError(f"ループ定義を読めません: {path.name}（{e.strerror}）") from None
    try:
        d = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise E.UsageError(f"ループ定義の YAML が誤っています: {e}") from None
    if not isinstance(d, dict):
        raise E.UsageError("ループ定義はキーと値の組にしてください")
    return from_dict(d, path)


def from_dict(d: dict, path: Path) -> LoopDef:
    problems: list[str] = []
    if d.get("llmc_loop") != FORMAT_VERSION:
        raise E.UsageError(f"llmc_loop: {FORMAT_VERSION} がありません（知らない版の定義は読みません）")
    for k in sorted(set(d) - TOP_KEYS):
        problems.append(f"知らない項目です: {k}")
    base = path.resolve().parent
    ws_raw = d.get("workspace", ".")
    ws = Path(os.path.realpath(base / str(ws_raw)))
    if not ws.is_dir():
        problems.append(f"workspace のフォルダがありません: {ws_raw}")
    task = d.get("task") or {}
    goal = str(task.get("goal") or "").strip()
    if not goal:
        problems.append("task.goal がありません")
    ctx = d.get("context") or {}
    w = d.get("write") or {}
    rd = d.get("read") or {}
    run = d.get("run") or {}
    ev = d.get("evaluate") or {}
    st = dict(d.get("stop") or {})
    fb = dict(d.get("feedback") or {})
    chat = dict(d.get("chat") or {})
    fin = d.get("on_finish") or {}
    lim = dict(d.get("limits") or {})

    files = _list(ctx.get("files"), "context.files", problems)
    for f in files:
        why = check_path(f)
        if why:
            problems.append(f"context.files の {f}: {why}")
    allow = _list(w.get("allow"), "write.allow", problems)
    if not allow:
        problems.append("write.allow が空です（何も書けないループは動かしません）")
    protect = _list(w.get("protect"), "write.protect", problems)
    deny = []
    for i, p in enumerate(_list(w.get("content_deny"), "write.content_deny", problems)):
        if _regex(p, f"write.content_deny[{i}]", problems):
            deny.append((f"content_deny[{i}]", p))
    read_allow = _list(rd.get("allow"), "read.allow", problems)

    commands = []
    cmds = run.get("commands") or []
    if not isinstance(cmds, list) or not cmds:
        problems.append("run.commands がありません")
        cmds = []
    for i, c in enumerate(cmds):
        if not isinstance(c, dict):
            problems.append(f"run.commands[{i}] は項目の組にしてください")
            continue
        argv, shell, command = c.get("argv"), c.get("shell"), c.get("command")
        if argv is not None:
            if not isinstance(argv, list) or not argv or not all(isinstance(x, (str, int, float)) for x in argv):
                problems.append(f"run.commands[{i}].argv は文字列の配列にしてください")
                continue
            argv = [str(x) for x in argv]
            if shell:
                problems.append(f"run.commands[{i}]: argv と shell は同時に使えません")
        elif shell in ("powershell", "cmd") and isinstance(command, str) and command.strip():
            pass
        else:
            problems.append(f"run.commands[{i}]: argv か、shell（powershell / cmd）と command を書いてください")
            continue
        env = c.get("env") or {}
        if not isinstance(env, dict):
            problems.append(f"run.commands[{i}].env はキーと値の組にしてください")
            env = {}
        cwd = str(c.get("cwd", "."))
        if cwd not in (".", "") and check_path(cwd):
            problems.append(f"run.commands[{i}].cwd: {check_path(cwd)}")
        commands.append(Command(argv=argv, shell=shell if argv is None else None, command=command if argv is None else None,
                                timeout_s=float(c.get("timeout_s", 300)), env={str(k): str(v) for k, v in env.items()},
                                env_remove=_list(c.get("env_remove"), f"run.commands[{i}].env_remove", problems),
                                cwd=cwd or ".", continue_on_error=bool(c.get("continue_on_error", False))))
    enc = str(run.get("encoding", "auto"))
    if enc != "auto":
        import codecs
        try:
            codecs.lookup(enc)
        except LookupError:
            problems.append(f"run.encoding の文字コードの名前が違います: {enc}")

    success = dict(ev.get("success") or {})
    for k in ("stdout_regex", "stderr_regex"):
        if k in success:
            _regex(str(success[k]).lstrip("!"), f"evaluate.success.{k}", problems)
    if "metric_threshold" in success and not re.fullmatch(r"\s*(<=|>=|<|>|==)\s*-?[0-9.]+\s*", str(success["metric_threshold"])):
        problems.append("evaluate.success.metric_threshold は「<= 1.5」の形にしてください")
    if not success:
        success = {"exit_code": 0}
    metric = ev.get("metric")
    if metric is not None:
        metric = dict(metric)
        ex = metric.get("extract") or {}
        if "regex" in ex:
            rx = _regex(str(ex["regex"]), "evaluate.metric.extract.regex", problems)
            if rx is not None and rx.groups < 1:
                problems.append("evaluate.metric.extract.regex には値を取り出すグループ（括弧）が要ります")
        elif "json" in ex:
            pass
        elif "file_regex" in ex:
            fr = ex["file_regex"] or {}
            if not isinstance(fr, dict) or "path" not in fr or "regex" not in fr:
                problems.append("evaluate.metric.extract.file_regex には path と regex を書いてください")
            else:
                _regex(str(fr["regex"]), "evaluate.metric.extract.file_regex.regex", problems)
        else:
            problems.append("evaluate.metric.extract には regex・json・file_regex のどれかを書いてください")
        if metric.get("direction") not in ("maximize", "minimize"):
            problems.append("evaluate.metric.direction は maximize か minimize にしてください")
        metric.setdefault("name", "metric")
        metric["repeat"] = max(1, int(metric.get("repeat", 1)))
    sf = (ev.get("same_failure") or {}).get("by") or ["exit_code", "error_signature"]
    sf = _list(sf, "evaluate.same_failure.by", problems)
    for k in sf:
        if k not in ("exit_code", "error_signature", "regex"):
            problems.append(f"evaluate.same_failure.by の {k} は使えません（exit_code・error_signature・regex）")
    if "regex" in sf:
        r = (ev.get("same_failure") or {}).get("regex")
        if not r:
            problems.append("evaluate.same_failure.regex がありません")
        else:
            _regex(str(r), "evaluate.same_failure.regex", problems)

    if "max_rounds" not in st:
        problems.append("stop.max_rounds がありません")
    max_rounds = int(st.get("max_rounds", 1) or 1)
    st.setdefault("no_improve_rounds", 3)
    st.setdefault("same_failure_rounds", 3)
    st.setdefault("protocol_error_rounds", 2)
    st.setdefault("max_sends", max_rounds * 3)
    st.setdefault("max_sends_per_hour", 30)
    st.setdefault("max_minutes", None)
    st.setdefault("on_success", metric is None)
    st.setdefault("on_empty", True)
    st["max_rounds"] = max_rounds

    log = dict(fb.get("log") or {})
    log.setdefault("head_lines", 40)
    log.setdefault("tail_lines", 80)
    log.setdefault("max_chars", 6000)
    fb["log"] = log
    fb.setdefault("history", "summary")

    mode = chat.get("mode", "same")
    if isinstance(mode, dict) and "new_every" in mode:
        chat["new_every"] = int(mode["new_every"])
        chat["mode"] = "new_every"
    elif mode not in ("same", "new_each_round"):
        problems.append("chat.mode は same・new_each_round・{new_every: N} のどれかにしてください")
    chat.setdefault("max_chars", 100000)
    if chat.get("agent"):
        problems.append("chat.agent（専用エージェント）は v1 ではまだ使えません")

    masking = d.get("masking", "default")
    if isinstance(masking, dict):
        if "base" in masking:
            problems.append("ループ定義の masking には base を書けません（内蔵の規則を外せるのは手元の設定だけ。spec-security 4.2）")
        if set(masking) - {"add"}:
            problems.append("masking に書けるのは add だけです")
    elif not isinstance(masking, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", masking):
        problems.append("masking は default・規則の名前・{add: [...]} のどれかにしてください")

    restore = str(fin.get("restore", "best"))
    if restore not in ("best", "last", "initial", "none"):
        problems.append("on_finish.restore は best・last・initial・none のどれかにしてください")
    lim.setdefault("max_turns_per_round", 5)
    lim.setdefault("continue_max", 2)
    lim.setdefault("retry_max", 1)
    lim.setdefault("max_files", 10)
    lim.setdefault("read_max_chars", 20000)
    scan = d.get("scan") or {}
    _fail(problems)
    return LoopDef(
        path=path.resolve(), raw=d, name=str(d.get("name") or path.stem), backend=d.get("backend"), goal=goal,
        constraints=[str(x) for x in (task.get("constraints") or [])], workspace=ws, context_files=files,
        resend_before_edit=bool(ctx.get("resend_before_edit", True)),
        omit_unchanged=ctx.get("same_chat_unchanged", "omit") == "omit",
        write_allow=allow, write_protect=protect, write_delete=bool(w.get("delete", False)), content_deny=deny,
        read_allow=read_allow, read_max_per_round=int(rd.get("max_per_round", 5)), commands=commands,
        python_utf8=bool(run.get("python_utf8", True)), encoding=enc, success=success, metric=metric,
        same_failure_by=sf, stop=st, feedback=fb, chat=chat, masking=masking, restore=restore, limits=lim,
        scan_exclude=SCAN_EXCLUDE + list(scan.get("exclude") or []))


# ---------------------------------------------------------------- コマンドの解決

def resolve_exe(name: str, workspace: Path) -> str | None:
    """argv[0] を PATH だけから探す（カレントディレクトリは探さない。ワークスペースに置かれた python.exe を拾わないため）。
    パスで書かれていれば、そのまま（ワークスペースからの相対パスはワークスペースで解決する）。"""
    if any(c in name for c in "\\/:"):
        p = Path(name)
        if not p.is_absolute():
            p = workspace / p
        return str(p) if p.is_file() else None
    exts = [""] if Path(name).suffix else [e.lower() for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";") if e]
    for d in os.environ.get("PATH", "").split(os.pathsep):
        if not d.strip() or not Path(d).is_absolute():
            continue
        for e in exts:
            cand = Path(d) / (name + e)
            if cand.is_file():
                try:
                    if Path(os.path.realpath(cand)).is_relative_to(workspace):
                        continue  # ワークスペースの中にある PATH の項目は使わない
                except ValueError:
                    pass
                return str(cand)
    return None


# ---------------------------------------------------------------- 検証（llmc loop validate）

def check(defn: LoopDef, cfg, prof: dict) -> list[str]:
    """送信しない検証（3.2）。誤りは UsageError、注意は文の一覧で返す。"""
    problems, notes = [], []
    ws = defn.workspace
    for f in defn.context_files:
        p = ws / norm_path(f)
        if not p.is_file():
            problems.append(f"context.files の {f} がありません")
    for c in defn.commands:
        if c.argv and resolve_exe(c.argv[0], ws) is None:
            problems.append(f"コマンドが見つかりません: {c.argv[0]}")
        if c.cwd not in (".", "") and not (ws / norm_path(c.cwd)).is_dir():
            problems.append(f"cwd のフォルダがありません: {c.cwd}")
    _fail(problems)
    for f in defn.context_files:
        if matches(f, defn.write_allow) and defn.write_protect and matches(f, defn.write_protect):
            notes.append(f"{f} は write.allow と write.protect の両方に当たります（protect を優先し、書き込みません）")
    limit = int(prof["limits"]["max_output_chars"])
    for f in defn.context_files:
        if matches(f, defn.write_allow) and not matches(f, defn.write_protect):
            p = ws / norm_path(f)
            try:
                n = len(p.read_bytes().decode("utf-8", "replace"))
            except OSError:
                continue
            if n > limit:
                notes.append(f"{f} は {n:,} 文字で、1 回の回答で書き返せる大きさ（{limit:,} 文字）を超えます。書き換えはできません（spec-loop 6.4）")
            if matches(f, WARN_WRITABLE):
                notes.append(f"{f} は、書き込みを許すと実行の設定やコードを変えられるファイルです（spec-file-protocol 8.3）")
    risky = [s for s in WARN_SAMPLES if matches(s, defn.write_allow) and not matches(s, defn.write_protect)]
    if risky:
        notes.append("write.allow が、実行の設定やコードになるファイル（" + ", ".join(sorted({Path(s).name for s in risky})[:6])
                     + " など）に当たります。必要なければ狭めてください（spec-file-protocol 8.3）")
    if any(p.lower().endswith(CODE_EXT) or p.endswith("**") or p.endswith("/") for p in defn.write_allow):
        notes.append("AI が書いたコードを実行するループです。作業用の複製（git worktree など）で動かすことを勧めます（spec-security 7.4）")
    return notes


# ---------------------------------------------------------------- 承認（3.3）

def masking_files(defn: LoopDef, cfg) -> dict:
    if isinstance(defn.masking, str) and defn.masking != "default":
        p = cfg.paths.masking / f"{defn.masking}.yaml"
        try:
            return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()}
        except OSError:
            raise E.UsageError(f"マスキングの規則 {defn.masking} がありません（{p.name}）") from None
    return {}


def approval_hash(defn: LoopDef, cfg) -> str:
    # task（依頼の文面）と name 以外のすべて。評価・停止・上限も、何が実行され書き込まれ送られるかを変えうるため含める
    scope = {k: v for k, v in defn.raw.items() if k not in ("task", "name")}
    scope.update({"workspace": str(defn.workspace).lower(), "masking_files": masking_files(defn, cfg)})
    b = json.dumps(scope, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(b).hexdigest()


def _approval_file(cfg, h: str) -> Path:
    return cfg.paths.approvals / "loop" / f"{h[:32]}.json"


def is_approved(defn: LoopDef, cfg) -> bool:
    h = approval_hash(defn, cfg)
    try:
        return json.loads(_approval_file(cfg, h).read_text(encoding="utf-8")).get("hash") == h
    except (OSError, ValueError):
        return False


def record_approval(defn: LoopDef, cfg) -> str:
    import time
    from ..security.acl import ensure_private_dir
    h = approval_hash(defn, cfg)
    ensure_private_dir(cfg.paths.approvals)
    p = _approval_file(cfg, h)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"hash": h, "name": defn.name, "at": time.time()}, ensure_ascii=False), encoding="utf-8")
    return h


def describe(defn: LoopDef) -> str:
    """承認の画面に示す内容（何を実行し、何を書けるか、何を送るか）。"""
    lines = [f"ループ定義: {defn.name}", f"ワークスペース: {defn.workspace}", "実行するコマンド:"]
    lines += [f"  - {c.label()}（{c.timeout_s:g} 秒まで、場所 {c.cwd}）" for c in defn.commands]
    lines.append("書き込みを許すパス: " + ", ".join(defn.write_allow))
    if defn.write_protect:
        lines.append("変更禁止: " + ", ".join(defn.write_protect))
    if defn.write_delete:
        lines.append("削除: 許す")
    lines.append("送るファイル: " + (", ".join(defn.context_files) or "なし"))
    if defn.read_allow:
        lines.append("AI が読めるパス: " + ", ".join(defn.read_allow))
    lines.append(f"マスキング: {defn.masking if isinstance(defn.masking, str) else '内蔵の規則に追加あり'}")
    return "\n".join(lines)
