"""倒计时与真实队列、独立任务及系统取消结果之间的一致性。"""
import queue
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app import App
from core import power


class ShutdownIntegrityTests(unittest.TestCase):
    def setUp(self):
        # 在系统调用边界拦截整个测试，包括意外走到的 schedule / shutdown_now。
        system = patch("core.power._run_shutdown", return_value=(0, ""))
        self.system = system.start()
        self.addCleanup(system.stop)
        errors = patch("app.messagebox.showerror")
        self.error = errors.start()
        self.addCleanup(errors.stop)
        app = self.app = App.__new__(App)
        app.root, app.store, app.runner, app.logger = Mock(), Mock(), Mock(), Mock()
        app.var_shutdown, app.status_var = Mock(), Mock()
        app.var_shutdown.get.return_value = True
        app.runner.running = app.runner.stop_requested = False
        app._shutdown_armed = True
        app._shutdown_waiting = False
        app._shutdown_dialog = None
        app._shutdown_deadline = 0
        app._closing = app._scanning = app._patching = app._choosing_input = False
        app._testing_translation = False
        app._srt_translations = 0
        app._refresh_queue = Mock()
        app._update_buttons = Mock()
        app._persist_settings = Mock()
        app._drop = None

    def countdown(self):
        self.app._shutdown_deadline = 123
        self.app._shutdown_dialog = Mock()
        return self.app._shutdown_dialog

    def test_finished_event_uses_live_queue_and_tracks_other_work(self):
        app = self.app
        app.store.snapshot.return_value = []
        app.store.counts.return_value = {"completed": 1, "pending": 1}
        app.btn_pause = Mock()
        with patch.object(app, "_start_shutdown_countdown") as start:
            app._handle_event({"type": "batch_finished", "counts": {"completed": 1}})
            start.assert_not_called()
            app.store.counts.return_value = {"completed": 1}
            for activity in ("_scanning", "_patching", "_choosing_input", "_srt_translations", "_testing_translation"):
                with self.subTest(activity=activity), patch.object(app, activity, True):
                    app._maybe_auto_shutdown()
                    start.assert_not_called()
            app._maybe_auto_shutdown()
            start.assert_called_once()

    def test_enqueue_cancels_countdown_and_disarms_old_event(self):
        app = self.app
        dialog = self.countdown()
        app.store.add_many.return_value = 1, 0
        app.settings, app.var_skip = Mock(), Mock()
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory, "new.mp4")
            video.touch()
            app._enqueue_paths([str(video)])
        self.system.assert_called_once_with(["shutdown", "/a"])
        dialog.destroy.assert_called_once()
        app.store.add_many.assert_called_once()
        self.assertFalse(app._shutdown_armed)
        app.var_shutdown.set.assert_not_called()  # 保留下个批次的勾选。
        with patch.object(app, "_start_shutdown_countdown") as start:
            app._maybe_auto_shutdown()
            start.assert_not_called()

    def test_failed_cancel_blocks_new_work_and_close_until_retry(self):
        app = self.app
        dialog = self.countdown()
        self.system.side_effect = [(5, "拒绝访问"), (5, "拒绝访问"), (0, "")]
        app._enqueue_paths(["new.mp4"])
        app.progress_var = Mock()
        app.runner.current_job_id = None
        app._update_overall([])
        app.status_var.set.assert_called_with("取消自动关机失败，系统可能仍会关机")
        app.store.add_many.assert_not_called()
        app.on_close()
        app.root.destroy.assert_not_called()
        self.assertEqual(app._shutdown_deadline, 123)
        self.assertIs(app._shutdown_dialog, dialog)
        dialog.destroy.assert_not_called()
        self.assertIn("拒绝访问", self.error.call_args.args[1])
        app.on_close()
        self.assertFalse(app._shutdown_deadline)
        dialog.destroy.assert_called_once()
        app.root.destroy.assert_called_once()

    def test_unchecking_after_a_denied_cancellation_restores_check(self):
        app = self.app
        dialog = self.countdown()
        app.var_shutdown.get.return_value = False
        self.system.return_value = 5, "拒绝访问"
        app._on_shutdown_toggle()
        self.assertTrue(app._shutdown_armed)
        app.var_shutdown.set.assert_called_with(True)
        app._persist_settings.assert_not_called()
        dialog.destroy.assert_not_called()

    def test_system_reports_absent_plan_and_no_command_without_plan(self):
        app = self.app
        self.countdown()
        self.system.return_value = 1116, ""
        self.assertTrue(app._cancel_auto_shutdown())
        self.assertFalse(app._shutdown_armed)
        self.assertIsNone(app._shutdown_dialog)
        self.assertTrue(app._cancel_auto_shutdown())
        self.system.assert_called_once_with(["shutdown", "/a"])

    def test_cancel_timeout_preserves_system_error(self):
        self.system.side_effect = TimeoutError("取消超时")
        ok, detail = power.cancel()
        self.assertFalse(ok)
        self.assertIn("取消超时", detail)

    def test_srt_error_releases_activity_and_shows_cause(self):
        app = self.app
        app._srt_translations = 1
        app.event_queue = queue.Queue()
        app.event_queue.put(("srt_translation", False, "磁盘写入失败"))
        app._poll()
        self.assertEqual(app._srt_translations, 0)
        self.error.assert_called_once_with("SRT 翻译失败", "磁盘写入失败")

    def test_batch_waits_for_last_successful_srt(self):
        app = self.app
        app._srt_translations = 2
        app.store.counts.return_value = {"completed": 1}
        app.event_queue = queue.Queue()
        with patch.object(app, "_start_shutdown_countdown") as start, patch("app.messagebox.showinfo"):
            app._maybe_auto_shutdown()
            self.assertTrue(app._shutdown_waiting)
            for remaining in (1, 0):
                app.event_queue.put(("srt_translation", True, "output.srt", 3, 0, 0))
                app._poll()
                self.assertEqual(app._srt_translations, remaining)
                self.assertEqual(start.call_count, int(remaining == 0))
            app._poll()
            start.assert_called_once()

    def test_failed_auxiliary_task_cancels_deferred_shutdown(self):
        app = self.app
        app._srt_translations = 1
        app.store.counts.return_value = {"completed": 1}
        app.event_queue = queue.Queue()
        with patch.object(app, "_start_shutdown_countdown") as start:
            app._maybe_auto_shutdown()
            app.event_queue.put(("srt_translation", False, "写入失败"))
            app._poll()
            start.assert_not_called()
            self.assertFalse(app._shutdown_waiting)

    def test_scan_completion_rechecks_pending_jobs(self):
        app = self.app
        app.btn_add_files = app.btn_add_folder = Mock()
        app.event_queue = queue.Queue()
        with patch.object(app, "_start_shutdown_countdown") as start:
            for counts, expected_calls in (({"completed": 1, "pending": 1}, 0), ({"completed": 1}, 1)):
                app._scanning = True
                app.store.counts.return_value = counts
                app._maybe_auto_shutdown()
                app.event_queue.put(("scan_done", [], "folder", []))
                app._poll()
                self.assertEqual(start.call_count, expected_calls)


if __name__ == "__main__":
    unittest.main()
