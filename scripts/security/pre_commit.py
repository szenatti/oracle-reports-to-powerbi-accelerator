"""Invoke the installed ora2pbi pre-commit guard from a repository checkout."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from ora2pbi.security_hook import main  # noqa: E402

raise SystemExit(main())
