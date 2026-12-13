"""
autosave.py - Unpublished test results survive closing (or a crash of) the bridge.

While a test is being executed, its step results, comments, evidence list and
bugs are written to ``<evidence folder>/autosave/point<id>.json`` a moment after
every change. When the bridge starts again - or the same test is opened again -
it offers to restore them. Publishing (or discarding) the results deletes the file.

The evidence files themselves already live in the evidence folder; only their
paths are stored.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from qa_session import EvidenceItem, TestPoint, TestSession

log = logging.getLogger(__name__)
VERSION = 1


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def _time(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def path_for(folder: Path, point_id: int) -> Path:
    return Path(folder) / f"point{int(point_id)}.json"


def to_dict(session: TestSession, result_comment: str = "") -> dict[str, Any]:
    return {
        "version": VERSION,
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "point": asdict(session.point),
        "started_at": _iso(session.started_at),
        "steps": [
            {
                "number": s.number, "action_path": s.action_path, "step_identifier": s.step_identifier,
                "action": s.action, "outcome": s.outcome, "comment": s.comment,
                "started_at": _iso(s.started_at), "completed_at": _iso(s.completed_at),
            }
            for s in session.steps
        ],
        "evidence": [
            {
                "path": str(e.path), "kind": e.kind, "step_number": e.step_number,
                "step_action_path": e.step_action_path, "attach": e.attach,
                "created_at": _iso(e.created_at), "uploaded_to": sorted(e.uploaded_to),
            }
            for e in session.evidence
        ],
        "bugs": session.bugs,
        "result_comment": result_comment,
    }


def save(folder: Path, session: TestSession, result_comment: str = "") -> Path:
    """Write the session's state (atomically: a half-written file never replaces a good one)."""
    target = path_for(folder, session.point.id)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(to_dict(session, result_comment), indent=1, default=str), encoding="utf-8")
    os.replace(temporary, target)
    return target


def discard(folder: Path, point_id: int) -> None:
    try:
        path_for(folder, point_id).unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        log.warning("Could not delete the saved results for point %s: %s", point_id, exc)


def load(path: Path) -> Optional[dict[str, Any]]:
    """The saved state, or None for a file that is not a readable autosave."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        log.warning("Ignoring unreadable saved results %s: %s", Path(path).name, exc)
        return None
    if not isinstance(data, dict) or data.get("version") != VERSION or not isinstance(data.get("point"), dict):
        return None
    return data


def find(folder: Path, point_id: int) -> Optional[dict[str, Any]]:
    path = path_for(folder, point_id)
    return load(path) if path.exists() else None


def all_saved(folder: Path) -> list[dict[str, Any]]:
    """Every saved session, most recent first."""
    found = [d for d in (load(p) for p in sorted(Path(folder).glob("point*.json"))) if d]
    return sorted(found, key=lambda d: d.get("saved_at") or "", reverse=True)


def point_of(data: dict[str, Any]) -> TestPoint:
    known = {f.name for f in fields(TestPoint)}
    return TestPoint(**{k: v for k, v in data["point"].items() if k in known})


def summary(data: dict[str, Any]) -> str:
    """'TC 4101 "Create a new order" - 5 of 21 steps marked, 3 evidence files, saved 14:32'."""
    steps = data.get("steps") or []
    marked = sum(1 for s in steps if s.get("outcome") not in (None, "", "Unspecified"))
    saved = _time(data.get("saved_at"))
    when = saved.astimezone().strftime("%d %b %H:%M") if saved else "earlier"
    point = data["point"]
    return (f"TC {point.get('test_case_id')} \"{point.get('title', '')}\" - {marked} of {len(steps)} steps marked, "
            f"{len(data.get('evidence') or [])} evidence file(s), saved {when}")


def apply(session: TestSession, data: dict[str, Any]) -> list[str]:
    """Put the saved results into a freshly loaded ``session``; returns notes about what could not be restored.

    Steps are matched by their Azure DevOps step path, so a test case edited in the meantime keeps
    the results of the steps that still exist."""
    notes: list[str] = []
    by_path = {s.action_path: s for s in session.steps}
    for saved in data.get("steps") or []:
        step = by_path.get(saved.get("action_path"))
        if step is None:
            if saved.get("outcome") not in (None, "", "Unspecified") or saved.get("comment"):
                notes.append(f"Step {saved.get('number')} no longer exists in the test case - its result was not restored.")
            continue
        step.outcome = saved.get("outcome") or step.outcome
        step.comment = saved.get("comment") or ""
        step.started_at = _time(saved.get("started_at"))
        step.completed_at = _time(saved.get("completed_at"))
    session.started_at = _time(data.get("started_at")) or session.started_at
    known_paths = {str(e.path) for e in session.evidence}
    for saved in data.get("evidence") or []:
        path = Path(saved.get("path", ""))
        if str(path) in known_paths:
            continue
        if not path.exists():
            notes.append(f"{path.name} is no longer in the evidence folder.")
            continue
        session.evidence.append(EvidenceItem(
            path, saved.get("kind") or "screenshot", saved.get("step_number"), saved.get("step_action_path"),
            bool(saved.get("attach", True)), _time(saved.get("created_at")) or datetime.now(timezone.utc),
            set(saved.get("uploaded_to") or []),
        ))
    known_bugs = {b.get("id") for b in session.bugs}
    session.bugs.extend(b for b in data.get("bugs") or [] if isinstance(b, dict) and b.get("id") not in known_bugs)
    return notes
