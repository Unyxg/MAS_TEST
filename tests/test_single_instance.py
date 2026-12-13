"""A second copy of the bridge brings the first one to the front instead of opening."""
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PyQt6.QtWidgets import QApplication  # noqa: E402

from single_instance import SingleInstance, instance_key  # noqa: E402

app = QApplication.instance() or QApplication([])


def test_second_copy_activates_the_first():
    key = f"masqa-test-{uuid.uuid4().hex[:8]}"
    first, second = SingleInstance(key), SingleInstance(key)
    try:
        assert first.claim()
        assert first.listen()
        activated = []
        first.activated.connect(lambda: activated.append(True))
        assert not second.claim()
        assert second.notify_other()
        deadline = time.monotonic() + 3
        while not activated and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        assert activated
    finally:
        first.release()
        second.release()


def test_free_again_after_the_first_copy_closes():
    key = f"masqa-test-{uuid.uuid4().hex[:8]}"
    first = SingleInstance(key)
    assert first.claim() and first.listen()
    first.release()
    second = SingleInstance(key)
    try:
        assert second.claim()
    finally:
        second.release()


def test_demo_copy_has_its_own_key():
    assert instance_key(demo=True) != instance_key(demo=False)
