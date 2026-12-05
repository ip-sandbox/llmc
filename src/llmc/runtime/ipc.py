"""常駐プロセスとのやり取りの形式（spec-runtime 12.4）。Windows の API を使わない（テストをどの OS でも動かすため）。

1 つのメッセージ = 4 バイトの長さ（リトルエンディアン）＋ UTF-8 の JSON。上限 16 MB。
- クライアント → 常駐: `{"id": n, "op": "...", "args": {...}}`、取り消しは `{"op": "cancel"}`
- 常駐 → クライアント: 途中経過 `{"id": n, "event": "progress", ...}`、結果 `{"id": n, "ok": true, "result": ...}`、
  エラー `{"id": n, "ok": false, "error": {"code", "message", "stage", "detail"}}`

どちらの側もスレッドを使わない。読む前に `available()` で届いているかを見て、届いていなければ別のことをする
（同期のパイプのハンドルでは、読みと書きを別のスレッドから同時に行うと、互いに待ち合って止まるため）。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Protocol

from .. import errors as E

PROTO = 1
MAX_FRAME = 16 * 1024 * 1024


class ChannelClosed(Exception):
    """相手がいなくなった（パイプが切れた）。"""


class Channel(Protocol):
    def read_exact(self, n: int) -> bytes: ...
    def write(self, data: bytes) -> None: ...
    def available(self) -> int: ...
    def close(self) -> None: ...


def send_msg(ch: Channel, obj: dict) -> None:
    # ASCII で送る（画面の文字に対になっていないサロゲートがあっても、エンコードで落ちないため）
    data = json.dumps(obj, ensure_ascii=True).encode("ascii")
    if len(data) > MAX_FRAME:
        raise E.DaemonError("常駐プロセスへのメッセージが大きすぎます")
    ch.write(len(data).to_bytes(4, "little") + data)


def recv_msg(ch: Channel) -> dict:
    n = int.from_bytes(ch.read_exact(4), "little")
    if n > MAX_FRAME:
        raise ChannelClosed("メッセージの長さが上限を超えています")
    try:
        obj = json.loads(ch.read_exact(n).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ChannelClosed("メッセージを読めません") from None
    if not isinstance(obj, dict):
        raise ChannelClosed("メッセージの形が違います")
    return obj


def _registry() -> dict[str, type]:
    out = {}
    for v in vars(E).values():
        if isinstance(v, type) and issubclass(v, E.LlmcError):
            out[v.code] = v
    return out


def error_to_wire(e: E.LlmcError) -> dict:
    detail = e.detail or {}
    try:
        json.dumps(detail)
    except (TypeError, ValueError):
        detail = {}
    return {"code": e.code, "message": e.message, "stage": e.stage, "detail": detail}


def error_from_wire(d: dict) -> E.LlmcError:
    cls = _registry().get(str(d.get("code")), E.DaemonError)
    return cls(str(d.get("message") or "常駐プロセスでエラーが起きました"), stage=d.get("stage"), detail=d.get("detail") or {})


def build_id() -> str:
    """llmc のコードの版。ファイルの名前・大きさ・更新時刻から作る（編集可能な形で入れていると、版の番号が
    同じままコードが変わるため）。常駐プロセスと違えば、常駐プロセスを入れ替える（spec-runtime 12.3）。"""
    from .. import __version__
    root = Path(__file__).resolve().parents[1]
    h = hashlib.sha256(__version__.encode())
    for p in sorted(root.rglob("*")):
        if p.suffix in (".py", ".yaml") and "__pycache__" not in p.parts:
            try:
                st = p.stat()
            except OSError:
                continue
            h.update(f"{p.relative_to(root).as_posix()}:{st.st_size}:{st.st_mtime_ns}\n".encode())
    return h.hexdigest()[:16]


def pipe_name(sid: str, root: Path) -> str:
    """利用者とデータの置き場所ごとに 1 つ（LLMC_HOME を変えれば別の常駐プロセス・別のプロファイルになる）。"""
    tag = hashlib.sha256(str(root).lower().encode("utf-8")).hexdigest()[:8]
    return rf"\\.\pipe\llmc-{sid}-{tag}"
