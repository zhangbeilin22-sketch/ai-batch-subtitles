"""Hy-MT2 本地翻译回归测试（需要 8086 服务已启动；不会下载模型）。"""
from __future__ import annotations

import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.config import Settings
from core.hy_service import ServiceError, discover_model, health
from core.power import cancel as cancel_shutdown
from core.power import evaluate as evaluate_shutdown
from core.power import schedule as schedule_shutdown
from core.srt import (
    Cue,
    apply_translations,
    compare_timeline,
    looks_like_chinese,
    parse_srt,
    translated_looks_valid,
    write_srt,
)
from core.translator import (
    retranslate_failed_srt,
    test_translation,
    translate_cues,
    translate_srt_file,
)


class HyMT2Tests(unittest.TestCase):
    def test_service(self):
        self.assertTrue(health(timeout=3))
        self.assertIn("hy-mt2", discover_model().lower())

    def test_ja_en_single(self):
        cases = [
            ("ja", "時間がない。俺を信じろ。", ("时间", "相信")),
            ("en", "We are running out of time. Trust me.", ("时间", "相信")),
        ]
        for lang, text, expected in cases:
            out, provider = test_translation(Settings(language=lang), text)
            self.assertIn("Hy-MT2", provider)
            self.assertTrue(any(x in out for x in expected), out)

    def test_batch_timeline_and_cache(self):
        base = ["時間がない。", "俺を信じろ。", "必ず家に帰してやる。", "何をしているんだ？", "静かにしてくれ。"]
        lines = [base[i % len(base)] for i in range(40)]
        cues = [Cue(i + 1, i * 1200, i * 1200 + 1100, t) for i, t in enumerate(lines)]
        with tempfile.TemporaryDirectory() as d:
            settings = Settings(language="ja")
            settings.translation_group_size = 20
            settings.translation_workers = 2
            out = translate_cues(cues, settings, Path(d), lambda *a: None)
            self.assertEqual(len(out.texts), 40)
            self.assertEqual(out.failed_count, 0)
            translated = apply_translations(cues, out.texts, settings.max_line_chars)
            self.assertTrue(compare_timeline(cues, translated).ok)
            again = translate_cues(cues, settings, Path(d), lambda *a: None)
            self.assertEqual(out.texts, again.texts)

    def test_srt_file(self):
        text = (
            "1\r\n00:00:01,000 --> 00:00:03,000\r\nWe are running out of time.\r\n\r\n"
            "2\r\n00:00:03,000 --> 00:00:05,500\r\nTrust me, I will get you home.\r\n"
        )
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "en.srt"
            write_srt(src, parse_srt_text_for_test(text))
            out, outcome = translate_srt_file(Settings(language="en"), src, Path(d) / "zh.srt")
            self.assertEqual(outcome.success_count, 2)
            self.assertEqual(outcome.failed_count, 0)
            original = parse_srt(src)
            translated = parse_srt(out)
            self.assertEqual(len(original), len(translated))
            for a, b in zip(original, translated):
                self.assertEqual((a.start_ms, a.end_ms), (b.start_ms, b.end_ms))
                self.assertRegex(b.text, r"[\u4e00-\u9fff]")

    def test_truncation_auto_shrink(self):
        lines = ["時間がない。", "俺を信じろ。", "必ず家に帰してやる。", "何をしているんだ？", "静かにしてくれ。"]
        cues = [Cue(i + 1, i * 1200, i * 1200 + 1100, t) for i, t in enumerate(lines)]
        with tempfile.TemporaryDirectory() as d, patch("core.translator.MAX_NEW_TOKENS", 24):
            outcome = translate_cues(cues, Settings(language="ja"), Path(d), lambda *a: None)
            self.assertEqual(len(outcome.texts), 5)
            self.assertEqual(outcome.failed_count, 0)
            self.assertTrue(all(any("\u4e00" <= ch <= "\u9fff" for ch in x) for x in outcome.texts))

    def test_repetition_does_not_loop_at_128(self):
        from core.translator import HyMT2Translator, _stabilize_repetition

        self.assertEqual(_stabilize_repetition("あ" * 50 + "。"), "ああ。")
        self.assertEqual(_stabilize_repetition("んっ......" * 8), "んっ..んっ..")
        with patch("core.translator.MAX_NEW_TOKENS", 128):
            tr = HyMT2Translator(Settings(language="ja"))
            out = tr.translate_batch(["あ" * 80 + "。"])[0]
            self.assertLess(len(out), 100)
            self.assertLessEqual(max((len(m.group(0)) for m in re.finditer(r"(.)\1+", out)), default=0), 8)
            self.assertEqual(tr.last_stats["max_tokens"], 128)

    def test_identical_cjk_names_and_acronyms_are_valid(self):
        for text in ["田中", "DVD", "BGM", "（笑）", "你好。"]:
            self.assertEqual(translated_looks_valid(text, text), (True, ""), text)
        self.assertFalse(translated_looks_valid("時間がない。", "時間がない。")[0])
        cues = [Cue(i + 1, i * 1000, i * 1000 + 900, t)
                for i, t in enumerate(["田中", "DVD", "（笑）", "你好。"])]
        with tempfile.TemporaryDirectory() as d:
            outcome = translate_cues(cues, Settings(language="ja"), Path(d), lambda *a: None)
            self.assertEqual(outcome.failed_count, 0)
            self.assertEqual(outcome.success_count, 4)
            self.assertEqual(outcome.texts, ["田中", "DVD", "（笑）", "你好。"])

    def test_already_chinese_source_is_skipped(self):
        self.assertTrue(looks_like_chinese("我们的时间不多了。"))
        self.assertFalse(looks_like_chinese("時間がない。"))
        self.assertFalse(looks_like_chinese("電話に出てくれ。"))
        cues = [Cue(1, 0, 1000, "我们的时间不多了。")]
        with tempfile.TemporaryDirectory() as d:
            outcome = translate_cues(cues, Settings(language="ja"), Path(d), lambda *a: None)
            self.assertEqual(outcome.failed_count, 0)
            self.assertEqual(outcome.skipped_count, 1)
            self.assertEqual(outcome.texts, ["我们的时间不多了。"])

    def test_content_failure_switches_sampling(self):
        calls = []

        def fake_chat(payload, timeout=240):
            calls.append((payload.get("temperature"), payload.get("repeat_penalty")))
            content = "Hello world." if len(calls) == 1 else "你好，世界。"
            return {
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }

        cues = [Cue(1, 0, 1000, "Hello world.")]
        with tempfile.TemporaryDirectory() as d, patch("core.translator.chat_completion", side_effect=fake_chat):
            outcome = translate_cues(cues, Settings(language="en"), Path(d), lambda *a: None)
        self.assertEqual(outcome.failed_count, 0)
        self.assertEqual(outcome.texts, ["你好，世界。"])
        self.assertEqual(calls, [(0.0, 1.05), (0.7, 1.1)])

    def test_http_500_switches_sampling_and_recovers(self):
        calls = []

        def fake_chat(payload, timeout=240):
            calls.append((payload.get("temperature"), payload.get("repeat_penalty")))
            if len(calls) == 1:
                raise ServiceError("HTTP Error 500: Internal Server Error")
            return {
                "choices": [{"message": {"content": "你好，世界。"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }

        cues = [Cue(1, 0, 1000, "Hello world.")]
        with tempfile.TemporaryDirectory() as d, patch("core.translator.chat_completion", side_effect=fake_chat):
            outcome = translate_cues(cues, Settings(language="en"), Path(d), lambda *a: None)
        self.assertEqual(outcome.failed_count, 0)
        self.assertEqual(outcome.texts, ["你好，世界。"])
        self.assertEqual(calls, [(0.0, 1.05), (0.7, 1.1)])

    def test_http_500_leaves_one_blank_and_continues(self):
        import core.translator as tr_module

        real = tr_module.chat_completion
        calls = {"fail": 0}

        def fake_chat(payload, timeout=240):
            content = str((payload.get("messages") or [{}])[0].get("content", ""))
            if "__FAIL_HTTP__" in content:
                calls["fail"] += 1
                raise ServiceError("HTTP 500")
            return real(payload, timeout=timeout)

        lines = ["時間がない。", "__FAIL_HTTP__", "ありがとう。"]
        cues = [Cue(10 + i, i * 1000, i * 1000 + 900, t) for i, t in enumerate(lines)]
        with tempfile.TemporaryDirectory() as d, patch("core.translator.chat_completion", side_effect=fake_chat):
            outcome = translate_cues(cues, Settings(language="ja"), Path(d), lambda *a: None)
            self.assertEqual(len(outcome.texts), 3)
            self.assertEqual(outcome.success_count, 2)
            self.assertEqual(outcome.failed_count, 1)
            self.assertEqual(outcome.texts[1], "")
            self.assertEqual(outcome.failures[0].cue_index, 11)
            self.assertEqual(outcome.failures[0].attempts, 5)
            self.assertGreaterEqual(calls["fail"], 5)
            translated = apply_translations(cues, outcome.texts, 40)
            path = Path(d) / "partial.srt"
            write_srt(path, translated)
            parsed = parse_srt(path, keep_empty=True)
            self.assertEqual(len(parsed), 3)
            self.assertEqual([c.index for c in parsed], [10, 11, 12])
            self.assertEqual(parsed[1].text, "")
            self.assertTrue(compare_timeline(cues, parsed).ok)

    def test_validation_failure_leaves_blank(self):
        import core.translator as tr_module

        real_valid = tr_module.translated_looks_valid

        def fake_valid(src, dst):
            if "__FAIL_VALID__" in src:
                return False, "模拟译文校验失败"
            return real_valid(src, dst)

        lines = ["時間がない。", "__FAIL_VALID__", "ありがとう。"]
        cues = [Cue(i + 1, i * 1000, i * 1000 + 900, t) for i, t in enumerate(lines)]
        with tempfile.TemporaryDirectory() as d, patch("core.translator.translated_looks_valid", side_effect=fake_valid):
            outcome = translate_cues(cues, Settings(language="ja"), Path(d), lambda *a: None)
            self.assertEqual(outcome.failed_count, 1)
            self.assertEqual(outcome.texts[1], "")
            self.assertIn("校验失败", outcome.failures[0].error)
            self.assertEqual(outcome.failures[0].attempts, 5)
            path = Path(d) / "validation.srt"
            write_srt(path, apply_translations(cues, outcome.texts, 40))
            parsed = parse_srt(path, keep_empty=True)
            self.assertEqual(len(parsed), 3)
            self.assertEqual(parsed[1].text, "")
            self.assertTrue(compare_timeline(cues, parsed).ok)

    def test_patch_partial_srt_preserves_success(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "movie.zh-CN.srt"
            cues = [
                Cue(1, 0, 1000, "您好。"),
                Cue(2, 1000, 2000, ""),
                Cue(3, 2000, 3000, "再见。"),
            ]
            write_srt(path, cues)
            failures = [{
                "index": 2,
                "position": 2,
                "source": "今日はとてもいい天気ですね。",
                "error": "HTTP 500",
                "attempts": 5,
                "start_ms": 1000,
                "end_ms": 2000,
            }]
            outcome, remaining = retranslate_failed_srt(path, failures, Settings(language="ja"))
            self.assertEqual(outcome.success_count, 1)
            self.assertEqual(remaining, [])
            patched = parse_srt(path, keep_empty=True)
            self.assertEqual([c.index for c in patched], [1, 2, 3])
            self.assertEqual(patched[0].text, "您好。")
            self.assertEqual(patched[2].text, "再见。")
            self.assertTrue(any("\u4e00" <= ch <= "\u9fff" for ch in patched[1].text))
            self.assertTrue(compare_timeline(cues, patched).ok)

    def test_shutdown_decision(self):
        cases = [
            ({"completed": 3}, True),
            ({"completed": 1, "partial": 1, "skipped": 1}, True),
            ({"completed": 2, "failed": 1}, False),
            ({"completed": 2, "pending": 1}, False),
            ({"completed": 2, "translating": 1}, False),
            ({"pending": 0, "failed": 0}, False),
        ]
        for counts, expected in cases:
            allowed, reason = evaluate_shutdown(counts)
            self.assertEqual(allowed, expected, f"{counts} -> {allowed} ({reason})")
            self.assertTrue(reason)
        allowed, reason = evaluate_shutdown({"completed": 1, "failed": 2})
        self.assertIn("失败", reason)

    def test_shutdown_commands(self):
        calls = []

        def fake_run(cmd):
            calls.append(list(cmd))
            return 0, ""

        with patch("core.power._run_shutdown", side_effect=fake_run):
            ok, _detail = schedule_shutdown(60, "全部任务完成")
            self.assertTrue(ok)
            self.assertEqual(calls[-1][:4], ["shutdown", "/s", "/t", "60"])
            self.assertEqual(calls[-1][-1], "全部任务完成")
            ok, _detail = cancel_shutdown()
            self.assertTrue(ok)
            self.assertEqual(calls[-1], ["shutdown", "/a"])

    def test_auto_shutdown_setting_roundtrip(self):
        self.assertFalse(Settings().auto_shutdown)
        s = Settings(auto_shutdown=True)
        restored = Settings.from_dict(s.to_dict())
        self.assertTrue(restored.auto_shutdown)
        self.assertFalse(Settings.from_dict({"auto_shutdown": "false"}).auto_shutdown)
        self.assertTrue(Settings.from_dict({"auto_shutdown": "true"}).auto_shutdown)


def parse_srt_text_for_test(text: str):
    from core.srt import parse_srt_text

    return parse_srt_text(text)


if __name__ == "__main__":
    unittest.main(verbosity=2)