"""送らないファイル（spec-security 4.7 が原本）。"""
from __future__ import annotations

import fnmatch
from pathlib import PurePath

# `**/` で始まる名前の形と、`/` で終わるディレクトリの形（spec-file-protocol 8.2 の文法）
SECRET_PATTERNS = [
    "**/.env", "**/.env.*", "**/*.pem", "**/*.key", "**/*.pfx", "**/*.p12", "**/*.jks", "**/*.keystore", "**/*.ppk",
    "**/id_rsa*", "**/id_ed25519*", "**/id_ecdsa*", "**/*.kdbx", "**/credentials*.json", "**/secrets*.yaml",
    "**/secrets*.yml", "**/*.tfvars", "**/*.tfstate", "**/*.tfstate.backup", "**/.aws/", "**/.ssh/", "**/.kube/config",
    "**/.docker/config.json", "**/.git-credentials", "**/.npmrc", "**/.pypirc", "**/.netrc", "**/_netrc", "**/.pgpass",
]


def _match(parts: list[str], pat: str) -> bool:
    body = pat[3:] if pat.startswith("**/") else pat
    if body.endswith("/"):  # ディレクトリとその中のすべて
        d = body[:-1].lower()
        return d in parts[:-1]
    segs = body.lower().split("/")
    n = len(segs)
    for i in range(len(parts) - n + 1):
        if all(fnmatch.fnmatchcase(parts[i + j], segs[j]) for j in range(n)) and i + n == len(parts):
            return True
    return False


def is_secret_file(path: str | PurePath, allow: list[str] | None = None) -> bool:
    parts = [p.lower() for p in PurePath(str(path).replace("\\", "/")).parts if p not in ("/", "\\")]
    if not parts:
        return False
    if allow and any(_match(parts, a if a.startswith("**/") else "**/" + a) for a in allow):
        return False
    return any(_match(parts, p) for p in SECRET_PATTERNS)
