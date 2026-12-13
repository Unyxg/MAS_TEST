"""A second copy of the bridge brings the first one to the front instead of opening."""
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PyQt6.QtWidgets import QApplication  # noqa: E402

from single_instance import SingleInstance, instance_key  # noqa: E402

app = QApplication.instance() or QApplication([])


FIRST_COPY = """
import sys, time
sys.path.insert(0, sys.argv[2])
from PyQt6.QtCore import QCoreApplication, QTimer
from single_instance import SingleInstance
app = QCoreApplication([])
first = SingleInstance(sys.argv[1])
assert first.claim() and first.listen()
first.activated.connect(lambda: app.exit(0))
QTimer.singleShot(20000, lambda: app.exit(3))
print("ready", flush=True)
sys.exit(app.exec())
"""


def test_second_copy_activates_the_first(tmp_path):
    """Two real processes, as when the tester starts the bridge a second time."""
    import subprocess

    key = f"masqa-test-{uuid.uuid4().hex[:8]}"
    script = tmp_path / "first_copy.py"
    script.write_text(FIRST_COPY, encoding="utf-8")
    root = str(Path(__file__).resolve().parents[1])
    first = subprocess.Popen([sys.executable, str(script), key, root], stdout=subprocess.PIPE, text=True,
                             env={**__import__("os").environ, "QT_QPA_PLATFORM": "offscreen"})
    second = SingleInstance(key)
    try:
        assert first.stdout.readline().strip() == "ready"
        assert not second.claim()
        assert second.notify_other()
        assert first.wait(timeout=15) == 0  # the first copy was asked to come to the front
    finally:
        second.release()
        if first.poll() is None:
            first.kill()
            first.wait()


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
