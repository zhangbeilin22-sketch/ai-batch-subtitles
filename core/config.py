"""配置、环境探测与 Subtitle Edit 配置复用。"""
from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from .utils import (
    app_data_dir,
    app_root,
    ascii_directory,
    ensure_dirs,
    is_ascii_path,
    run_hidden,
    work_root,
)

CONFIG_PATH = app_root() / "config.json"
LOG_PATH = app_root() / "日志" / "运行日志.txt"
STATE_PATH = app_root() / "queue_state.json"


def _bootstrap_engine_paths() -> tuple[Path, Path, Path]:
    real_se = app_root() / "软件" / "SubtitleEdit"
    se = ascii_directory(real_se, Path("E:/SubtitleEdit"))
    asr_dir = se / "CrispASR"
    return asr_dir / "crispasr.exe", asr_dir / "models" / "cohere-asr-ja-q8_0.gguf", asr_dir / "ggml-silero-v6.2.0.bin"


def _default_ffmpeg() -> str:
    folder = app_root() / "软件" / "FFmpeg"
    bundled = folder / "bin" / "ffmpeg.exe"
    for candidate in (bundled, folder / "ffmpeg.exe"):
        if candidate.is_file():
            return str(candidate)
    return shutil.which("ffmpeg") or str(bundled)


@dataclass
class Settings:
    # 引擎
    ffmpeg: str = ""
    asr_exe: str = ""
    asr_model: str = ""
    vad_model: str = ""
    # 识别
    language: str = "ja"
    english_asr_model: str = ""
    lid_model: str = ""
    use_vad: bool = False
    chunk_seconds: int = 30
    max_len: int = 50
    split_on_punct: bool = True
    vad_threshold: float = 0.40
    vad_min_speech_ms: int = 100
    vad_max_speech_s: int = 30
    # 翻译
    openai_timeout: int = 240
    request_delay: float = 0.0
    translation_group_size: int = 5
    translation_workers: int = 2
    glossary: str = ""
    # 文件
    skip_existing: bool = True
    cleanup: bool = True
    include_subfolders: bool = True
    max_line_chars: int = 40
    output_suffix: str = ".zh-CN.srt"
    # 完成后动作
    auto_shutdown: bool = False

    def __post_init__(self) -> None:
        if not self.ffmpeg:
            self.ffmpeg = _default_ffmpeg()
        if not self.asr_exe or not self.asr_model:
            exe, model, vad = _bootstrap_engine_paths()
            if not self.asr_exe:
                self.asr_exe = str(exe)
            if not self.asr_model:
                self.asr_model = str(model)
            if not self.vad_model:
                self.vad_model = str(vad)

    @property
    def ffprobe(self) -> str:
        p = Path(self.ffmpeg)
        cand = p.with_name("ffprobe.exe")
        if cand.exists():
            return str(cand)
        return shutil.which("ffprobe") or str(cand)

    @property
    def asr_dir(self) -> Path:
        return Path(self.asr_exe).absolute().parent

    @property
    def output_suffix_safe(self) -> str:
        s = (self.output_suffix or ".zh-CN.srt").strip()
        if not s.startswith("."):
            s = "." + s
        if not s.lower().endswith(".srt"):
            s += ".srt"
        return s

    def to_dict(self) -> dict:
        return asdict(self)

    def copy(self) -> "Settings":
        return Settings.from_dict(self.to_dict())

    @classmethod
    def from_dict(cls, data: dict) -> "Settings":
        obj = cls()
        known = {f.name: f for f in fields(cls)}
        for key, value in (data or {}).items():
            if key not in known:
                continue
            target_type = known[key].type
            try:
                if target_type in (bool, "bool"):
                    if isinstance(value, str):
                        value = value.strip().lower() in ("1", "true", "yes", "on", "是")
                    else:
                        value = bool(value)
                elif target_type in (int, "int"):
                    value = int(value)
                elif target_type in (float, "float"):
                    value = float(value)
                elif target_type in (str, "str"):
                    value = str(value)
            except (TypeError, ValueError):
                continue
            setattr(obj, key, value)
        # 旧路径失效时回退到自动探测
        if not Path(obj.ffmpeg).exists():
            obj.ffmpeg = _default_ffmpeg()
        return obj


def load_settings() -> Settings:
    if CONFIG_PATH.exists():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
            return Settings.from_dict(data)
        except Exception:
            backup = CONFIG_PATH.with_suffix(f".bad.{os.getpid()}.json")
            try:
                CONFIG_PATH.replace(backup)
            except OSError:
                pass
    return Settings()


def save_settings(settings: Settings) -> None:
    from .utils import atomic_write_json

    atomic_write_json(CONFIG_PATH, settings.to_dict())


def ensure_runtime_dirs() -> None:
    ensure_dirs(app_data_dir(), work_root(), app_root() / "日志")


