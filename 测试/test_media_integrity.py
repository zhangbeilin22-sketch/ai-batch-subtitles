"""媒体时钟、识别断点和同名视频的输出隔离回归。"""
import array
import json
import shutil
import subprocess
import tempfile
import unittest
import wave
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

from core.asr import ProcessController, extract_audio
from core.config import Settings
from core.pipeline import BatchRunner
from core.srt import Cue, parse_srt, write_srt
from core.state import QueueStore
from core.translator import TranslationOutcome
from core.utils import file_signature, sha1_text


SUFFIX = ".zh-CN.srt"


class MediaIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state_path = self.folder / "queue.json"
        self.store = self.open_store()

    def open_store(self):
        store = QueueStore(self.state_path)
        self.addCleanup(store.close)
        return store

    def video(self, name):
        path = self.folder / name
        path.write_bytes(name.encode())
        return path

    def test_playback_clock_in_extracted_wav(self):
        settings = Settings()
        if not all(shutil.which(tool) for tool in (settings.ffmpeg, settings.ffprobe)):
            self.skipTest("需安装 FFmpeg 和 ffprobe")
        for start, delay in ((0, 2), (5, 2), (0, 0)):
            with self.subTest(container_start=start, audio_delay=delay):
                video = self.folder / "offset.mkv"
                subprocess.run([
                    settings.ffmpeg, "-nostdin", "-y", "-v", "error",
                    "-itsoffset", str(start), "-f", "lavfi", "-i", "color=s=96x64:r=10:d=4",
                    "-itsoffset", str(start + delay), "-f", "lavfi", "-i",
                    "sine=frequency=460:duration=1", "-c:v", "ffv1", "-c:a", "pcm_s16le",
                    str(video),
                ], check=True, capture_output=True)
                wav = self.folder / "asr.wav"
                extract_audio(settings, video, wav, ProcessController())
                with wave.open(str(wav)) as reader:
                    rate = reader.getframerate()
                    samples = array.array("h", reader.readframes(reader.getnframes()))
                first_tone = next(i for i, value in enumerate(samples) if abs(value) > 100)
                self.assertAlmostEqual(first_tone / rate, delay, delta=0.005)
                self.assertAlmostEqual(len(samples) / rate, delay + 1, delta=0.005)

    def test_packet_gap_remains_silent(self):
        settings = Settings()
        if not all(shutil.which(tool) for tool in (settings.ffmpeg, settings.ffprobe)):
            self.skipTest("需安装 FFmpeg 和 ffprobe")
        video = self.folder / "gap.mkv"
        subprocess.run([
            settings.ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i",
            "sine=frequency=460:duration=3", "-af", "aselect='not(between(t,1,2))'",
            "-c:a", "pcm_s16le", str(video),
        ], check=True, capture_output=True)
        wav = self.folder / "audio.wav"
        extract_audio(settings, video, wav, ProcessController())
        with wave.open(str(wav)) as reader:
            rate = reader.getframerate()
            samples = array.array("h", reader.readframes(reader.getnframes()))
        self.assertGreater(max(samples[rate // 4 : 3 * rate // 4]), 100)
        self.assertEqual(max(samples[5 * rate // 4 : 7 * rate // 4]), 0)
        self.assertGreater(max(samples[9 * rate // 4 : 11 * rate // 4]), 100)

    def test_single_video_retains_conventional_output(self):
        video = self.video("film.mkv")
        target = self.folder / ("film" + SUFFIX)
        target.write_text("user subtitles")
        job, _ = self.store.add(str(video))
        self.assertEqual(job.status, "skipped")
        self.assertEqual(Path(job.output), target)

    def test_late_sibling_and_legacy_shared_output(self):
        first = self.video("film.mkv")
        generic = self.folder / ("film" + SUFFIX)
        generic.write_text("ambiguous old subtitles")
        first_job, _ = self.store.add(str(first))
        self.assertEqual(first_job.status, "skipped")
        second = self.video("film.mp4")
        second_job, _ = self.store.add(str(second))
        for job in (first_job, second_job):
            self.assertEqual(job.status, "pending")
            self.assertEqual(self.store.output_target(job, SUFFIX).name, Path(job.path).name + SUFFIX)

        # 旧版本已错误保存两项都指向通用名的状态。
        for job in self.store.jobs:
            self.store.update(job.id, status="completed", output=str(generic))
        self.store.close()
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        for job in data["jobs"]:
            del job["output_stem"]
        self.state_path.write_text(json.dumps(data), encoding="utf-8")
        recovered = self.open_store()
        self.assertEqual([j.status for j in recovered.load()], ["pending", "pending"])
        self.assertEqual(generic.read_text(), "ambiguous old subtitles")

    def test_qualified_output_reused_after_peer_and_queue_removed(self):
        first = self.video("film.mp4")
        other = self.video("film.mkv")
        target = self.folder / (first.name + SUFFIX)
        target.write_text("owned")
        self.store.add_many([str(first), str(other)])
        self.assertEqual(self.store.jobs[0].status, "skipped")
        other.unlink()
        self.store.clear_all()
        job, _ = self.store.add(str(first))
        self.assertEqual(Path(job.output), target)
        self.assertEqual(job.status, "skipped")

    def test_compound_video_filename_does_not_claim_another_target(self):
        videos = [self.video(name) for name in ("film.mp4", "film.mkv", "film.mp4.mkv")]
        ambiguous = self.folder / ("film.mp4" + SUFFIX)
        ambiguous.write_text("could belong to the older compound filename")
        self.store.add_many([str(p) for p in videos])
        targets = {self.store.output_target(job, SUFFIX) for job in self.store.jobs}
        self.assertEqual(len(targets), 3)
        self.assertNotIn(ambiguous, targets)
        self.assertTrue(all(job.status == "pending" for job in self.store.jobs))

    def test_pipeline_writes_and_overwrites_only_its_own_subtitle(self):
        settings = Settings()
        settings.cleanup = False
        first = self.video("film.mkv")
        second = self.folder / "film.mp4"
        generic = self.folder / ("film" + SUFFIX)
        first_job, _ = self.store.add(str(first))
        runner = BatchRunner(self.store, lambda: settings, Mock())
        self.addCleanup(runner.gpu_mutex.close)
        work = self.folder / "work"
        old = work / first_job.id
        old.mkdir(parents=True)
        signature = file_signature(first)
        (old / "input.sig").write_text(signature, encoding="utf-8")
        (old / "audio.ok").write_text(sha1_text(signature + "|16k-mono"))
        (old / "audio.wav").write_bytes(b"x" * 1025)
        (old / "source-ja.ok").write_text(runner._asr_cache_key(settings, signature))
        write_srt(old / "source-ja.srt", [Cue(1, 0, 500, "stale")])

        def extract(_settings, source, wav, *_args):
            wav.write_bytes(source.name.encode() + b" " * 1100)
            return 4

        def recognize(_settings, wav, *_args):
            return [Cue(1, 2000, 3000, wav.read_bytes().strip().decode())], 0.1, []

        def translate(cues, *_args, **_kwargs):
            if not second.exists():
                # 第一部已选定了通用名，这时用户又加入另一部影片和已有的通用字幕。
                self.video(second.name)
                generic.write_text("legacy")
                self.store.add(str(second))
            return TranslationOutcome([cue.text for cue in cues], success_count=len(cues))

        with ExitStack() as mocks:
            mocks.enter_context(patch("core.pipeline.work_root", return_value=work))
            mocks.enter_context(patch("core.pipeline.discover_model"))
            mocks.enter_context(patch("core.pipeline.probe_duration", return_value=4))
            mocks.enter_context(patch("core.pipeline.select_language", return_value=settings))
            extraction = mocks.enter_context(patch("core.pipeline.extract_audio", side_effect=extract))
            recognition = mocks.enter_context(patch("core.pipeline.run_asr", side_effect=recognize))
            mocks.enter_context(patch("core.pipeline.translate_cues", side_effect=translate))
            for job in self.store.jobs:
                runner._process_job(job, settings)
                cue, = parse_srt(job.output)
                self.assertEqual((cue.start_ms, cue.text), (2000, Path(job.path).name))
            self.assertEqual(extraction.call_count, 2)
            self.assertEqual(recognition.call_count, 2)
            first_job, second_job = self.store.jobs
            second_bytes = Path(second_job.output).read_bytes()
            Path(first_job.output).write_text("edited")
            runner._process_job(first_job, settings)
            self.assertEqual(first_job.status, "skipped")
            self.assertEqual(Path(first_job.output).read_text(), "edited")
            settings.skip_existing = False
            runner._process_job(first_job, settings)
            self.assertEqual(first_job.status, "completed")
            self.assertEqual(recognition.call_count, 2)
            self.assertEqual(extraction.call_count, 2)
            self.assertEqual(Path(second_job.output).read_bytes(), second_bytes)
            self.assertEqual(generic.read_text(), "legacy")


if __name__ == "__main__":
    unittest.main()
