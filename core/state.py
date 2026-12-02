"""处理队列与中断恢复。"""
from __future__ import annotations

import dataclasses
import errno
import hashlib
import json
import os
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .utils import atomic_write_json, now_text, sha1_text

WORKING_STATUSES = {"preparing", "extracting", "recognizing", "translating", "writing"}
STATUS_LABELS = {
    "pending": "等待中",
    "preparing": "准备中",
    "extracting": "提取音频",
    "recognizing": "语音识别",
    "translating": "翻译字幕",
    "writing": "写入字幕",
    "completed": "已完成",
    "partial": "完成（部分字幕翻译失败）",
    "failed": "失败",
    "skipped": "已跳过",
    "paused": "已暂停",
}
JOB_VIDEO_SUFFIXES = {
    ".mkv", ".mp4", ".m4v", ".mov", ".avi", ".wmv", ".ts", ".m2ts",
    ".webm", ".flv", ".mpg", ".mpeg", ".vob", ".rmvb", ".3gp",
}


@dataclass
class Job:
    id: str
    path: str
    status: str = "pending"
    progress: float = 0.0
    message: str = ""
    stage: str = ""
    attempts: int = 0
    duration: float = 0.0
    output: str = ""
    work_dir: str = ""
    added_at: str = field(default_factory=now_text)
    updated_at: str = field(default_factory=now_text)
    error_detail: str = ""
    prev_status: str = ""
    translated_count: int = 0
    failed_count: int = 0
    failed_cues: list = field(default_factory=list)
    publishing_sha256: str = ""
    replacing_sha256: str = ""
    output_stem: str = ""

    @property
    def name(self) -> str:
        return Path(self.path).name

    @property
    def folder(self) -> str:
        return str(Path(self.path).parent)

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Job":
        known = {f.name for f in dataclasses.fields(cls)}
        clean = {k: v for k, v in (data or {}).items() if k in known}
        path = str(clean.get("path") or "")
        if not clean.get("id"):
            clean["id"] = sha1_text(path)
        job = cls(**clean)
        try:
            job.progress = max(0.0, min(100.0, float(job.progress or 0)))
            job.attempts = int(job.attempts or 0)
            job.duration = float(job.duration or 0)
        except (TypeError, ValueError):
            job.progress, job.attempts, job.duration = 0.0, 0, 0.0
        for name in ("translated_count", "failed_count"):
            try:
                setattr(job, name, max(0, int(getattr(job, name) or 0)))
            except (TypeError, ValueError):
                setattr(job, name, 0)
        if not isinstance(job.failed_cues, list):
            job.failed_cues = []
        return job

    def is_video(self) -> bool:
        return Path(self.path).suffix.lower() in JOB_VIDEO_SUFFIXES

    @property
    def all_translations_failed(self) -> bool:
        return self.failed_count > 0 and self.translated_count == 0

    def prepare_retry(self) -> None:
        # 全失败记录可用于核对旧版本发布的空白 SRT，重试时仍需保留。
        if not self.all_translations_failed and not self.publishing_sha256:
            self.translated_count = self.failed_count = 0
            self.failed_cues = []
        self.status = "pending"
        self.progress = 0
        self.message = "等待重试"
        self.error_detail = self.prev_status = ""
        self.updated_at = now_text()

    def output_matches(self, digest: str) -> bool:
        if not digest or not self.output:
            return False
        try:
            with Path(self.output).open("rb") as stream:
                return hashlib.file_digest(stream, "sha256").hexdigest() == digest
        except OSError:
            return False


class QueueInUseError(RuntimeError):
    """另一个实例正在使用同一状态文件。"""


class _VideoOutputNames:
    """同一目录只扫描一次，分别为每个视频保留自己的字幕名。"""

    def __init__(self, jobs: list[Job]):
        self.videos = {Path(job.path) for job in jobs}
        directories = {video.parent for video in self.videos}
        for directory in directories:
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        video = Path(entry.path)
                        if video.suffix.lower() in JOB_VIDEO_SUFFIXES and entry.is_file():
                            self.videos.add(video)
            except OSError:
                # 离线目录仍可按已保存的队列判断同名冲突。
                continue
        self.stem_counts = Counter(video.with_suffix("") for video in self.videos)

    def stem(self, job: Job, suffix: str = "") -> str:
        video = Path(job.path)
        base = video.with_suffix("")
        extra = video if video.suffix else video.with_name(video.name + ".video")
        # 如同时有 film.mp4.mkv，其普通输出也占用 film.mp4 这个名字。
        while extra in self.stem_counts:
            extra = extra.with_name(extra.name + "~")
        if job.output_stem and job.output_stem != base.name:
            previous = video.with_name(job.output_stem)
            if previous not in self.stem_counts:
                return previous.name
        # 通用名若也是另一部视频的扩展名输出（或其带 ~ 的避让名），
        # 旧 SRT 的归属不明确。两边各用新名，留下旧文件供用户核对。
        raw_name = base.name.rstrip("~")
        overlaps_video = raw_name and base.with_name(raw_name) in self.videos and base != video
        if self.stem_counts[base] > 1 or overlaps_video:
            return extra.name
        if suffix and extra.with_name(extra.name + suffix).is_file():
            # 即使另一部视频或旧队列已移除，继续使用此前按扩展名区分的输出。
            return extra.name
        return base.name


