"""FFmpeg 音频提取与 CrispASR/Cohere 识别。"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable

from .srt import Cue, parse_srt
from .utils import (
    CREATE_NO_WINDOW,
    kill_process_tree,
    resume_process,
    sanitize_message,
    suspend_process,
)

LogFn = Callable[[str, str], None]
ProgressFn = Callable[[float, str], None]


class ProcessStopped(RuntimeError):
    pass


class AsrError(RuntimeError):
    pass


class ProcessController:
    """串行执行外部进程；暂停时使用 NtSuspendProcess 冻结当前进程。"""

    def __init__(self, log: LogFn | None = None):
        self.log = log or (lambda level, msg: None)
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._paused = threading.Event()
        self._stop = threading.Event()
        self._suspended = False
        self._current_label = ""

    @property
    def paused(self) -> bool:
        return self._paused.is_set()

    @property
    def stop_requested(self) -> bool:
        return self._stop.is_set()

    @property
    def running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def current_pid(self) -> int | None:
        with self._lock:
            return self._proc.pid if self._proc and self._proc.poll() is None else None

    def pause(self) -> bool:
        self._paused.set()
        with self._lock:
            proc = self._proc
            if not proc or proc.poll() is not None:
                return False
            if not self._suspended:
                ok = suspend_process(proc.pid)
                self._suspended = ok
                if ok:
                    self.log("INFO", f"已暂停当前任务进程（PID {proc.pid}）")
                else:
                    self.log("WARN", "无法冻结当前进程，将在当前步骤结束后暂停")
                return ok
            return True

    def resume(self) -> None:
        self._paused.clear()
        with self._lock:
            proc = self._proc
            if proc and proc.poll() is None and self._suspended:
                resume_process(proc.pid)
                self.log("INFO", f"已继续当前任务进程（PID {proc.pid}）")
            self._suspended = False

    def wait_if_paused(self) -> None:
        while self._paused.is_set():
            if self._stop.is_set():
                raise ProcessStopped("用户停止")
            time.sleep(0.12)
        if self._stop.is_set():
            raise ProcessStopped("用户停止")

    def request_stop(self) -> None:
        self._stop.set()
        self._paused.clear()
        with self._lock:
            proc = self._proc
            if proc and proc.poll() is None:
                if self._suspended:
                    resume_process(proc.pid)
                    self._suspended = False
                self.log("INFO", f"正在终止当前进程（PID {proc.pid}）")
                kill_process_tree(proc.pid)

    def reset_stop(self) -> None:
        self._stop.clear()
        self._paused.clear()
        self._suspended = False

    def run(
        self,
        cmd: list[str],
        cwd: str | Path,
        on_line: Callable[[str], None] | None = None,
        env_extra: dict | None = None,
        label: str = "",
    ) -> tuple[int, list[str]]:
        if self._stop.is_set():
            raise ProcessStopped("用户停止")
        self.wait_if_paused()
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["GGML_CUDA_NO_VMM"] = "1"
        if env_extra:
            env.update({str(k): str(v) for k, v in env_extra.items()})

        creationflags = CREATE_NO_WINDOW if sys.platform == "win32" else 0
        self.log("DEBUG", f"启动：{' '.join(str(x) for x in cmd)}")
        proc = subprocess.Popen(
            [str(x) for x in cmd],
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
            creationflags=creationflags,
        )
        with self._lock:
            self._proc = proc
            self._current_label = label
            if self._paused.is_set():
                self._suspended = suspend_process(proc.pid)
        tail: deque[str] = deque(maxlen=120)
        try:
            assert proc.stdout is not None
            while True:
                line = proc.stdout.readline()
                if not line:
                    if proc.poll() is not None:
                        break
                    time.sleep(0.05)
                    continue
                line = line.rstrip("\r\n")
                if line:
                    tail.append(line)
                    if on_line:
                        try:
                            on_line(line)
                        except Exception:
                            pass
                if self._stop.is_set():
                    kill_process_tree(proc.pid)
                    break
            try:
                rc = proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                kill_process_tree(proc.pid)
                rc = proc.wait(timeout=5)
        finally:
            with self._lock:
                self._proc = None
                self._suspended = False
                self._current_label = ""
            try:
                if proc.stdout:
                    proc.stdout.close()
            except Exception:
                pass
        return rc, list(tail)


def probe_duration(ffprobe: str, video: str | Path) -> float:
    try:
        out = subprocess.run(
            [
                ffprobe,
                "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(video),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        return max(0.0, float((out.stdout or "").strip().splitlines()[0]))
    except Exception:
        return 0.0


def has_audio_stream(ffprobe: str, video: str | Path) -> bool:
    try:
        out = subprocess.run(
            [
                ffprobe,
                "-v", "error",
                "-select_streams", "a:0",
                "-show_entries", "stream=index",
                "-of", "csv=p=0",
                str(video),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        return bool((out.stdout or "").strip())
    except Exception:
        return False


def extract_audio(
    settings,
    video: str | Path,
    wav_path: Path,
    controller: ProcessController,
    progress_cb: ProgressFn | None = None,
    log: LogFn | None = None,
) -> float:
    log = log or (lambda level, msg: None)
    duration = probe_duration(settings.ffprobe, video)
    if duration <= 0:
        log("WARN", "无法读取视频时长，仍尝试提取音频")
    if not has_audio_stream(settings.ffprobe, video):
        raise AsrError("视频没有音轨，无法识别")
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    wav_path.unlink(missing_ok=True)

    cmd = [
        settings.ffmpeg,
        "-hide_banner", "-nostdin", "-y", "-v", "error",
        "-i", str(video),
        "-vn",
        "-map", "0:a:0",
        # Keep audio on the container playback clock, including leading silence
        # and timestamp gaps. WAV itself has no presentation timestamps.
        "-af", "aresample=16000:async=1:first_pts=0",
        "-ac", "1",
        "-ar", "16000",
        "-c:a", "pcm_s16le",
        "-progress", "pipe:1",
        "-nostats",
        str(wav_path),
    ]

    def on_line(line: str) -> None:
        m = re.search(r"out_time_us=(\d+)", line)
        if not m:
            m = re.search(r"out_time_ms=(\d+)", line)
        if not m or duration <= 0 or not progress_cb:
            return
        seconds = int(m.group(1)) / 1_000_000.0
        frac = min(0.99, max(0.0, seconds / duration))
        progress_cb(frac, f"提取音频 {frac * 100:.0f}%")
        if line.startswith("progress=") and line.strip() == "progress=end":
            progress_cb(1.0, "音频提取完成")

    rc, tail = controller.run(cmd, cwd=str(wav_path.parent), on_line=on_line, label="提取音频")
    if controller.stop_requested:
        raise ProcessStopped("用户停止")
    if rc != 0:
        detail = sanitize_message(" | ".join(tail[-6:]) or f"退出码 {rc}")
        raise AsrError(f"FFmpeg 提取音频失败：{detail}")
    if not wav_path.exists() or wav_path.stat().st_size < 1024:
        raise AsrError("没有提取到有效音频（视频可能没有音轨）")
    if duration <= 0:
        # 容器没有时长时用 WAV 大小估算
        duration = max(0.0, (wav_path.stat().st_size - 44) / 32000.0)
    if progress_cb:
        progress_cb(1.0, "音频提取完成")
    return duration


def find_whisper_model(settings, detection=False):
    """Only explicit local files; never pass a registry alias to CrispASR."""
    from .utils import app_root
    configured = settings.lid_model if detection else settings.english_asr_model
    if configured:
        path = Path(configured)
        if not path.is_file():
            raise AsrError(f"本地 ASR 模型不存在：{path}；不会自动下载。")
        if detection and ".en" in path.name.lower():
            raise AsrError("自动检测需要多语言 Whisper 模型，英语专用 .en 模型不支持语言检测。请手动选择输入语言。")
        return path
    roots = [settings.asr_dir / "models", app_root() / "模型",
             settings.asr_dir.parent / "Whisper" / "Models", settings.asr_dir.parent / "whisper.cpp" / "models"]
    names = ["ggml-base.bin", "ggml-small.bin", "ggml-tiny.bin", "ggml-medium.bin", "ggml-large-v3-turbo.bin", "ggml-large-v3.bin"]
    if not detection: names = ["ggml-small.en.bin", "ggml-base.en.bin", *names, "ggml-tiny.en.bin"]
    for name in names:
        for root in roots:
            if root.exists():
                found = next(root.rglob(name), None)
                if found and found.is_file(): return found
    if detection:
        raise AsrError("无法自动判断音频语言：未安装本地多语言 Whisper 检测模型。请在「输入语言」中手动选择日语或英语；不会自动下载。")
    raise AsrError("未安装兼容的英语 ASR 模型（本地 Whisper GGML）。请安装后配置 english_asr_model，或放入 CrispASR/models；不会自动下载。")

def gpu_arguments(model, log):
    """Hy-MT2 stays resident. Reserve workspace in addition to model memory."""
    from .utils import run_hidden
    try:
        out = run_hidden(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"], timeout=8)
        free = int(out.stdout.strip().splitlines()[0])
        required = max(4096, int(Path(model).stat().st_size / 1024**2 * 1.6) + 2048)
        if free >= required:
            log("INFO", f"ASR 使用 CUDA：可用 {free} MiB，预算 {required} MiB；识别退出后才开始翻译")
            return []
        log("INFO", f"Hy-MT2 保持常驻；显存可用 {free} MiB / ASR 预算 {required} MiB，本次 ASR 使用 CPU")
    except Exception:
        log("WARN", "无法确认显存余量，本次 ASR 使用 CPU")
    return ["--no-gpu", "--gpu-backend", "cpu"]

def select_language(settings, audio, work, controller, log):
    selected = settings.copy()
    if selected.language == "auto":
        model = find_whisper_model(settings, detection=True)
        # Sample three positions to avoid silently classifying opening music.
        duration = probe_duration(settings.ffprobe, audio)
        votes = []
        for offset in sorted(set([0, int(duration / 3), int(duration * 2 / 3)])):
            sample = Path(work) / f"lid-{offset}.wav"
            rc, _ = controller.run([settings.ffmpeg, "-nostdin", "-y", "-v", "error", "-ss", str(offset),
                "-i", str(audio), "-t", "20", "-ac", "1", "-ar", "16000", str(sample)], cwd=work)
            controller.wait_if_paused()
            if rc: continue
            rc, lines = controller.run([settings.asr_exe, "--backend", "whisper", "-m", str(model),
                "-f", str(sample), "-l", "auto", "--detect-language", "--no-gpu", "--gpu-backend", "cpu"],
                cwd=settings.asr_dir, label="检测音频语言")
            controller.wait_if_paused()
            if rc: continue
            for line in lines:
                match = re.search(r"auto-detected language:\s*(\w+)\s*\(p\s*=\s*([0-9.]+)\)", line)
                if match and float(match[2]) >= .80:
                    votes.append(match[1])
        if not votes or len(set(votes)) != 1 or votes[0] not in ("ja", "en"):
            raise AsrError("无法可靠判断音频语言（静音、混合语言或置信度不足）。请手动选择日语或英语。")
        selected.language = votes[0]
        log("INFO", f"音频语言检测：{selected.language}")
    if selected.language == "en":
        selected.asr_model = str(find_whisper_model(settings))
    elif selected.language != "ja":
        raise AsrError("输入语言必须是自动检测、日语或英语")
    if not Path(selected.asr_model).is_file():
        raise AsrError(f"本地识别模型不存在：{selected.asr_model}；不会自动下载")
    return selected


def run_asr(
    settings,
    wav_path: Path,
    work_dir: Path,
    controller: ProcessController,
    progress_cb: ProgressFn | None = None,
    log: LogFn | None = None,
) -> tuple[list[Cue], float, list[str]]:
    log = log or (lambda level, msg: None)
    base = Path(work_dir) / ("source-" + settings.language)
    srt_path = base.with_suffix(".srt")
    json_path = base.with_suffix(".json")
    for p in (srt_path, json_path):
        p.unlink(missing_ok=True)

    cmd: list[str] = [
        settings.asr_exe,
        "--backend", "cohere" if settings.language == "ja" else "whisper",
        "-l", settings.language or "ja",
        "-m", settings.asr_model,
        "-f", str(wav_path),
        "-osrt",
        "-ojf",
        "-of", str(base),
        "-ml", str(max(10, int(settings.max_len or 50))),
        "--no-prints",
        "-pp",
    ]
    cmd.extend(gpu_arguments(settings.asr_model, log))
    if settings.split_on_punct:
        cmd.append("-sp")
    if settings.use_vad:
        cmd.extend([
            "--vad",
            "-vm", settings.vad_model,
            "-vt", str(settings.vad_threshold),
            "-vspd", str(settings.vad_min_speech_ms),
            "-vmsd", str(settings.vad_max_speech_s),
        ])
    else:
        cmd.extend(["-ck", str(max(5, int(settings.chunk_seconds or 30)))])

    warnings: list[str] = []
    last_progress = [0]

    def on_line(line: str) -> None:
        m = re.search(r"progress\s*=\s*(\d+)\s*%", line, re.IGNORECASE)
        if not m:
            m = re.search(r"(\d{1,3})\s*%", line)
        if m and progress_cb:
            val = min(99, max(0, int(m.group(1))))
            if val != last_progress[0]:
                last_progress[0] = val
                progress_cb(val / 100.0, f"语音识别 {val}%")
        if "out of memory" in line.lower() or "cuda error" in line.lower() or "failed to allocate" in line.lower():
            warnings.append(line.strip())
        if any(k in line for k in ("backend:", "Device 0:", "VAD segment", "error:", "failed")):
            log("DEBUG", line.strip())

    start = time.time()
    rc, tail = controller.run(
        cmd,
        cwd=settings.asr_dir,
        on_line=on_line,
        env_extra={"GGML_CUDA_NO_VMM": "1", "CUDA_VISIBLE_DEVICES": "0"},
        label="语音识别",
    )
    elapsed = time.time() - start
    if controller.stop_requested:
        raise ProcessStopped("用户停止")
    if rc != 0:
        joined = " | ".join(tail[-10:])
        low = joined.lower()
        if "out of memory" in low or "failed to allocate" in low or "cuda" in low and "error" in low:
            raise AsrError("CUDA 显存/驱动错误：请关闭占用显存的程序后重试，或启用 VAD 减少单次显存占用")
        raise AsrError(f"CrispASR 识别失败（退出码 {rc}）：{sanitize_message(joined or '无输出', 450)}")
    if not srt_path.exists():
        raise AsrError("CrispASR 未生成 SRT 字幕文件")
    try:
        cues = parse_srt(srt_path)
    except Exception as exc:
        raise AsrError(f"SRT 解析失败：{exc}")
    if not cues:
        raise AsrError("识别结果为空：视频中可能没有可识别的语音")
    if progress_cb:
        progress_cb(1.0, "语音识别完成")
    if warnings:
        log("WARN", "识别日志出现显存提示：" + sanitize_message(warnings[-1], 200))
    log("INFO", f"识别完成：{len(cues)} 条原文字幕，用时 {elapsed:.1f} 秒")
    return cues, elapsed, warnings
