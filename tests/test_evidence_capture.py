"""Evidence that does not show the application is never saved; saving reports progress."""
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evidence_capture import EvidenceBlocked, EvidenceRecorder  # noqa: E402

REGION = {"left": 0, "top": 0, "width": 64, "height": 48}


def _recorder(tmp_path, check=None):
    return EvidenceRecorder(lambda: REGION, output_dir=tmp_path, fps=8, frame_check=check)


def _with_frames(recorder, count):
    ok, buf = cv2.imencode(".jpg", np.zeros((48, 64, 3), dtype=np.uint8))
    recorder._frames = [buf.tobytes()] * count
    recorder._frame_size = (64, 48)
    recorder._started_at, recorder._stopped_at = 0.0, count / 8


def test_screenshot_refused_when_the_application_is_covered(tmp_path):
    recorder = _recorder(tmp_path, check=lambda region: "Notepad covers the application")
    with pytest.raises(EvidenceBlocked, match="Notepad"):
        recorder.screenshot("x")
    assert list(tmp_path.iterdir()) == []


def test_recording_with_no_visible_frame_is_not_saved(tmp_path):
    recorder = _recorder(tmp_path)
    recorder.skipped_frames, recorder.last_blocked_reason = 40, "the application is minimised"
    with pytest.raises(EvidenceBlocked, match="never visible"):
        recorder.save_mp4("x")


def test_skipped_time_is_left_out_of_playback(tmp_path):
    recorder = _recorder(tmp_path)
    _with_frames(recorder, 16)  # 2 s recorded ...
    recorder._stopped_at = 6.0  # ... over 6 s, of which 4 s were hidden
    recorder._skipped_seconds = 4.0
    assert recorder._frame_duration_ms(16) == 125  # 8 fps playback, not stretched to 6 s


def test_mp4_save_reports_progress(tmp_path):
    recorder = _recorder(tmp_path)
    _with_frames(recorder, 10)
    calls = []
    path = recorder.save_mp4("clip", progress=lambda done, total: calls.append((done, total)))
    assert path.suffix == ".mp4" and path.stat().st_size > 0
    assert calls[-1] == (10, 10) and len(calls) == 10


def test_broken_check_does_not_stop_evidence(tmp_path):
    def broken(region):
        raise OSError("gone")

    assert _recorder(tmp_path, check=broken)._blocked(REGION) is None
