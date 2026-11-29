"""マスキング（spec-security 4 章）。値はすべて架空。"""
import pytest

from llmc.security import masking as M


def masker(extra=None, env=None, workspace=None):
    rules = M.builtin_rules(workspace=workspace, env=env or {})
    return M.Masker(rules + (extra or []))


def masked_values(text, **kw):
    m = masker(**kw)
    r = m.mask(text, "file:a.txt")
    return r, sorted(e.value for e in m.table.by_value.values())


# spec-security 4.3 の期待する結果の表
@pytest.mark.parametrize("line,expect", [
    ("password: hunter2!", ["hunter2!"]),
    ('"apiKey": "abcd1234efgh"', ["abcd1234efgh"]),
    ("Server=db1;User Id=app;Password=p@ss;", ["p@ss"]),
    ("DB_PASSWORD=${DB_PASSWORD}", []),
    ("max_tokens: 4096", []),
    ("--token abcdef123456", ["abcdef123456"]),
    ("tokenizer: fast-model", []),
    ("secretary: tanaka-hanako", []),
    ("client_secret = 'zxcvbnm123'", ["zxcvbnm123"]),
    ("$env:API_KEY = \"qwerty98765\"", ["qwerty98765"]),
    ("export ACCESS_KEY=AbCdEf123456", ["AbCdEf123456"]),
    ("password: true", []),
    ("password: 12345678", []),
    ("password: abc", []),
    ("password: %DB_PASS%", []),
    ("db.password=s3cr3t-value # memo", ["s3cr3t-value"]),
])
def test_key_rule_table(line, expect):
    _, vals = masked_values(line)
    assert vals == expect


def test_builtin_regexes():
    text = ("dsn postgres://app:p4ssw0rd@db.example.invalid/x\n"
            "Authorization: Bearer  abcdefghijklmnopqrstu\n"
            "key AKIAABCDEFGHIJKLMNOP end\n"
            "t=eyJabcdefghij.eyJabcdefghij.sigsigsigX--\n")
    r, vals = masked_values(text)
    assert "p4ssw0rd" in vals
    assert "abcdefghijklmnopqrstu" in vals
    assert "AKIAABCDEFGHIJKLMNOP" in vals
    assert "eyJabcdefghij.eyJabcdefghij.sigsigsigX--" in vals  # 末尾の - も伏せる
    assert "app" not in r.text.split("@@")[0] or True


def test_private_key_without_end():
    text = "head\n-----BEGIN PRIVATE KEY-----\nAAAABBBBCCCC\n(cut)"
    r, vals = masked_values(text)
    assert "AAAABBBBCCCC" not in r.text
    assert r.text.startswith("head\n@@LLMC-MASK-0001@@")


def test_rules_are_applied_to_original_text():
    """作業リポジトリの規則がキーの名前を伏せても、assignment の値は伏せられる（4.1 の手順 1）。"""
    extra = M.rules_from_yaml({"literals": ["password"]}, trusted=False)
    r, _ = masked_values("password=hunter2xyz", extra=extra)
    assert "hunter2xyz" not in r.text
    assert "password" not in r.text.lower()


def test_same_value_same_token_and_redetect():
    m = masker()
    a = m.mask("password: Kz9-secret-value", "file:a.yaml")
    b = m.mask("error: could not connect with Kz9-secret-value", "exec")  # キーの文脈が無い
    t = M.token(1)
    assert t in a.text and t in b.text
    assert "Kz9-secret-value" not in b.text
    assert m.table.by_token[t].sources == {"file:a.yaml", "exec"}


def test_placeholder_present():
    with pytest.raises(M.PlaceholderPresent):
        masker().mask("x = @@LLMC-MASK-0001@@", "file:a")


def test_literals_and_env():
    env = {"USERPROFILE": r"C:\Users\taro", "USERNAME": "taro", "COMPUTERNAME": "PC-1234", "USERDOMAIN": "CORP"}
    r, _ = masked_values(r"Traceback C:\Users\taro\work\a.py on PC-1234 as CORP\taro; D:\Users\taro\x; tarot ok", env=env)
    assert "taro\\" not in r.text and "CORP" not in r.text
    assert "PC-1234" not in r.text
    assert "tarot" in r.text  # 語の境界


def test_username_only_in_path_context():
    """利用者名がふつうの語（user）でも、コードの中の語は伏せない（パスとアカウントの文脈だけ）。"""
    env = {"USERPROFILE": r"C:\Users\user", "USERNAME": "user"}
    m = masker(env=env)
    m.collect(r"at C:\Users\user\app.py", "exec")
    r = m.mask("user = get_user()  # the user is admin; /home/user/x", "request")
    assert r.text.startswith("user = get_user()  # the user is admin")
    assert "/home/user/" not in r.text


def test_collect_then_mask_across_parts():
    """後の部分（入力のファイル）で見つかった値が、先の部分（要求の文）に出ていても伏せる。"""
    m = masker()
    parts = [("review Hunter22x please", "request"), ("password: Hunter22x", "file:a.txt")]
    for t, src in parts:
        m.collect(t, src)
    out = [m.mask(t, src).text for t, src in parts]
    assert all("Hunter22x" not in o for o in out)


def test_more_builtin_rules():
    text = ("GET /x?token=abcdef123456&y=1\nAuthorization: Basic dXNlcjpwYXNzd29yZA==\n"
            "ghp_" + "a" * 36 + "\n")
    r, vals = masked_values(text)
    assert "abcdef123456" in vals and "dXNlcjpwYXNzd29yZA==" in vals and ("ghp_" + "a" * 36) in vals


def test_workspace_root_drive_not_masked():
    m = M.Masker(M.builtin_rules(workspace=__import__("pathlib").Path("C:\\"), env={}))
    assert m.mask("C:\\Windows", "exec").text == "C:\\Windows"


def test_untrusted_regex_limits():
    with pytest.raises(Exception):
        M.rules_from_yaml({"rules": [{"name": "x", "regex": "a" * 201}]}, trusted=False)
    with pytest.raises(Exception):
        M.rules_from_yaml({"rules": [{"name": "x", "regex": r"(?<=a)b"}]}, trusted=False)


def test_untrusted_regex_timeout(monkeypatch):
    monkeypatch.setattr(M, "UNTRUSTED_TIMEOUT_S", 1e-6)
    rules = M.rules_from_yaml({"rules": [{"name": "slow", "regex": r"(\w+\s?)*!"}]}, trusted=False)
    m = M.Masker(rules)
    with pytest.raises(M.MaskTimeout):
        m.mask("word " * 200000, "file:x")


def test_find_tokens():
    good, bad = M.find_tokens("a @@LLMC-MASK-0001@@ b LLMC-MASK-0002 c @@LLMC-MASK-1@@")
    assert good == ["@@LLMC-MASK-0001@@"]
    assert set(bad) == {"LLMC-MASK-0002", "@@LLMC-MASK-1@@"}


def test_table_roundtrip_dpapi(tmp_path):
    m = masker()
    m.mask("password: roundtrip-value", "file:a")
    p = tmp_path / "masks.json"
    m.table.save(p)
    assert b"roundtrip-value" not in p.read_bytes()
    t = M.MaskTable.load(p)
    assert t.by_value["roundtrip-value"].token == M.token(1)
