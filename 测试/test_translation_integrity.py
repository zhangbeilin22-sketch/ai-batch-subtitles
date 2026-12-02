"""数字保真与翻译发布规则的离线回归测试。"""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from core.config import Settings
from core.hy_service import ServiceError
from core.pipeline import BatchRunner
from core.power import evaluate
from core.srt import Cue, parse_srt, write_srt
from core.state import QueueStore
from core.translator import TranslationError, translate_cues, translate_srt_file
from core.utils import sha1_text


def reply(text):
    return {"choices": [{"message": {"content": text}, "finish_reason": "stop"}]}


class TranslationIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.settings = Settings(language="en", asr_exe=sys.executable, asr_model=sys.executable,
                                 ffmpeg=sys.executable, skip_existing=False)
        self.enterContext(patch("core.translator.discover_model", return_value="Hy-MT2"))
        self.chat = self.enterContext(patch("core.translator.chat_completion"))
        self.enterContext(patch("core.translator.app_data_dir", return_value=self.root))
        self.enterContext(patch("core.translator.MAX_CUE_ATTEMPTS", 1))

    def translate(self, lines):
        cues = [Cue(i, i * 1000, i * 1000 + 900, line) for i, line in enumerate(lines, 1)]
        return translate_cues(cues, self.settings, self.root, lambda *_: None)

    def test_repeated_digits_reach_model_intact(self):
        source = "Pay 1000000 to ID 121212121212 or １２１２１２１２１２ (一〇〇〇〇〇〇)."
        self.chat.return_value = reply("请付款。")
        self.translate([source])
        prompt = self.chat.call_args.args[0]["messages"][0]["content"]
        self.assertIn(source, prompt)

    def test_preserve_decimal_and_time_in_single_and_batch_replies(self):
        for source, response in [("How much?", "1.5万美元。"), ("What time?", "1:30开始。")]:
            with self.subTest(response=response):
                self.chat.return_value = reply(response)
                self.assertEqual(self.translate([source]).texts, [response])
        for response in ["1. 1.5万元。\n2. 2:30开始。", "1.5万元。\n2:30开始。"]:
            with self.subTest(response=response):
                self.chat.return_value = reply(response)
                (self.root / "translation_cache.json").unlink(missing_ok=True)
                self.assertEqual(self.translate(["How much?", "What time?"]).texts,
                                 ["1.5万元。", "2:30开始。"])

    def test_legacy_numeric_cache_is_retranslated_but_other_progress_survives(self):
        lines = ["Pay 1000000.", "When?", "Come in."]
        suffix = "|".join([sha1_text("Hy-MT2", 8), "en", sha1_text("[]", 8),
                           sha1_text(json.dumps(lines, ensure_ascii=False), 32)])
        cache = {f"hy-mt2-v2-stable|{suffix}|0": "支付100。", f"hy-mt2-v1|{suffix}|1": "30开始。",
                 f"hy-mt2-v1|{suffix}|2": "请进。"}
        (self.root / "translation_cache.json").write_text(json.dumps(cache), encoding="utf-8")
        self.chat.return_value = reply("1. 支付1000000。\n2. 1:30开始。")
        expected = ["支付1000000。", "1:30开始。", "请进。"]
        self.assertEqual(self.translate(lines).texts, expected)
        self.assertEqual(self.translate(lines).texts, expected)
        self.chat.assert_called_once()
        self.assertNotIn("Come in.", self.chat.call_args.args[0]["messages"][0]["content"])

    def test_failed_srt_retains_destination_and_returns_cli_error(self):
        import app

        src = self.root / "source.srt"
        dst = self.root / "target.srt"
        write_srt(src, [Cue(1, 0, 1000, "Hello"), Cue(2, 1000, 2000, "♪")])
        self.chat.side_effect = ServiceError("模拟连接中断")
        with self.assertRaisesRegex(TranslationError, "1 条字幕全部失败"):
            translate_srt_file(self.settings, src, dst)
        self.assertFalse(dst.exists())
        dst.write_bytes(b"existing SRT")
        with patch.object(app, "load_settings", return_value=self.settings), \
                patch.object(app, "ensure_hy_service"), redirect_stdout(io.StringIO()), \
                patch.object(sys, "argv", ["app.py", "--language", "en", "--translate-srt",
                                           str(src), "--output", str(dst)]):
            self.assertNotEqual(app.main(), 0)
        self.assertEqual(dst.read_bytes(), b"existing SRT")

    def test_partial_and_skipped_only_srt_still_publish(self):
        src = self.root / "source.srt"
        dst = self.root / "target.srt"
        cues = [Cue(1, 0, 1000, "Hello"), Cue(2, 1000, 2000, "Bye")]
        write_srt(src, cues)
        self.chat.side_effect = [ServiceError("分组失败"), reply("你好。"), ServiceError("单条失败")]
        _, outcome = translate_srt_file(self.settings, src, dst)
        self.assertEqual((outcome.success_count, outcome.failed_count), (1, 1))
        self.assertEqual([c.text for c in parse_srt(dst, keep_empty=True)], ["你好。", ""])
        write_srt(src, [Cue(1, 0, 1000, "♪")])
        _, outcome = translate_srt_file(self.settings, src, dst)
        self.assertEqual(outcome.skipped_count, 1)
        self.assertEqual(parse_srt(dst)[0].text, "♪")

    def mock_video_runner(self, store, cues):
        runner = BatchRunner(store, lambda: self.settings, Mock())
        runner.gpu_mutex = Mock()
        self.enterContext(patch("core.pipeline.work_root", return_value=self.root / "work"))
        self.enterContext(patch("core.pipeline.discover_model", return_value="Hy-MT2"))
        self.enterContext(patch("core.pipeline.probe_duration", return_value=2))
        self.enterContext(patch("core.pipeline.extract_audio", return_value=2))
        self.enterContext(patch("core.pipeline.select_language", return_value=self.settings))
        self.enterContext(patch("core.pipeline.run_asr", return_value=(cues, 0.1, [])))
        return runner

    def test_failed_video_preserves_output_cache_and_blocks_shutdown(self):
        store = QueueStore(self.root / "queue.json")
        store.load()
        self.addCleanup(store.close)
        video = self.root / "movie.mp4"
        video.write_bytes(b"video")
        dest = self.root / "movie.zh-CN.srt"
        dest.write_bytes(b"existing subtitles")
        job, _ = store.add(str(video), skip_existing=False)
        cues = [Cue(1, 0, 900, "Good morning"), Cue(2, 1000, 1800, "♪")]
        runner = self.mock_video_runner(store, cues)
        self.chat.side_effect = ServiceError("模拟连接中断")
        runner._run_loop()
        self.assertEqual(job.status, "failed", job.message)
        self.assertEqual((job.translated_count, job.failed_count), (0, 1))
        self.assertEqual(job.failed_cues[0]["source"], "Good morning")
        self.assertEqual(dest.read_bytes(), b"existing subtitles")
        self.assertFalse(list(self.root.glob("*.backup-*")))
        self.assertTrue((Path(job.work_dir) / "source-en.srt").is_file())
        self.assertFalse(evaluate(store.counts())[0])

    def test_retry_old_all_failed_partial_only_replaces_proven_empty_output(self):
        video = self.root / "movie.mp4"
        video.write_bytes(b"video")
        dest = self.root / "movie.zh-CN.srt"
        cues = [Cue(1, 100, 900, "Good morning")]
        failures = [{"index": 1, "start_ms": 100, "end_ms": 900, "source": "Good morning", "position": 1}]
        path = self.root / "queue.json"
        path.write_text(json.dumps([{"path": str(video), "output": str(dest), "status": "partial",
                                     "failed_count": 1, "translated_count": 0, "failed_cues": failures}]),
                        encoding="utf-8")
        write_srt(dest, [Cue(1, 100, 900, "人工修订")])
        original = dest.read_bytes()
        store = QueueStore(path)
        self.addCleanup(store.close)
        job, = store.load()
        self.assertEqual(job.status, "failed")
        self.assertFalse(evaluate(store.counts())[0])
        self.settings.skip_existing = True
        runner = self.mock_video_runner(store, cues)
        self.assertTrue(store.retry(job.id))
        runner._run_loop()
        self.assertEqual(job.status, "failed")
        self.assertEqual(dest.read_bytes(), original)
        self.chat.assert_not_called()

        write_srt(dest, [Cue(1, 100, 900, "")])
        empty_bytes = dest.read_bytes()
        self.chat.return_value = reply("早上好。")
        self.assertEqual(store.retry_failed(), 1)
        runner._run_loop()
        self.assertEqual(job.status, "completed", job.message)
        self.assertEqual(parse_srt(dest)[0].text, "早上好。")
        backup, = self.root.glob("*.backup-*")
        self.assertEqual(backup.read_bytes(), empty_bytes)

    def test_crash_after_partial_publication_recovers_only_matching_output(self):
        video = self.root / "film.mp4"
        video.write_bytes(b"video")
        path = self.root / "queue.json"
        store = QueueStore(path)
        self.addCleanup(store.close)
        store.load()
        job, _ = store.add(str(video))
        cues = [Cue(1, 0, 900, "Good morning"), Cue(2, 1000, 1800, "Goodbye")]
        runner = self.mock_video_runner(store, cues)
        self.chat.side_effect = [ServiceError("分组失败"), reply("早上好。"), ServiceError("单条失败")]

        def write_then_interrupt(target, subtitles):
            write_srt(target, subtitles)
            raise SystemExit("模拟写入后断电")

        with patch.object(runner, "_publish_srt", side_effect=write_then_interrupt), \
                self.assertRaises(SystemExit):
            runner._process_job(job, self.settings)
        store.close()
        interrupted_state = path.read_bytes()
        for edited in (False, True):
            with self.subTest(edited=edited):
                path.write_bytes(interrupted_state)
                if edited:
                    Path(job.output).write_bytes(b"user subtitles")
                restored = QueueStore(path)
                try:
                    recovered, = restored.load()
                    self.assertEqual(recovered.status, "pending" if edited else "partial")
                    self.assertEqual((recovered.translated_count, recovered.failed_count), (1, 1))
                    self.assertEqual(recovered.failed_cues[0]["source"], "Goodbye")
                    if edited:
                        with self.assertRaisesRegex(TranslationError, "发布中断"):
                            runner._skip_existing(recovered, Path(recovered.output))
                finally:
                    restored.close()


if __name__ == "__main__":
    unittest.main()
