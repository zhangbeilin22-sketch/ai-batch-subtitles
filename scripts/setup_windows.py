"""安装固定版本的 Windows x64 运行依赖。"""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from zipfile import BadZipFile, ZipFile


ROOT = Path(__file__).resolve().parents[1]
DOWNLOADS = ROOT / "下载" / "dependencies"
TOOLS = ROOT / "软件"
CRISP = TOOLS / "SubtitleEdit" / "CrispASR"
HY_MODELS = ROOT / "模型" / "Hy-MT2-1.8B-GGUF"
LLAMA_RELEASE = "https://github.com/ggml-org/llama.cpp/releases/download/b10891"
CRISP_RELEASE = "https://github.com/CrispStrobe/CrispASR/releases/download/v0.8.50"
FFMPEG_RELEASE = "https://github.com/GyanD/codexffmpeg/releases/download/8.1.2"


@dataclass(frozen=True)
class Download:
    name: str
    sha256: str
    sources: tuple[str, ...]


def github_asset(release: str, name: str, sha256: str) -> Download:
    return Download(name, sha256, (f"{release}/{name}",))


def model_asset(repo: str, name: str, sha256: str) -> Download:
    route = f"{repo}/resolve/main/{name}?download=true"
    return Download(name, sha256, (f"https://huggingface.co/{route}", f"https://hf-mirror.com/{route}"))


LLAMA = github_asset(
    LLAMA_RELEASE, "llama-b10891-bin-win-cuda-13.3-x64.zip",
    "c1a74633fb20f0f7f18e2095ccfbb35d20203972b146b1a78cb8f9bcf09d2a62",
)
CUDA = github_asset(
    LLAMA_RELEASE, "cudart-llama-bin-win-cuda-13.3-x64.zip",
    "1462a050eb4c684921ba51dcc4cc488a036674c3e73e9945ee705b854808d03e",
)
CRISPASR = github_asset(
    CRISP_RELEASE, "crispasr-windows-x86_64-cuda13.zip",
    "f26ded177372f584f87f2644340d94ece7346ce7b7b8bc4c068a09333bd6b120",
)
FFMPEG = github_asset(
    FFMPEG_RELEASE, "ffmpeg-8.1.2-essentials_build.zip",
    "db580001caa24ac104c8cb856cd113a87b0a443f7bdf47d8c12b1d740584a2ec",
)
HY_MODEL = model_asset(
    "tencent/Hy-MT2-1.8B-GGUF", "Hy-MT2-1.8B-Q8_0.gguf",
    "5c3fe0b1408a5ceb0143184ef247b11b579c525f4b02b060e6c851bb76fef1a4",
)
COHERE = model_asset(
    "CKHO/cohere-asr-ja-GGUF", "cohere-asr-ja-q8_0.gguf",
    "f02cb2935f804d1d4d982ea6551aa7169a6c265795fbbe353310a3928f160586",
)
VAD = model_asset(
    "ggml-org/whisper-vad", "ggml-silero-v6.2.0.bin",
    "2aa269b785eeb53a82983a20501ddf7c1d9c48e33ab63a41391ac6c9f7fb6987",
)


def matches(path: Path, asset: Download) -> bool:
    if not path.is_file():
        return False
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest() == asset.sha256


def fetch(asset: Download, destination: Path) -> None:
    if matches(destination, asset):
        print(f"已校验 {asset.name}", flush=True)
        return
    if destination.exists():
        raise ValueError(f"文件校验失败：{destination}。请移走该文件后重新安装。")

    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".part")
    curl = ["curl.exe", "-q", "--ipv4", "--fail", "--location", "--retry", "2", "--connect-timeout", "12",
            "--speed-limit", "1024", "--speed-time", "35", "--proto", "=https", "--proto-redir", "=https"]
    if not matches(partial, asset):
        for url in asset.sources:
            print(f"正在下载 {asset.name}（{url.split('/')[2]}）", flush=True)
            resume = ["--continue-at", "-"] if partial.is_file() and partial.stat().st_size else []
            result = subprocess.run([*curl, *resume, "--output", str(partial), url])
            if resume and result.returncode in (22, 33, 36):
                # 某些镜像不接受 Range。保留可续传的数据，另行尝试完整下载。
                retry = partial.with_name(partial.name + ".retry")
                try:
                    result = subprocess.run([*curl, "--output", str(retry), url])
                    if result.returncode == 0:
                        retry.replace(partial)
                finally:
                    retry.unlink(missing_ok=True)
            if matches(partial, asset):
                break
            if result.returncode == 0:
                partial.unlink(missing_ok=True)
        else:
            raise ValueError(f"下载或 SHA-256 校验失败：{asset.name}。请重试，或手动下载到 {destination.parent}。")
    partial.replace(destination)
    print(f"校验通过 {asset.name}", flush=True)


