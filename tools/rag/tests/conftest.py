"""Repo root on the search path, so that ``import tools.rag`` works without ``python -m pytest`` too."""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
