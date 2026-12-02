"""队列须在跨进程独占期间读取、恢复和保存。"""
import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app
from core.state import QueueInUseError, QueueStore


class QueueOwnershipTests(unittest.TestCase):
    def test_live_owner_blocks_cli_and_gui_before_recovery(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / "queue.json"
            owner_code = """
import sys
from core.state import QueueStore
s = QueueStore(sys.argv[1])
s.load()
job, _ = s.add(sys.argv[2], skip_existing=False)
s.update(job.id, status="translating")
print("ready", flush=True)
sys.stdin.readline()
"""
            process = subprocess.Popen(
                [sys.executable, "-B", "-c", owner_code, str(state), str(state.with_suffix(".mp4"))],
                cwd=Path(app.__file__).parent,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
            try:
                self.assertEqual(process.stdout.readline().strip(), b"ready")
                original = state.read_bytes()
                with redirect_stderr(io.StringIO()) as error:
                    self.assertEqual(app._headless(SimpleNamespace(state=str(state))), 2)
                self.assertIn("另一个实例", error.getvalue())
                with patch.object(app, "STATE_PATH", state), patch.object(app, "ensure_runtime_dirs"), \
                     patch.object(app, "load_settings"), self.assertRaises(QueueInUseError):
                    app.App(Mock())
                self.assertEqual(state.read_bytes(), original)

                other = QueueStore(state.with_name("other.json"))
                try:
                    self.assertEqual(other.load(), [])
                    other.save()
                finally:
                    other.close()
            finally:
                process.kill()
                process.wait(timeout=10)
                process.stdin.close()
                process.stdout.close()

            recovered = QueueStore(state)
            try:
                jobs = recovered.load()
                self.assertEqual([j.status for j in jobs], ["pending"])
                self.assertEqual(recovered.loaded_recovery, 1)
            finally:
                recovered.close()

    def test_serial_owners_keep_each_others_updates(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "queue.json"
            first = QueueStore(path)
            second = QueueStore(os.path.join(folder, ".", "queue.json"))
            try:
                first.load()
                first.add(str(path.with_name("first.mp4")))
                with self.assertRaises(QueueInUseError):
                    second.load()
                first.close()
                second.load()
                second.add(str(path.with_name("second.mp4")))
                with self.assertRaises(RuntimeError):
                    first.save()
            finally:
                first.close()
                second.close()
            reopened = QueueStore(path)
            try:
                self.assertEqual([job.name for job in reopened.load()], ["first.mp4", "second.mp4"])
            finally:
                reopened.close()