def check_environment(settings: Settings) -> dict:
    items: list[dict] = []
    exe = Path(settings.asr_exe)
    model = Path(settings.asr_model)
    ffmpeg = Path(settings.ffmpeg)
    vad = Path(settings.vad_model)

    def add(name: str, status: str, detail: str) -> None:
        items.append({"name": name, "status": status, "detail": detail})

    if exe.exists():
        add("CrispASR", "ok", str(exe))
    else:
        add("CrispASR", "error", f"找不到引擎：{exe}")

    if model.exists():
        try:
            size = model.stat().st_size
        except OSError as exc:
            add("Cohere 日语模型", "error", f"无法读取模型：{exc}")
        else:
            if size > 1_000_000_000:
                add("Cohere 日语模型", "ok", f"Q8_0 · {size / 1024**3:.2f} GiB")
            else:
                add("Cohere 日语模型", "warn", f"文件小于预期：{size} 字节")
    else:
        add("Cohere 日语模型", "error", f"找不到模型：{model}")

    if ffmpeg.exists():
        add("FFmpeg", "ok", str(ffmpeg))
    else:
        add("FFmpeg", "error", f"找不到 FFmpeg：{ffmpeg}")

    if settings.use_vad:
        if vad.exists():
            add("Silero VAD", "ok", str(vad))
        else:
            add("Silero VAD", "error", f"启用 VAD 但找不到模型：{vad}")
    else:
        add("VAD", "ok", "默认关闭（符合本工具参数）")

    if not is_ascii_path(exe) or not is_ascii_path(model):
        add("纯英文引擎路径", "warn", "引擎/模型路径含中文，CrispASR 可能无法加载。请检查安装目录和 Windows 临时目录。")

    try:
        out = run_hidden(
            ["nvidia-smi", "--query-gpu=name,memory.total,memory.used,driver_version", "--format=csv,noheader"],
            timeout=8,
        )
        gpu = (out.stdout or out.stderr).strip().splitlines()
        if out.returncode == 0 and gpu:
            add("GPU", "ok", gpu[0].strip())
        else:
            add("GPU", "warn", "nvidia-smi 未返回显卡信息，将尝试使用 CPU/默认设备")
    except Exception:
        add("GPU", "warn", "未检测到 nvidia-smi")

    from .asr import find_whisper_model, AsrError
    if settings.language != "ja":
        for detection, title in [(False, "英语 ASR"), (True, "音频语言检测")]:
            try:
                add(title, "ok", str(find_whisper_model(settings, detection)))
            except AsrError as exc:
                add(title, "warn", str(exc))
    from .hy_service import ENGINE_DIR, MODEL_PATH, service_info
    try:
        if not (ENGINE_DIR / "llama-server.exe").exists():
            add("Hy-MT2 llama.cpp", "error", f"找不到引擎：{ENGINE_DIR / 'llama-server.exe'}")
        elif not MODEL_PATH.exists():
            add("Hy-MT2 llama.cpp", "error", f"找不到模型：{MODEL_PATH}")
        else:
            add("Hy-MT2 llama.cpp", "ok", f"CUDA 版 · {ENGINE_DIR}")
            if MODEL_PATH.stat().st_size < 1_500_000_000:
                add("Hy-MT2 模型", "error", f"Q8_0 文件不完整：{MODEL_PATH.stat().st_size} 字节")
            else:
                add("Hy-MT2 模型", "ok", f"Q8_0 · {MODEL_PATH.stat().st_size / 1024**3:.2f} GiB")
        info = service_info(timeout=2)
        if info.get("ok"):
            add("Hy-MT2 服务", "ok", f"{info.get('url')} · {info.get('model')}")
        else:
            add("Hy-MT2 服务", "warn", "8086 未启动，开始批处理时会自动启动")
    except Exception as exc:
        add("Hy-MT2 服务", "warn", f"服务检查失败：{exc}")
    add("翻译策略", "ok", "唯一本地 Hy-MT2 · 日语/英语 → 简体中文")
    add("并发策略", "ok", "5 条/批 · 翻译 2 路请求 · 截断自动拆小")
    add("Python", "ok", sys.version.split()[0])
    try:
        ensure_dirs(app_data_dir(), work_root())
        test = work_root() / ".write_test"
        test.write_text("ok", encoding="utf-8")
        test.unlink(missing_ok=True)
        add("临时目录", "ok", str(work_root()))
    except Exception as exc:
        add("临时目录", "error", f"不可写：{exc}")

    errors = [i for i in items if i["status"] == "error"]
    warnings = [i for i in items if i["status"] == "warn"]
    return {
        "ok": not errors,
        "items": items,
        "errors": errors,
        "warnings": warnings,
        "summary": "环境正常" if not errors and not warnings else (
            f"{len(errors)} 项错误，{len(warnings)} 项警告" if errors else f"{len(warnings)} 项警告"
        ),
    }


def gpu_short_text(env: dict) -> str:
    for item in env.get("items", []):
        if item["name"] == "GPU" and item["status"] == "ok":
            detail = item["detail"].split(",")[0]
            return detail.replace("NVIDIA ", "")
    return "GPU 待检测"
