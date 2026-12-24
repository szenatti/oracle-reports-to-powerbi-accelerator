from __future__ import annotations

import json
from pathlib import Path

import pytest

from ora2pbi.state import InvalidTransition, WorkItemStore, WorkStatus


def test_work_item_state_machine(tmp_path: Path) -> None:
    path = tmp_path / "output" / ".migration-state.json"
    store = WorkItemStore(path)

    with pytest.raises(InvalidTransition, match="in_progress"):
        store.complete("RPT-0001", "discover")

    assert store.claim("RPT-0001", "discover")["status"] == WorkStatus.IN_PROGRESS
    assert store.fail("RPT-0001", "discover", "synthetic failure")["status"] == WorkStatus.FAILED
    with pytest.raises(InvalidTransition, match="failed"):
        store.claim("RPT-0001", "discover")
    assert store.reset("RPT-0001", "discover")["status"] == WorkStatus.PENDING
    assert store.claim("RPT-0001", "discover")["status"] == WorkStatus.IN_PROGRESS
    assert store.complete("RPT-0001", "discover")["status"] == WorkStatus.DONE

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["items"]["RPT-0001:discover"]["status"] == "done"
