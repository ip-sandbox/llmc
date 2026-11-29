"""LLMC_HOME の扱い（spec-security 5.1.1）。Windows の API を使わないので、どの OS でも動く。"""
import os

import pytest

from llmc.errors import UsageError
from llmc.paths import Paths


def test_llmc_home_absolute(monkeypatch, tmp_path):
    monkeypatch.setenv("LLMC_HOME", str(tmp_path / "data"))
    p = Paths.default()
    assert p.root == tmp_path / "data"
    assert p.run_dir("ask", "X") == tmp_path / "data" / "runs" / "ask" / "X"
    assert p.history == tmp_path / "data" / "history"


def test_llmc_home_quoted(monkeypatch, tmp_path):
    monkeypatch.setenv("LLMC_HOME", f'"{tmp_path / "data"}"')
    assert Paths.default().root == tmp_path / "data"


@pytest.mark.parametrize("value", ["llmc-data", r".\llmc-data", "data/llmc"])
def test_llmc_home_relative_is_error(monkeypatch, value):
    monkeypatch.setenv("LLMC_HOME", value)
    with pytest.raises(UsageError, match="絶対パス"):
        Paths.default()


@pytest.mark.parametrize("value", [r"\\server\share\llmc", "//server/share/llmc"])
def test_llmc_home_network_is_error(monkeypatch, value):
    monkeypatch.setenv("LLMC_HOME", value)
    with pytest.raises(UsageError, match="ネットワーク"):
        Paths.default()


def test_default_without_llmc_home(monkeypatch, tmp_path):
    monkeypatch.delenv("LLMC_HOME", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert Paths.default().root == tmp_path / "llmc"


def test_empty_llmc_home_uses_default(monkeypatch, tmp_path):
    monkeypatch.setenv("LLMC_HOME", "")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert Paths.default().root == tmp_path / "llmc"
    assert os.environ["LLMC_HOME"] == ""
