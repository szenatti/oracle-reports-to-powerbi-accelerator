"""CI guard: check every tracked file with the same rules as the pre-commit hook."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from ora2pbi.security_hook import main  # noqa: E402

code = main(all_files=True)
if code == 0:
    print("Customer-data guard passed")
raise SystemExit(code)