class QueueStore:
    def __init__(self, path: Path):
        self.path = Path(path).resolve()
        self._lock = threading.RLock()
        self._lock_file = None
        self._closed = False
        self.jobs: list[Job] = []
        self.loaded_recovery = 0

    def _claim_file(self) -> None:
        """锁住独立的文件，队列 JSON 的原子替换不会释放这个锁。调用方持有 _lock。"""
        if self._closed:
            raise RuntimeError("队列已关闭")
        if self._lock_file is not None:
            return
        lock_path = self.path.with_name(self.path.name + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = lock_path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            lock_file.close()
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise QueueInUseError(
                    f"队列正由另一个实例使用：{self.path}。请关闭占用该队列的实例后重试。"
                ) from exc
            raise
        self._lock_file = lock_file

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._lock_file is not None:
                self._lock_file.close()
                self._lock_file = None

    def load(self) -> list[Job]:
        with self._lock:
            self._claim_file()
            if not self.path.exists():
                self.jobs = []
                return []
            try:
                data = json.loads(self.path.read_text(encoding="utf-8-sig"))
                raw_jobs = data.get("jobs", []) if isinstance(data, dict) else data
                jobs = [Job.from_dict(x) for x in raw_jobs if isinstance(x, dict) and x.get("path")]
            except Exception:
                backup = self.path.with_suffix(f".bad.{int(time.time())}.json")
                try:
                    self.path.replace(backup)
                except OSError:
                    pass
                jobs = []
            dedup: dict[str, Job] = {}
            for job in jobs:
                dedup[job.id] = job
            self.jobs = list(dedup.values())
            self._recover()
            self.save()
            return list(self.jobs)

    def _recover(self) -> None:
        changed = self._refresh_output_names(self.jobs)
        for job in self.jobs:
            if job.status in ("writing", "pending", "paused") and job.output_matches(job.publishing_sha256):
                job.status = "partial" if job.failed_count else "completed"
                job.message = f"已恢复已写入的字幕：成功 {job.translated_count} 条，失败 {job.failed_count} 条"
                job.progress = 100
                job.publishing_sha256 = job.replacing_sha256 = ""
                job.updated_at = now_text()
                changed += 1
            elif job.status in WORKING_STATUSES:
                job.status = "pending"
                job.message = "上次运行中断，已恢复到等待队列"
                job.updated_at = now_text()
                changed += 1
            elif job.status == "paused":
                job.status = "pending"
                job.message = "上次暂停退出，已恢复为等待"
                job.prev_status = ""
                job.updated_at = now_text()
                changed += 1
            elif job.status == "completed" and job.output and not Path(job.output).exists():
                job.status = "pending"
                job.message = "输出字幕已不存在，重新处理"
                job.updated_at = now_text()
                changed += 1
            elif job.status == "partial" and job.all_translations_failed:
                job.status = "failed"
                job.message = f"上次需要翻译的 {job.failed_count} 条字幕全部失败，可重试"
                job.updated_at = now_text()
                changed += 1
            elif job.status == "partial" and (not job.output or not Path(job.output).exists()):
                job.status = "pending"
                job.message = "部分完成的字幕不存在，重新处理"
                job.updated_at = now_text()
                changed += 1
            elif job.status == "skipped" and job.output and not Path(job.output).exists():
                job.status = "pending"
                job.message = "跳过的字幕已不存在，重新处理"
                job.updated_at = now_text()
                changed += 1
            if job.status == "failed":
                job.message = job.message or "上次失败，可重试"
        self.loaded_recovery = changed

    def save(self) -> None:
        with self._lock:
            self._claim_file()
            payload = {"version": 1, "saved_at": now_text(), "jobs": [j.to_dict() for j in self.jobs]}
            try:
                atomic_write_json(self.path, payload)
            except Exception:
                # 状态保存失败不应让单部电影崩掉；内存状态仍可用
                pass

    def snapshot(self) -> list[Job]:
        with self._lock:
            return [Job.from_dict(j.to_dict()) for j in self.jobs]

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            for job in self.jobs:
                if job.id == job_id:
                    return job
        return None

    @staticmethod
    def _refresh_output_names(jobs: list[Job], suffix: str = "") -> int:
        names = _VideoOutputNames(jobs)
        requeued = 0
        for job in jobs:
            if job.status in WORKING_STATUSES or job.status == "paused":
                continue  # 运行中的任务在实际发布时再确认路径。
            video = Path(job.path)
            previous = job.output_stem or video.stem
            job.output_stem = names.stem(job, suffix)
            if previous != job.output_stem and job.status in ("skipped", "completed", "partial"):
                # 旧版本可能让两部影片都指向同一份 SRT。保留磁盘文件，各自重新判断。
                job.status = "pending"
                job.progress = 0
                job.output = ""
                job.failed_cues = []
                job.translated_count = job.failed_count = 0
                job.message = "检测到同名视频，将使用含视频扩展名的字幕"
                job.updated_at = now_text()
                requeued += 1
        return requeued

    def output_target(self, job: Job, suffix: str) -> Path:
        with self._lock:
            video = Path(job.path)
            peers = [j for j in self.jobs if Path(j.path).parent == video.parent]
            names = _VideoOutputNames(peers)
            job.output_stem = names.stem(job, suffix)
            return video.with_name(job.output_stem + suffix)

    def add(self, video_path: str, output_suffix: str = ".zh-CN.srt", skip_existing: bool = True) -> tuple[Job, bool]:
        with self._lock:
            added, _ = self.add_many([video_path], output_suffix, skip_existing)
            path = Path(os.path.abspath(video_path))
            return next(j for j in self.jobs if Path(j.path) == path), bool(added)

    def add_many(
        self, video_paths: list[str], output_suffix: str = ".zh-CN.srt", skip_existing: bool = True
    ) -> tuple[int, int]:
        """批量加入队列，只落盘一次。返回（新增, 重复）。"""
        new_jobs = []
        duplicate = 0
        with self._lock:
            known = {os.path.normcase(os.path.abspath(j.path)) for j in self.jobs}
            directories = set()
            for video_path in video_paths:
                p = os.path.abspath(str(Path(video_path)))
                directories.add(Path(p).parent)
                normalized = os.path.normcase(p)
                if normalized in known:
                    duplicate += 1
                    continue
                known.add(normalized)
                job = Job(id=sha1_text(normalized), path=p)
                self.jobs.append(job)
                new_jobs.append(job)
            peers = [j for j in self.jobs if Path(j.path).parent in directories]
            requeued = self._refresh_output_names(peers, output_suffix)
            for job in new_jobs:
                target = Path(job.path).with_name(job.output_stem + output_suffix)
                try:
                    exists = target.is_file()
                except OSError:
                    exists = False
                if skip_existing and exists:
                    job.status = "skipped"
                    job.progress = 100
                    job.message = "已有同名中文字幕，已跳过"
                    job.output = str(target)
            if new_jobs or requeued:
                self.save()
        return len(new_jobs), duplicate

    def update(self, job_id: str, save: bool = True, **fields) -> Job | None:
        with self._lock:
            job = self.get(job_id)
            if not job:
                return None
            for key, value in fields.items():
                if hasattr(job, key):
                    setattr(job, key, value)
            job.updated_at = now_text()
            if save:
                self.save()
            return job

    def retry(self, job_id: str) -> bool:
        with self._lock:
            job = self.get(job_id)
            if not job:
                return False
            job.prepare_retry()
            self.save()
            return True

    def retry_failed(self) -> int:
        count = 0
        with self._lock:
            for job in self.jobs:
                if job.status in ("failed",):
                    job.prepare_retry()
                    count += 1
            if count:
                self.save()
        return count

    def remove(self, job_id: str) -> bool:
        with self._lock:
            before = len(self.jobs)
            self.jobs = [j for j in self.jobs if j.id != job_id]
            if len(self.jobs) != before:
                self.save()
                return True
            return False

    def clear_finished(self) -> int:
        with self._lock:
            before = len(self.jobs)
            self.jobs = [j for j in self.jobs if j.status not in ("completed", "partial", "skipped", "failed")]
            count = before - len(self.jobs)
            if count:
                self.save()
            return count

    def clear_all(self) -> None:
        with self._lock:
            self.jobs = []
            self.save()

    def pending_jobs(self) -> list[Job]:
        with self._lock:
            return [j for j in self.jobs if j.status == "pending"]

    def counts(self) -> dict[str, int]:
        result: dict[str, int] = {}
        with self._lock:
            for job in self.jobs:
                result[job.status] = result.get(job.status, 0) + 1
        return result
