"""Loads the ``.env`` file of the project root into the process environment.

Minimal on purpose (no extra dependency): ``KEY=value`` lines, ``#`` comment lines, an optional
``export`` prefix, a value in matching single or double quotes, and ``#`` after a space ends an
unquoted value. A variable that is already set in the environment is never overwritten, so the
shell always wins over the file. Values are never logged, only the number of variables loaded.

``DE2_DOTENV=0`` switches the loader off (the tests do).
"""

import os
from pathlib import Path
from typing import Optional

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"
SWITCH_ENV = "DE2_DOTENV"


def parse_env_file(text: str) -> dict[str, str]:
    """The variables of an .env text; lines that are not ``KEY=value`` are ignored."""
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.removeprefix("export ").partition("=")
        key, value = key.strip(), value.strip()
        if not separator or not key.isidentifier():
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].rstrip()
        values[key] = value
    return values


def load_env_file(path: Optional[Path] = None) -> int:
    """Set the variables of the file that the environment does not have yet; returns their count."""
    if os.environ.get(SWITCH_ENV, "").strip().lower() in ("0", "false", "off", "no"):
        return 0
    path = path or ENV_FILE
    try:
        values = parse_env_file(path.read_text(encoding="utf-8-sig"))
    except OSError:
        return 0
    loaded = 0
    for key, value in values.items():
        if key not in os.environ:
            os.environ[key] = value
            loaded += 1
    return loaded


__all__ = ["ENV_FILE", "load_env_file", "parse_env_file"]