def install_archives(
    destination: Path,
    packages: tuple[tuple[Download, str], ...],
    required: tuple[str, ...],
) -> None:
    if all((destination / name).is_file() for name in required):
        print(f"已找到 {destination.relative_to(ROOT)}", flush=True)
        return
    if destination.exists() and any(destination.iterdir()):
        raise ValueError(f"运行库目录不完整：{destination}。请移走该目录后重新安装。")

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".setup-", dir=destination.parent) as temporary:
        stage = Path(temporary) / "runtime"
        stage.mkdir()
        for index, (asset, anchor) in enumerate(packages):
            archive = DOWNLOADS / asset.name
            fetch(asset, archive)
            unpacked = Path(temporary) / str(index)
            with ZipFile(archive) as zip_file:
                zip_file.extractall(unpacked)
            matches = list(unpacked.rglob(anchor))
            if len(matches) != 1:
                raise ValueError(f"无法在 {asset.name} 中定位 {anchor}")
            package_root = matches[0].parents[len(Path(anchor).parts) - 1]
            shutil.copytree(package_root, stage, dirs_exist_ok=True)
        if missing := [name for name in required if not (stage / name).is_file()]:
            raise ValueError(f"压缩包缺少所需文件：{', '.join(missing)}")
        if destination.exists():
            destination.rmdir()  # 只替换空目录。
        os.rename(stage, destination)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--translation-only", action="store_true", help="仅安装翻译已有 SRT 所需的依赖")
    args = parser.parse_args()
    if sys.platform != "win32" or platform.machine().lower() not in {"amd64", "x86_64"}:
        parser.error("此安装脚本需要 Windows x64。")
    if not shutil.which("curl.exe"):
        parser.error("找不到 Windows 自带的 curl.exe。")
    try:
        import tkinter  # noqa: F401
    except ImportError:
        parser.error("Python 缺少 Tcl/Tk，请使用带 Tcl/Tk 的 Python 3.14 安装。")

    try:
        subprocess.run([sys.executable, "-m", "pip", "install", "--no-input", "--disable-pip-version-check",
                        "-r", str(ROOT / "requirements.txt")], check=True)
        install_archives(
            TOOLS / "llama.cpp-hy-mt2", ((LLAMA, "llama-server.exe"), (CUDA, "cudart64_13.dll")),
            ("llama-server.exe", "llama-server-impl.dll", "llama.dll", "ggml-cuda.dll",
             "cudart64_13.dll", "cublas64_13.dll", "cublasLt64_13.dll"),
        )
        fetch(HY_MODEL, HY_MODELS / HY_MODEL.name)
        if not args.translation_only:
            ffmpeg_dir = TOOLS / "FFmpeg"
            if not all((ffmpeg_dir / name).is_file() for name in ("ffmpeg.exe", "ffprobe.exe")):
                install_archives(ffmpeg_dir, ((FFMPEG, "bin/ffmpeg.exe"),),
                                 ("bin/ffmpeg.exe", "bin/ffprobe.exe"))
            install_archives(
                CRISP, ((CRISPASR, "crispasr.exe"),),
                ("crispasr.exe", "crispasr.dll", "ggml-cuda.dll", "cudart64_13.dll"),
            )
            fetch(COHERE, CRISP / "models" / COHERE.name)
            fetch(VAD, CRISP / VAD.name)
    except (OSError, ValueError, BadZipFile, subprocess.CalledProcessError) as exc:
        print(f"安装失败：{exc}", file=sys.stderr)
        return 1
    print("依赖安装完成。运行 py -3.14 app.py，或双击启动AI批量字幕.cmd。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
