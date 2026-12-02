"""批处理流水线：串行识别、翻译、写字幕、清理与恢复。"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
import traceback
from pathlib import Path
from typing import Callable

from .asr import AsrError, ProcessController, ProcessStopped, extract_audio, probe_duration, run_asr, select_language
from .srt import (
    Cue,
    apply_translations,
    compare_timeline,
    cues_to_srt,
    parse_srt,
    write_srt,
)
from .state import Job, QueueStore
from .translator import TranslationError, translate_cues, discover_model
from .utils import (
    GpuMutex,
    app_data_dir,
    atomic_write_text,
    file_signature,
    now_text,
    safe_rmtree,
    sanitize_message,
    sha1_text,
    work_root,
)

EmitFn = Callable[[dict], None]


class BatchRunner:
    def __init__(
        self,
        store: QueueStore,
        settings_provider: Callable[[], object],
        logger,
        emit: EmitFn | None = None,
    ):
        self.store = store
        self.get_settings = settings_provider
        self.logger = logger
        self.emit = emit or (lambda event: None)
        self.controller = ProcessController(logger.log)
        self.gpu_mutex = GpuMutex(logger.log)
        self._thread: threading.Thread | None = None
        self._running = False
        self._lock = threading.RLock()
        self._current_job_id: str | None = None
        self._batch_paused = False

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def paused(self) -> bool:
        return self.controller.paused

    @property
    def stop_requested(self) -> bool:
        """用户是否主动停止过本批次（用于区分正常结束与手动中断）。"""
        return self.controller.stop_requested

    @property
    def current_job_id(self) -> str | None:
        with self._lock:
            return self._current_job_id

    def has_pending(self) -> bool:
        return bool(self.store.pending_jobs())

    def start(self) -> bool:
        with self._lock:
            if self._running:
                return False
            if not self.store.pending_jobs():
                return False
            self.controller.reset_stop()
            self._running = True
            self._batch_paused = False
            self._thread = threading.Thread(target=self._run_loop, name="BatchRunner", daemon=True)
            self._thread.start()
            return True

    def pause(self) -> None:
        self.logger.info("用户暂停批次")
        self._batch_paused = True
        self.controller.pause()
        job_id = self.current_job_id
        if job_id:
            job = self.store.get(job_id)
            if job and job.status in ("preparing", "extracting", "recognizing", "translating", "writing"):
                self.store.update(
                    job_id,
                    status="paused",
                    prev_status=job.status,
                    message="已暂停，点击继续恢复当前任务",
                    save=True,
                )
        self.emit({"type": "paused"})

    def resume(self) -> None:
        job_id = self.current_job_id
        if job_id:
            job = self.store.get(job_id)
            if job and job.status == "paused":
                prev = job.prev_status or "preparing"
                self.store.update(job_id, status=prev, prev_status="", message="继续处理", save=True)
        self._batch_paused = False
        self.controller.resume()
        self.logger.info("用户继续批次")
        self.emit({"type": "resumed"})

    def request_stop(self) -> None:
        self.logger.info("请求停止批次")
        self.controller.request_stop()
        self._batch_paused = False
        job_id = self.current_job_id
        if job_id:
            job = self.store.get(job_id)
            if job and job.status in ("preparing", "extracting", "recognizing", "translating", "writing", "paused"):
                self.store.update(
                    job_id,
                    status="pending",
                    prev_status="",
                    message="已中断，重新开始可从中断处恢复",
                    save=True,
                )

    def shutdown(self) -> None:
        self.request_stop()
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=8)

    def retry_failed(self) -> int:
        return self.store.retry_failed()

    def _run_loop(self) -> None:
        settings = self.get_settings()
        self.logger.info(
            "批次开始：显卡串行；VAD=%s，chunk=%ss，单行=%s，翻译后端=%s"
            % (
                "开" if settings.use_vad else "关",
                settings.chunk_seconds,
                settings.max_len,
                "Hy-MT2-1.8B Q8_0",
            )
        )
        self.emit({"type": "batch_started"})
        try:
            while not self.controller.stop_requested:
                self.controller.wait_if_paused()
                pending = self.store.pending_jobs()
                if not pending:
                    break
                job = pending[0]
                if not self.store.get(job.id):
                    continue
                with self._lock:
                    self._current_job_id = job.id
                try:
                    self._process_job(job, settings)
                except ProcessStopped:
                    self.logger.info("当前任务已中断，队列保持可恢复状态")
                    break
                except Exception as exc:  # 单部电影失败绝不能终止批次
                    self._mark_failed(job, exc)
                finally:
                    with self._lock:
                        self._current_job_id = None
        except ProcessStopped:
            self.logger.info("批次已停止")
        except Exception as exc:
            self.logger.error(f"批次线程异常：{sanitize_message(str(exc), 400)}")
            self.logger.debug(traceback.format_exc())
        finally:
            with self._lock:
                self._running = False
            counts = self.store.counts()
            self.logger.info(
                "批次结束：完成 %s，部分完成 %s，跳过 %s，失败 %s，待处理 %s"
                % (
                    counts.get("completed", 0),
                    counts.get("partial", 0),
                    counts.get("skipped", 0),
                    counts.get("failed", 0),
                    counts.get("pending", 0),
                )
            )
            self.emit({"type": "batch_finished", "counts": counts})

    def _update(self, job_id: str, save: bool = True, **fields) -> None:
        self.store.update(job_id, save=save, **fields)

    def _progress(self, job: Job, value: float, message: str = "", status: str | None = None) -> None:
        value = max(0.0, min(100.0, float(value)))
        paused = self.controller.paused or job.status == "paused"
        fields: dict = {"progress": value}
        if message and not paused:
            fields["message"] = message
        if status and not paused:
            fields["status"] = status
        changed_enough = value - job.progress >= 1.5
        self.store.update(job.id, save=changed_enough or value >= 100 or (bool(status) and not paused), **fields)
        job.progress = value
        if message and not paused:
            job.message = message
        if status and not paused:
            job.status = status

    def _process_job(self, job: Job, settings) -> None:
        self.controller.wait_if_paused()
        video = Path(job.path)
        self.logger.info("-" * 60)
        self.logger.info(f"开始处理：{video.name}")
        self.logger.info(f"路径：{video}")
        self._update(job.id, status="preparing", progress=2, message="检查视频与字幕", save=True)
        try:
            if not video.exists():
                raise RuntimeError(f"视频不存在或 NAS 未连接：{video}")
            if video.stat().st_size <= 0:
                raise RuntimeError("视频文件为空")
            target = self.store.output_target(job, settings.output_suffix_safe)
            if settings.skip_existing and target.is_file() and self._skip_existing(job, target):
                return
            if target.exists() and not settings.skip_existing:
                self.logger.warn(f"目标已存在，将按设置覆盖：{target}")

            discover_model()  # Fail clearly before expensive ASR when Hy-MT2 is unavailable.
            duration = probe_duration(settings.ffprobe, video)
            self._update(job.id, duration=duration, save=True)

            work = self._prepare_work(job, video)
            audio = work / "audio.wav"
            audio_marker = work / "audio.ok"
            signature = file_signature(video)
            expected_audio = sha1_text(signature + "|16k-mono-playback-clock-v2")
            audio_ok = self._marker_ok(audio_marker, expected_audio) and audio.exists() and audio.stat().st_size > 1024

            if audio_ok:
                self.logger.info("复用上次提取的音频（中断恢复）")
                self._progress(job, 14, "复用已提取音频")
            else:
                audio_marker.unlink(missing_ok=True)
                self._update(job.id, status="extracting", progress=4, message="正在提取音频", save=True)
                self.logger.info("提取音频：16 kHz 单声道 WAV（只读原视频）")

                def audio_progress(frac: float, text: str) -> None:
                    self._progress(job, 4 + 10 * frac, text, status="extracting")

                duration = extract_audio(
                    settings, video, audio, self.controller, audio_progress, self.logger.log
                )
                atomic_write_text(audio_marker, expected_audio)
                self._update(job.id, duration=duration, save=True)

            settings = select_language(settings, audio, work, self.controller, self.logger.log)
            asr_key = self._asr_cache_key(settings, expected_audio)
            asr_marker = work / ("source-" + settings.language + ".ok")
            ja_srt = work / ("source-" + settings.language + ".srt")
            asr_ok = self._marker_ok(asr_marker, asr_key) and ja_srt.exists()
            if asr_ok:
                try:
                    cues = parse_srt(ja_srt)
                    if not cues:
                        asr_ok = False
                except Exception:
                    asr_ok = False
            if asr_ok:
                self.logger.info(f"复用上次识别字幕（中断恢复）：{len(cues)} 条")
                self._progress(job, 64, "复用已识别原文字幕")
            else:
                asr_marker.unlink(missing_ok=True)
                self._update(job.id, status="recognizing", progress=15, message="正在识别原文", save=True)
                self.logger.info(
                    "开始语音识别：本地 ASR / 自动设备 / VAD=%s / chunk=%ss"
                    % ("开" if settings.use_vad else "关", settings.chunk_seconds)
                )

                def asr_progress(frac: float, text: str) -> None:
                    self._progress(job, 15 + 50 * frac, text, status="recognizing")

                waited = False
                while not self.gpu_mutex.acquire(500):
                    if not waited:
                        self.logger.info("另一个实例正在使用显卡，等待其识别完成（显卡任务跨进程串行）")
                        waited = True
                    self._progress(job, 15, "等待显卡空闲", status="recognizing")
                    self.controller.wait_if_paused()
                    if self.controller.stop_requested:
                        raise ProcessStopped("用户停止")
                try:
                    cues, asr_elapsed, _warnings = run_asr(
                        settings, audio, work, self.controller, asr_progress, self.logger.log
                    )
                finally:
                    self.gpu_mutex.release()
                try:
                    write_srt(ja_srt, cues, bom=False)
                except Exception as exc:
                    self.logger.warn(f"缓存原文字幕写入失败（不影响继续处理）：{exc}")
                atomic_write_text(asr_marker, asr_key)
                if duration > 90 and len(cues) <= 2:
                    self.logger.warn(
                        "本片识别出的字幕条数偏少；若时间轴过粗，可在参数中启用 VAD 后重试。"
                    )

            if self.controller.stop_requested:
                raise ProcessStopped("用户停止")
            self.controller.wait_if_paused()
            self._update(job.id, status="translating", progress=66, message="正在翻译为简体中文", save=True)
            self.logger.info(f"开始翻译：{len(cues)} 条 -> 简体中文")

            def trans_progress(done: int, total: int) -> None:
                frac = done / max(1, total)
                self._progress(job, 66 + 26 * frac, f"翻译字幕 {done}/{total}", status="translating")

            while not self.gpu_mutex.acquire(500):
                self.controller.wait_if_paused()
            try:
                outcome = translate_cues(
                    cues,
                    settings,
                    work,
                    self.logger.log,
                    progress_cb=trans_progress,
                    pause_cb=self.controller.wait_if_paused,
                    stop_cb=self._check_stop,
                )
            finally:
                self.gpu_mutex.release()
            translations = outcome.texts
            try:
                outcome.require_publishable()
            except TranslationError:
                self._update(job.id, translated_count=0, failed_count=outcome.failed_count, publishing_sha256="",
                             failed_cues=[f.to_dict() for f in outcome.failures], save=True)
                raise
            translated_cues = apply_translations(cues, translations, max_chars=settings.max_line_chars)
            report = compare_timeline(cues, translated_cues)
            if not report.ok:
                raise RuntimeError("翻译后时间轴校验失败：" + "；".join(report.messages[:3]))
            if outcome.failed_count:
                self.logger.warn(
                    f"有 {outcome.failed_count} 条字幕翻译失败，将留空并继续生成完整 SRT"
                )

            if self.controller.stop_requested:
                raise ProcessStopped("用户停止")
            self.controller.wait_if_paused()
            self._update(
                job.id,
                status="writing",
                progress=94,
                message=f"写入中文字幕（成功 {outcome.success_count} / 失败 {outcome.failed_count}）",
                save=True,
            )
            # 处理期间可能又加入了同主文件名的视频，或用户添入了自己的 SRT。
            target = self.store.output_target(job, settings.output_suffix_safe)
            if settings.skip_existing and target.is_file() and self._skip_existing(job, target):
                if settings.cleanup:
                    self._cleanup_work(job, work)
                return
            if target.exists():
                backup = target.with_name(target.name + f".backup-{time.time_ns()}")
                shutil.copy2(target, backup)
                self.logger.info(f"保留已有字幕备份：{backup}")
            # 先持久化本次失败原文和成品指纹。掉电后仅接纳与本次产物完全一致的文件。
            digest = hashlib.sha256(cues_to_srt(translated_cues).encode("utf-8-sig")).hexdigest()
            self._update(job.id, status="writing", output=str(target), publishing_sha256=digest,
                         translated_count=outcome.success_count, failed_count=outcome.failed_count,
                         failed_cues=[f.to_dict() for f in outcome.failures], save=True)
            self._publish_srt(target, translated_cues)
            final_cues = parse_srt(target, keep_empty=True)
            final_report = compare_timeline(translated_cues, final_cues)
            if not final_report.ok:
                raise RuntimeError("写入后的字幕时间轴校验失败")
            size_kb = target.stat().st_size / 1024

            if outcome.failed_count:
                status = "partial"
                message = (
                    f"完成（部分字幕翻译失败）：成功 {outcome.success_count} 条，"
                    f"失败 {outcome.failed_count} 条；失败项留空，可补翻译"
                )
            else:
                status = "completed"
                message = f"完成：{outcome.success_count} 条中文字幕（{size_kb:.1f} KB）"
            self._update(
                job.id,
                status=status,
                progress=100,
                output=str(target),
                publishing_sha256="",
                replacing_sha256="",
                error_detail="",
                message=message,
                save=True,
            )
            self.logger.info(f"{message}：{target}（{size_kb:.1f} KB）")
            self.logger.info("时间轴校验通过，时间与原语音识别结果完全一致")

            if settings.cleanup:
                self._cleanup_work(job, work)
            else:
                self.logger.info(f"按要求保留临时缓存：{work}")
            self.emit({"type": "job_done", "job_id": job.id})
        except ProcessStopped:
            if job.status != "paused":
                self._update(
                    job.id,
                    status="pending",
                    prev_status="",
                    message="已中断，重新开始可从中断处恢复",
                    save=True,
                )
            raise
        except Exception:
            raise

    def _skip_existing(self, job: Job, target: Path) -> bool:
        if job.publishing_sha256:
            if job.output and Path(job.output) == target and job.output_matches(job.replacing_sha256):
                return False
            raise TranslationError("上次字幕发布中断，目标文件与待发布内容不一致。"
                                   "请先移走现有字幕，或关闭跳过已有字幕后重试。")
        if job.all_translations_failed:
            # 仅替换可由旧失败记录逐字节重建的空白字幕。人工补译或来源不明的文件留给用户。
            if job.output and Path(job.output) == target and len(job.failed_cues) == job.failed_count:
                try:
                    old_cues = [Cue(f["index"], f["start_ms"], f["end_ms"], "") for f in job.failed_cues]
                    expected = cues_to_srt(old_cues).encode("utf-8-sig")
                    if target.stat().st_size == len(expected) and target.read_bytes() == expected:
                        job.replacing_sha256 = hashlib.sha256(expected).hexdigest()
                        return False
                except (KeyError, ValueError, TypeError, OSError):
                    pass
            raise TranslationError("此任务上次翻译全部失败。目标已有字幕，无法确认为原空白输出；"
                                   "请先移走现有字幕，或关闭跳过已有字幕后重试。")
        self._update(job.id, status="skipped", progress=100, output=str(target),
                     message="已有同名中文字幕，已跳过", save=True)
        self.logger.info(f"跳过：已有 {target.name}")
        return True

    def _prepare_work(self, job: Job, video: Path) -> Path:
        root = work_root()
        work = root / job.id
        signature = file_signature(video)
        sig_file = work / "input.sig"
        if work.exists():
            old = ""
            try:
                old = sig_file.read_text(encoding="utf-8", errors="replace").strip() if sig_file.exists() else ""
            except OSError:
                old = ""
            if old != signature:
                safe_rmtree(work, root)
        work.mkdir(parents=True, exist_ok=True)
        try:
            if not sig_file.exists():
                atomic_write_text(sig_file, signature)
        except OSError:
            pass
        self._update(job.id, work_dir=str(work), save=True)
        return work

    @staticmethod
    def _marker_ok(path: Path, expected: str) -> bool:
        try:
            return path.exists() and path.read_text(encoding="utf-8", errors="replace").strip() == expected
        except OSError:
            return False

    @staticmethod
    def _asr_cache_key(settings, signature: str) -> str:
        payload = {
            "signature": signature,
            "model": settings.asr_model,
            "language": settings.language,
            "vad": settings.use_vad,
            "chunk": settings.chunk_seconds,
            "max_len": settings.max_len,
            "split": settings.split_on_punct,
            "vt": settings.vad_threshold,
            "vspd": settings.vad_min_speech_ms,
            "vmsd": settings.vad_max_speech_s,
        }
        return sha1_text(json.dumps(payload, sort_keys=True, ensure_ascii=False), 32)

    def _check_stop(self) -> None:
        if self.controller.stop_requested:
            raise ProcessStopped("用户停止")

    def _publish_srt(self, target: Path, cues) -> None:
        part = target.with_name(target.name + ".aizimu.part")
        self._cleanup_target_temps(target)
        try:
            try:
                write_srt(target, cues)
                return
            except OSError as exc:
                self.logger.warn(f"直接写入失败，改用本地中转：{sanitize_message(str(exc), 200)}")
                local = app_data_dir() / "tmp" / f"{target.stem}.{os.getpid()}.srt"
                local.parent.mkdir(parents=True, exist_ok=True)
                try:
                    write_srt(local, cues)
                    shutil.copyfile(local, part)
                    os.replace(part, target)
                finally:
                    try:
                        local.unlink(missing_ok=True)
                    except OSError:
                        pass
        finally:
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
            self._cleanup_target_temps(target)

    @staticmethod
    def _cleanup_target_temps(target: Path) -> None:
        """清理本工具在目标目录留下的原子写临时文件，不碰用户文件。"""
        try:
            for p in target.parent.glob(f".{target.name}.*.tmp"):
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
        except OSError:
            pass

    def _cleanup_work(self, job: Job, work: Path) -> None:
        root = work_root()
        if safe_rmtree(work, root):
            self._update(job.id, work_dir="", save=True)
            self.logger.info("已清理本次生成的原文字幕、临时音频和缓存")
        else:
            self.logger.warn(f"临时目录清理失败（不影响成片）：{work}")

    def _mark_failed(self, job: Job, exc: Exception) -> None:
        tb = traceback.format_exc()
        friendly = self._friendly_error(exc)
        self.logger.error(f"处理失败：{job.name}：{friendly}")
        self.logger.debug(tb)
        try:
            self.store.update(
                job.id,
                status="failed",
                message=friendly,
                error_detail=sanitize_message(tb, 6000),
                attempts=job.attempts + 1,
                save=True,
            )
        except Exception:
            pass
        # 失败原因单独留档，保留缓存便于重试
        work = Path(job.work_dir) if job.work_dir else (work_root() / job.id)
        try:
            work.mkdir(parents=True, exist_ok=True)
            atomic_write_text(
                work / "failure.txt",
                f"时间：{now_text()}\n电影：{job.path}\n原因：{friendly}\n\n{tb}\n\n日志尾部：\n{self.logger.tail(80)}",
            )
        except Exception:
            pass
        self.emit({"type": "job_failed", "job_id": job.id, "message": friendly})

    @staticmethod
    def _friendly_error(exc: Exception) -> str:
        if isinstance(exc, (AsrError, TranslationError)):
            return sanitize_message(str(exc), 450)
        if isinstance(exc, OSError):
            msg = sanitize_message(str(exc), 250)
            if getattr(exc, "winerror", None) in (5, 32, 53, 64, 67, 1231):
                return f"文件或 NAS 访问失败（权限/连接/占用）：{msg}"
            return f"文件读写失败：{msg}"
        return sanitize_message(f"{type(exc).__name__}: {exc}", 450)
