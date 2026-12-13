"""Unpublished results survive closing the bridge."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import autosave  # noqa: E402
from qa_session import BLOCKED, FAILED, PASSED, EvidenceItem  # noqa: E402
from qa_session import TestPoint as Point, TestSession as Session, TestStep as Step  # noqa: E402


def _session(steps=3):
    point = Point(74101, 4101, "Create a new order", plan_id=101, suite_id=203)
    return Session(point, [Step(i + 1, i + 1, f"{i + 2:08x}", str(i + 1), f"step {i + 1}") for i in range(steps)])


def test_round_trip(tmp_path):
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"png")
    session = _session()
    session.set_step_outcome(0, PASSED)
    session.set_step_outcome(1, FAILED, "Error dialog\nGeneralException")
    session.set_step_outcome(2, BLOCKED, "Licence server down")
    session.evidence.append(EvidenceItem(shot, "screenshot", 2, "00000003", attach=False))
    session.bugs.append({"id": 9, "url": "https://x/9", "title": "Crash"})
    autosave.save(tmp_path / "autosave", session, "overall comment")

    data = autosave.find(tmp_path / "autosave", 74101)
    fresh = _session()
    assert autosave.apply(fresh, data) == []
    assert [s.outcome for s in fresh.steps] == [PASSED, FAILED, BLOCKED]
    assert fresh.steps[1].comment == "Error dialog\nGeneralException"
    assert fresh.evidence[0].path == shot and fresh.evidence[0].attach is False  # unticked stays unticked
    assert fresh.bugs[0]["id"] == 9 and data["result_comment"] == "overall comment"
    assert "1 of 3" not in autosave.summary(data) and "3 of 3 steps marked" in autosave.summary(data)


def test_edited_test_case_and_missing_files_are_reported(tmp_path):
    session = _session(3)
    session.set_step_outcome(2, PASSED)
    session.evidence.append(EvidenceItem(tmp_path / "gone.png", "screenshot"))
    autosave.save(tmp_path, session)
    fresh = _session(2)  # step 3 was deleted from the test case meanwhile
    notes = autosave.apply(fresh, autosave.find(tmp_path, 74101))
    assert any("Step 3" in n for n in notes) and any("gone.png" in n for n in notes)


def test_damaged_file_is_ignored(tmp_path):
    (tmp_path / "point1.json").write_text("{half", encoding="utf-8")
    (tmp_path / "point2.json").write_text(json.dumps({"version": 99}), encoding="utf-8")
    assert autosave.all_saved(tmp_path) == []
