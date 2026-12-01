"""处理队列与中断恢复。"""
from __future__ import annotations

import dataclasses
import json
import os
import threading
import time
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
        return job

    def is_video(self) -> bool:
        return Path(self.path).suffix.lower() in JOB_VIDEO_SUFFIXES


class QueueStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self.jobs: list[Job] = []
        self.loaded_recovery = 0

    def load(self) -> list[Job]:
        with self._lock:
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
        changed = 0
        for job in self.jobs:
            if job.status in WORKING_STATUSES:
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

    def add(self, video_path: str, output_suffix: str = ".zh-CN.srt", skip_existing: bool = True) -> tuple[Job, bool]:
        p = os.path.abspath(str(Path(video_path)))
        normalized = os.path.normcase(p)
        with self._lock:
            for job in self.jobs:
                if os.path.normcase(os.path.abspath(job.path)) == normalized:
                    return job, False
            job = Job(id=sha1_text(normalized), path=p)
            target = Path(p).with_name(Path(p).stem + output_suffix)
            if skip_existing and target.exists():
                job.status = "skipped"
                job.progress = 100
                job.message = "已有同名中文字幕，已跳过"
                job.output = str(target)
            self.jobs.append(job)
            self.save()
            return job, True

    def add_many(
        self, video_paths: list[str], output_suffix: str = ".zh-CN.srt", skip_existing: bool = True
    ) -> tuple[int, int]:
        """批量加入队列，只落盘一次。返回（新增, 重复）。"""
        added = 0
        duplicate = 0
        with self._lock:
            known = {os.path.normcase(os.path.abspath(j.path)) for j in self.jobs}
            for video_path in video_paths:
                p = os.path.abspath(str(Path(video_path)))
                normalized = os.path.normcase(p)
                if normalized in known:
                    duplicate += 1
                    continue
                known.add(normalized)
                job = Job(id=sha1_text(normalized), path=p)
                target = Path(p).with_name(Path(p).stem + output_suffix)
                try:
                    exists = target.exists()
                except OSError:
                    exists = False
                if skip_existing and exists:
                    job.status = "skipped"
                    job.progress = 100
                    job.message = "已有同名中文字幕，已跳过"
                    job.output = str(target)
                self.jobs.append(job)
                added += 1
            if added:
                self.save()
        return added, duplicate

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
            job.status = "pending"
            job.progress = 0
            job.message = "等待重试"
            job.error_detail = ""
            job.translated_count = 0
            job.failed_count = 0
            job.failed_cues = []
            job.prev_status = ""
            job.attempts += 0
            job.updated_at = now_text()
            self.save()
            return True

    def retry_failed(self) -> int:
        count = 0
        with self._lock:
            for job in self.jobs:
                if job.status in ("failed",):
                    job.status = "pending"
                    job.progress = 0
                    job.message = "等待重试"
                    job.error_detail = ""
                    job.translated_count = 0
                    job.failed_count = 0
                    job.failed_cues = []
                    job.updated_at = now_text()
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