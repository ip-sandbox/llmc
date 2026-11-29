"""マスキング（spec-security 4 章）。

1 つの文字列にかける手順（4.1）:
  1. すべての規則を元の文字列に当て、置き換える範囲を集める（順にかけない）
  2. その run の対応表にある元の値（4 文字以上）を、固定の文字列として探して範囲に足す
  3. 重なる・隣り合う範囲を和集合にする
  4. 後ろから順に伏せ字へ置き換える（同じ値には同じ伏せ字）
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import regex

from ..errors import SafetyStop, UsageError

TOKEN_RE = re.compile(r"@@LLMC-MASK-(\d{4,})@@")
LOOSE_TOKEN_RE = re.compile(r"@{0,2}LLMC-MASK-\d+@{0,2}")
PLACEHOLDER_PREFIX = "@@LLMC-MASK-"
UNTRUSTED_MAX_PATTERN = 200
UNTRUSTED_TIMEOUT_S = 1.0
REDETECT_MIN = 4
# 文脈で伏せる値（利用者名、パス、PC 名）。一度伏せても、文脈の無い場所では探し直さない（ふつうの語を伏せないため）。
# これらの規則は毎回すべての文字列に当たるので、探し直さなくても漏れない
CONTEXT_RULES = {"username", "userprofile", "workspace", "computername", "userdomain"}


class MaskTimeout(SafetyStop):
    code = "E_MASK_TIMEOUT"


class PlaceholderPresent(Exception):
    """元の文字列に伏せ字の形が元からある（4.4。その文字列は送らない）。"""


def token(n: int) -> str:
    return f"@@LLMC-MASK-{n:04d}@@"


# ---------------------------------------------------------------- 規則

@dataclass
class Rule:
    name: str
    kind: str                      # regex / key / literal
    pattern: object = None         # regex: コンパイル済み。literal: 文字列
    keywords: frozenset = frozenset()
    word: bool = False
    trusted: bool = True           # 作業リポジトリから来たものは False（長さと時間の上限）


DEFAULT_KEYWORDS = frozenset([
    "password", "passwd", "pwd", "passphrase", "secret", "token", "apikey", "accesskey", "privatekey",
    "clientsecret", "connectionstring", "dsn", "credential", "credentials",
])

DEFAULT_REGEX = [
    ("private-key", r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY(?: BLOCK)?-----(?:[\s\S]*?-----END (?:[A-Z]+ )*PRIVATE KEY(?: BLOCK)?-----|[\s\S]*\Z)", False),
    ("url-credential", r"://[^/:@\s]{1,64}:(?P<secret>[^@\s/]{1,128})@", False),
    ("bearer", r"\bbearer\s+(?P<secret>[A-Za-z0-9._~+/=-]{16,})", True),
    ("aws-key", r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b", False),
    ("jwt", r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?![A-Za-z0-9_-])", False),
    ("basic-auth", r"\bbasic\s+(?P<secret>[A-Za-z0-9+/]{12,}={0,2})", True),
    ("url-query-secret", r"[?&](?:access_token|token|api_key|apikey|key|sig|signature|password|secret|code)=(?P<secret>[^&\s#\"'<>]{6,})", True),
    ("github-token", r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})\b", False),
]


def compile_regex_rule(name: str, pattern: str, ignore_case: bool = False, trusted: bool = True) -> Rule:
    if not trusted and len(pattern) > UNTRUSTED_MAX_PATTERN:
        raise UsageError(f"マスキングの規則 {name} の正規表現が長すぎます（{UNTRUSTED_MAX_PATTERN} 文字まで）")
    if not trusted and "(?<" in pattern.replace("(?P<", ""):
        raise UsageError(f"マスキングの規則 {name} に後読みがあります。範囲は名前付きのグループ secret で示してください")
    try:
        c = regex.compile(pattern, regex.IGNORECASE if ignore_case else 0)
    except regex.error as e:
        raise UsageError(f"マスキングの規則 {name} の正規表現が誤っています: {e}") from None
    return Rule(name=name, kind="regex", pattern=c, trusted=trusted)


def builtin_rules(workspace: Path | None = None, env: dict | None = None) -> list[Rule]:
    rules = [compile_regex_rule(n, p, ic) for n, p, ic in DEFAULT_REGEX]
    rules.insert(1, Rule(name="assignment", kind="key", keywords=DEFAULT_KEYWORDS))
    env = os.environ if env is None else env
    prof = env.get("USERPROFILE")
    if prof and len(prof) >= 4:
        rules.append(Rule(name="userprofile", kind="literal", pattern=prof))
        rules.append(Rule(name="userprofile", kind="literal", pattern=prof.replace("\\", "/")))
    user = env.get("USERNAME")
    if user and len(user) >= 2:
        # 利用者名は、パスとアカウントの文脈でだけ伏せる（user・admin のような語だと、コードの中の語まで伏せてしまうため）
        u = regex.escape(user)
        pats = [r"(?:[\\/]Users[\\/]|/home/)(?P<secret>" + u + r")(?![A-Za-z0-9_.-])"]
        dom = env.get("USERDOMAIN")
        if dom:
            pats.append(r"(?<![A-Za-z0-9_-])" + regex.escape(dom) + r"\\(?P<secret>" + u + r")(?![A-Za-z0-9_.-])")
        rules += [compile_regex_rule("username", p, ignore_case=True) for p in pats]
    for k in ("COMPUTERNAME", "USERDOMAIN"):
        v = env.get(k)
        if v and len(v) >= 3:
            rules.append(Rule(name=k.lower(), kind="literal", pattern=v, word=True))
    if workspace is not None:
        ws = str(workspace)
        if len(ws.rstrip("\\/")) > 3:  # ドライブの直下（C:\）は伏せない
            rules.append(Rule(name="workspace", kind="literal", pattern=ws))
            rules.append(Rule(name="workspace", kind="literal", pattern=ws.replace("\\", "/")))
    return rules


def rules_from_yaml(d: dict, *, trusted: bool) -> list[Rule]:
    """利用者の `masking\\<名前>.yaml`（trusted）か、作業リポジトリの `add`（untrusted）の規則。"""
    out: list[Rule] = []
    for r in d.get("rules", []) or []:
        name = str(r.get("name") or "rule")
        if "regex" in r:
            out.append(compile_regex_rule(name, str(r["regex"]), bool(r.get("ignore_case")), trusted))
        elif "key" in r:
            kws = r["key"] if isinstance(r["key"], list) else [r["key"]]
            out.append(Rule(name=name, kind="key", keywords=frozenset(_norm_kw(k) for k in kws), trusted=trusted))
        else:
            raise UsageError(f"マスキングの規則 {name} に regex も key もありません")
    for lit in d.get("literals", []) or []:
        if isinstance(lit, dict):
            v, word = str(lit.get("value", "")), bool(lit.get("word"))
        else:
            v, word = str(lit), False
        if len(v) >= 2:
            out.append(Rule(name="literal", kind="literal", pattern=v, word=word, trusted=trusted))
    return out


def _norm_kw(k: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(k).lower())


# ---------------------------------------------------------------- key の規則（4.3）

_KEY = r"""(?P<key>"[A-Za-z_$][\w.\-$:]*"|'[A-Za-z_$][\w.\-$:]*'|[A-Za-z_$][\w.\-$:]*)"""
# キー = 値 / キー: 値 / "キー": "値" / キー=値; / set キー=値 / export キー=値 / $env:キー = "値"
KV_RE = re.compile(r"(?:(?<=^)|(?<=[\s;,{(\[]))(?:set\s+|export\s+)?" + _KEY + r"\s*(?::|=)\s*", re.M | re.I)
CLI_RE = re.compile(r"(?:(?<=^)|(?<=\s))--(?P<key>[A-Za-z][\w\-]*)(?:=|\s+)", re.M)
_DELIMS = {",", ";", "}", "]", "\n", "\r"}
_SKIP_VALUES = {"true", "false", "null", "none", "yes", "no", "~"}
_VARREF = re.compile(r"^(\$\{.*\}|\$\(.*\)|%[^%]+%|\$env:\S+)$", re.I)


def key_words(key: str) -> list[str]:
    k = key.strip("\"'")
    if k.lower().startswith("$env:"):
        k = k[5:]
    k = k.lstrip("$")
    k = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", k)
    return [w.lower() for w in re.split(r"[_\-.\s:]+", k) if w]


def key_matches(key: str, keywords: frozenset) -> bool:
    ws = key_words(key)
    for i in range(len(ws)):
        for n in (1, 2, 3):
            if i + n <= len(ws) and "".join(ws[i:i + n]) in keywords:
                return True
    return False


def value_span(text: str, start: int) -> tuple[int, int] | None:
    """値の範囲（引用符の中、または区切りの手前まで）。"""
    if start >= len(text):
        return None
    q = text[start]
    if q in "\"'":
        end = text.find(q, start + 1)
        nl = text.find("\n", start + 1)
        if end == -1 or (nl != -1 and nl < end):
            return None
        return start + 1, end
    i = start
    if text.startswith(("${", "$(", "%"), start):  # 変数の参照は、閉じるまでを 1 つの値にする（中の } で切らない）
        close = {"$": "}", "(": ")", "%": "%"}
        c = close["(" if text[start + 1:start + 2] == "(" else ("%" if q == "%" else "$")]
        j = text.find(c, start + (1 if q == "%" else 2))
        if j != -1 and "\n" not in text[start:j]:
            i = j + 1
    while i < len(text):
        c = text[i]
        if c in _DELIMS:
            break
        if c == "#" and i > start and text[i - 1] in " \t":
            break
        i += 1
    s, e = start, i
    while e > s and text[e - 1] in " \t":
        e -= 1
    return (s, e) if e > s else None


def worth_masking(v: str) -> bool:
    v = v.strip()
    if len(v) <= 3:
        return False
    if v.lower() in _SKIP_VALUES:
        return False
    if re.fullmatch(r"[-+]?\d+(\.\d+)?", v):
        return False
    if _VARREF.match(v):
        return False
    if TOKEN_RE.fullmatch(v):
        return False
    return True


def key_spans(text: str, keywords: frozenset) -> list[tuple[int, int]]:
    out = []
    for rx in (KV_RE, CLI_RE):
        for m in rx.finditer(text):
            if not key_matches(m.group("key"), keywords):
                continue
            sp = value_span(text, m.end())
            if sp and worth_masking(text[sp[0]:sp[1]]):
                out.append(sp)
    return out


# ---------------------------------------------------------------- 対応表（4.5）

@dataclass
class Entry:
    token: str
    value: str
    rule: str
    sources: set = field(default_factory=set)


class MaskTable:
    """伏せ字と元の値の対応。同じ値には同じ伏せ字（4.4）。"""

    def __init__(self):
        self.by_value: dict[str, Entry] = {}
        self.by_token: dict[str, Entry] = {}
        self.start = 0   # 振る番号の始まり（/resume で、前の会話の伏せ字と重ならないように。spec-tui 6.1）

    def __len__(self) -> int:
        return len(self.by_value)

    def get_or_add(self, value: str, rule: str, source: str) -> Entry:
        e = self.by_value.get(value)
        if e is None:
            e = Entry(token=token(self.start + len(self.by_value) + 1), value=value, rule=rule)
            self.by_value[value] = e
            self.by_token[e.token] = e
        e.sources.add(source)
        return e

    def to_json(self) -> bytes:
        return json.dumps([{"token": e.token, "value": e.value, "rule": e.rule, "sources": sorted(e.sources)}
                           for e in self.by_value.values()], ensure_ascii=False).encode("utf-8")

    @classmethod
    def from_json(cls, b: bytes) -> "MaskTable":
        t = cls()
        for d in json.loads(b.decode("utf-8")):
            e = Entry(token=d["token"], value=d["value"], rule=d["rule"], sources=set(d["sources"]))
            t.by_value[e.value] = e
            t.by_token[e.token] = e
        return t

    def save(self, path: Path) -> None:
        from .dpapi import protect
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(protect(self.to_json()))

    @classmethod
    def load(cls, path: Path) -> "MaskTable":
        from .dpapi import unprotect
        return cls.from_json(unprotect(path.read_bytes()))


# ---------------------------------------------------------------- 本体

@dataclass
class MaskResult:
    text: str
    count: int
    rules: dict          # 規則の名前 → 置き換えた数（ログと --dry-run の表示用。値は持たない）


class Masker:
    def __init__(self, rules: list[Rule], table: MaskTable | None = None):
        self.rules = rules
        self.table = table if table is not None else MaskTable()

    def spans(self, text: str) -> list[tuple[int, int, str]]:
        found: list[tuple[int, int, str]] = []
        for r in self.rules:
            if r.kind == "regex":
                kw = {} if r.trusted else {"timeout": UNTRUSTED_TIMEOUT_S}
                try:
                    for m in r.pattern.finditer(text, **kw):
                        if "secret" in r.pattern.groupindex and m.group("secret") is not None:
                            s, e = m.span("secret")
                        else:
                            s, e = m.span()
                        if e > s:
                            found.append((s, e, r.name))
                except TimeoutError:
                    raise MaskTimeout(f"マスキングの規則 {r.name} の照合が {UNTRUSTED_TIMEOUT_S} 秒で終わりませんでした。送信を止めます") from None
            elif r.kind == "key":
                found += [(s, e, r.name) for s, e in key_spans(text, r.keywords)]
            elif r.kind == "literal":
                found += [(s, e, r.name) for s, e in literal_spans(text, r.pattern, r.word, ignore_case=True)]
        # 一度伏せた値の再検出（4.1 の手順 2）
        for v, ent in list(self.table.by_value.items()):
            if len(v) >= REDETECT_MIN and not (set(ent.rule.split("+")) & CONTEXT_RULES):
                found += [(s, e, "seen") for s, e in literal_spans(text, v, False, ignore_case=False)]
        return found

    def collect(self, text: str, source: str) -> None:
        """1 段目: 規則に当たった値を対応表に登録する（置き換えない）。送る部分をすべて collect してから mask すると、
        後の部分で見つかった値が、先の部分にキーの文脈なしで出ていても伏せられる（部分をまたいだ漏れを防ぐ）。"""
        if PLACEHOLDER_PREFIX in text:
            raise PlaceholderPresent()
        for s, e, name in self.spans(text):
            if name != "seen" and e > s:
                self.table.get_or_add(text[s:e], name, source)

    def mask(self, text: str, source: str) -> MaskResult:
        if PLACEHOLDER_PREFIX in text:
            raise PlaceholderPresent()
        found = self.spans(text)
        if not found:
            return MaskResult(text, 0, {})
        found.sort()
        merged: list[list] = []
        for s, e, name in found:
            if merged and s <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], e)
                merged[-1][2].add(name)
            else:
                merged.append([s, e, {name}])
        counts: dict[str, int] = {}
        out = text
        for s, e, names in reversed(merged):
            value = text[s:e]
            name = sorted(names)[0] if len(names) == 1 else "+".join(sorted(names))
            ent = self.table.get_or_add(value, name, source)
            out = out[:s] + ent.token + out[e:]
            for n in names:
                counts[n] = counts.get(n, 0) + 1
        return MaskResult(out, len(merged), counts)


def literal_spans(text: str, value: str, word: bool, ignore_case: bool) -> list[tuple[int, int]]:
    if not value:
        return []
    flags = re.I if ignore_case else 0
    pat = re.escape(value)
    if word:
        pat = r"(?<![A-Za-z0-9_])" + pat + r"(?![A-Za-z0-9_])"
    return [m.span() for m in re.finditer(pat, text, flags)]


def find_tokens(text: str) -> tuple[list[str], list[str]]:
    """回答の中の伏せ字。正しい形と、形の崩れたもの（E_MASK_MALFORMED の材料。4.4）。"""
    good = TOKEN_RE.findall(text)
    bad = [m.group(0) for m in LOOSE_TOKEN_RE.finditer(text) if not TOKEN_RE.fullmatch(m.group(0))]
    return [f"@@LLMC-MASK-{g}@@" for g in good], bad
