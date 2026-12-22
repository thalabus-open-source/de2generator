"""The .env loader (utils.envfile): parsing, precedence of the environment, the off switch."""

import os
import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from utils.envfile import load_env_file, parse_env_file  # noqa: E402


def test_parse_handles_comments_export_quotes_and_inline_comments():
    text = ("# comment\n\nA=1\nexport B = two words \nC=\"q # not a comment\"\nD='x'\n"
            "E=value # comment\nF=a#b\nnot a line\n=novalue\n")
    assert parse_env_file(text) == {"A": "1", "B": "two words", "C": "q # not a comment", "D": "x",
                                    "E": "value", "F": "a#b"}


def test_the_environment_wins_and_the_count_is_the_new_variables(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("DE2_T_ONE=file\nDE2_T_TWO=file\n", encoding="utf-8-sig")
    monkeypatch.delenv("DE2_DOTENV", raising=False)
    monkeypatch.delenv("DE2_T_ONE", raising=False)
    monkeypatch.setenv("DE2_T_TWO", "shell")
    assert load_env_file(path) == 1
    assert (os.environ["DE2_T_ONE"], os.environ["DE2_T_TWO"]) == ("file", "shell")
    monkeypatch.delenv("DE2_T_ONE")


def test_the_switch_and_a_missing_file_load_nothing(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("DE2_T_THREE=file\n", encoding="utf-8")
    monkeypatch.setenv("DE2_DOTENV", "0")
    assert load_env_file(path) == 0
    monkeypatch.delenv("DE2_DOTENV")
    assert load_env_file(tmp_path / "missing.env") == 0
