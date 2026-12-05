"""エラーと終了コードの原本（spec-shell-integration 4 章）。

表を変えるときは、spec-shell-integration の表も同じに変える。
"""
from __future__ import annotations

import enum


class Exit(enum.IntEnum):
    OK = 0
    ERROR = 1
    USAGE = 2
    BUSY = 3
    LOGIN_REQUIRED = 10
    RATE_LIMITED = 11
    LOCAL_LIMIT = 12
    SITE_ERROR = 13
    TIMEOUT = 14
    BROWSER_CRASHED = 15
    INPUT_TOO_LARGE = 16
    NEEDS_APPROVAL = 20
    NEEDS_HUMAN = 21
    NOT_ALLOWED = 22
    EXISTS = 23
    MISSING_MODULE = 24
    PROTOCOL_ERROR = 30
    CONVERT_FAILED = 31
    TOO_LARGE = 32
    LOOP_STOPPED = 33
    SAFETY_STOP = 34
    CANCELLED = 130

    @property
    def status(self) -> str:
        """`--json` の status。"""
        return self.name.lower()


class LlmcError(Exception):
    """llmc のエラーの基底。`code` はエラーの名前（英語）、`message` は利用者に示す日本語の文。"""

    exit: Exit = Exit.ERROR
    code: str = "Error"

    def __init__(self, message: str, *, stage: str | None = None, detail: dict | None = None):
        super().__init__(message)
        self.message = message
        self.stage = stage
        self.detail = detail or {}

    def to_json(self) -> dict:
        d = {"code": self.code, "message": self.message}
        if self.stage:
            d["stage"] = self.stage
        return d


def _err(name: str, exit_code: Exit, doc: str):
    cls = type(name, (LlmcError,), {"exit": exit_code, "code": name, "__doc__": doc})
    return cls


# 使い方・設定
UsageError = _err("UsageError", Exit.USAGE, "引数・設定・定義の誤り")
Busy = _err("Busy", Exit.BUSY, "別の llmc が動いている（spec-runtime 3 章）")
NotAllowed = _err("NotAllowed", Exit.NOT_ALLOWED, "config.yaml で許していない機能・サイト（spec-security 9 章）")
NeedsApproval = _err("NeedsApproval", Exit.NEEDS_APPROVAL, "非対話で承認が要る")
NeedsHuman = _err("NeedsHuman", Exit.NEEDS_HUMAN, "非対話で人が送信する方式を使おうとした")
InputTooLarge = _err("InputTooLarge", Exit.INPUT_TOO_LARGE, "送る前に上限を超えた（E_PROMPT_TOO_LARGE）")
SafetyStop = _err("SafetyStop", Exit.SAFETY_STOP, "安全のために止めた")
Cancelled = _err("Cancelled", Exit.CANCELLED, "利用者が取り消した")

# ブラウザとサイト（spec-browser-driver 2.4）
LoginRequired = _err("LoginRequired", Exit.LOGIN_REQUIRED, "ログインが要る")
RateLimited = _err("RateLimited", Exit.RATE_LIMITED, "サイトの利用の上限")
LocalLimit = _err("LocalLimit", Exit.LOCAL_LIMIT, "llmc の送信の上限（NFR-14）")
SiteError = _err("SiteError", Exit.SITE_ERROR, "画面の操作の失敗（下の各エラーの基底）")
TimeoutError_ = _err("Timeout", Exit.TIMEOUT, "時間切れ")
BrowserCrashed = _err("BrowserCrashed", Exit.BROWSER_CRASHED, "ブラウザかページが異常終了した")


def _site(name: str, doc: str):
    return type(name, (SiteError,), {"code": name, "__doc__": doc})


SelectorMissing = _site("SelectorMissing", "必要な要素が見つからない（画面の変更の可能性）")
InputRejected = _site("InputRejected", "入力が反映されない")
NotSent = _site("NotSent", "送信を確認できない")
GenerationFailed = _site("GenerationFailed", "画面にエラーが表示された")
SiteBusy = _site("SiteBusy", "停止の後、送信できない状態が続く")
ModeMismatch = _site("ModeMismatch", "サイトのモードが設定と違う")
ProfileInUse = _site("ProfileInUse", "プロファイルを残った Edge が使っている")
InputBusy = _site("InputBusy", "入力欄に利用者の入力がある（spec-runtime 4.3）")
NoCodeBlock = _err("NoCodeBlock", Exit.PROTOCOL_ERROR, "--extract code で、回答にコードブロックが無い")
Exists = _err("Exists", Exit.EXISTS, "出力が既にある（E_EXISTS）")
ConvertFailed = _err("ConvertFailed", Exit.CONVERT_FAILED, "変換の作り直しを使い切った")
ProtocolError = _err("ProtocolError", Exit.PROTOCOL_ERROR, "回答の書式の誤りが直らなかった")
TooLarge = _err("TooLarge", Exit.TOO_LARGE, "出力の上限を超えた（E_TOO_LARGE）")
WriteError = _err("WriteError", Exit.ERROR, "書き込みに失敗した（すべて元に戻した）")
DaemonError = _err("DaemonError", Exit.ERROR, "常駐プロセス（spec-runtime 12 章）を起動できない・やり取りに失敗した")
PruneFailed = _err("PruneFailed", Exit.ERROR, "llmc runs prune で一部を消せなかった（ほかのプログラムが開いている、など）")
LoopStopped = _err("LoopStopped", Exit.LOOP_STOPPED, "ループが目標に届かずに止まった（stop_reason に理由）")


# 警告（ログと --json の warnings に入れる。止めない）
class W(str, enum.Enum):
    RELOGIN = "W_RELOGIN"
    STDIN_LOSSY = "W_STDIN_LOSSY"
    OUTPUT_UNENCODABLE = "W_OUTPUT_UNENCODABLE"
    NO_COPY_BUTTON = "W_NO_COPY_BUTTON"
    COPY_TEXT_ONLY = "W_COPY_TEXT_ONLY"
    TID_NOT_FOUND = "W_TID_NOT_FOUND"
