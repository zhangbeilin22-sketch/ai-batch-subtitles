"""通用工具：路径、原子写入、进程控制、Windows 细节。"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Iterable

APP_NAME = "AI批量字幕"
CREATE_NO_WINDOW = 0x08000000
PROCESS_SUSPEND_RESUME = 0x0800


def app_root() -> Path:
    """项目根目录。"""
    return Path(__file__).resolve().parent.parent


def app_data_dir() -> Path:
    """项目内的运行数据目录，必要时使用 ASCII 路径访问。"""
    real = app_root() / "缓存" / "AIZimu"
    try:
        real.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return ascii_directory(real, Path("E:/AIZimuRuntime"))


def work_root() -> Path:
    return app_data_dir() / "work"


def ensure_dirs(*paths: Path) -> None:
    for p in paths:
        p.mkdir(parents=True, exist_ok=True)


def sha1_text(text: str, length: int = 16) -> str:
    return hashlib.sha1(text.encode("utf-8", "surrogatepass")).hexdigest()[:length]


def file_signature(path: Path) -> str:
    try:
        st = path.stat()
        return f"{path.resolve()}|{st.st_size}|{st.st_mtime_ns}"
    except OSError:
        return str(path)


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """同目录临时文件 + os.replace，避免写到一半被中断。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, data, indent: int = 2) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=indent), "utf-8")


def read_json(path: Path, default=None):
    try:
        with path.open("r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return default


def human_duration(seconds: float | None) -> str:
    if not seconds or seconds <= 0:
        return "--:--"
    seconds = int(round(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def human_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{n} B"


def is_unc(path: str | Path) -> bool:
    p = str(path)
    return p.startswith("\\\\") or p.startswith("//")


def open_folder(path: str | Path) -> None:
    p = Path(path)
    if p.suffix and p.exists():
        p = p.parent
    if not p.exists():
        return
    if sys.platform == "win32":
        os.startfile(str(p))  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", str(p)])


def open_file(path: str | Path) -> None:
    p = Path(path)
    if not p.exists():
        return
    if sys.platform == "win32":
        os.startfile(str(p))  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", str(p)])


def run_hidden(cmd: list[str], timeout: int = 20) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )


def ascii_directory(target: Path, legacy_link: Path) -> Path:
    """为含非 ASCII 字符的目录提供与当前安装绑定的路径。"""
    if sys.platform != "win32" or is_ascii_path(target) or not target.is_dir():
        return target
    try:
        real = target.resolve()
        if legacy_link.is_junction() and legacy_link.resolve() == real:
            return legacy_link
        link = Path(tempfile.gettempdir()) / ("aizimu-" + sha1_text(os.path.normcase(str(real))))
        if not is_ascii_path(link):
            return target
        if not link.exists():
            from _winapi import CreateJunction

            try:
                CreateJunction(str(real), str(link))
            except FileExistsError:
                pass
        if link.is_junction() and link.resolve() == real:
            return link
    except OSError:
        pass
    return target


def is_ascii_path(path: str | Path) -> bool:
    try:
        str(path).encode("ascii")
        return True
    except UnicodeEncodeError:
        return False


def _open_process(pid: int, access: int):
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_bool, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    handle = kernel32.OpenProcess(access, False, int(pid))
    return kernel32, handle


def suspend_process(pid: int) -> bool:
    """暂停整个进程（Windows NtSuspendProcess）。失败时返回 False。"""
    if sys.platform != "win32" or not pid:
        return False
    kernel32 = None
    handle = None
    try:
        kernel32, handle = _open_process(pid, PROCESS_SUSPEND_RESUME)
        if not handle:
            return False
        ntdll = ctypes.WinDLL("ntdll")
        ntdll.NtSuspendProcess.argtypes = [ctypes.c_void_p]
        ntdll.NtSuspendProcess.restype = ctypes.c_long
        return ntdll.NtSuspendProcess(handle) == 0
    except Exception:
        return False
    finally:
        if kernel32 and handle:
            kernel32.CloseHandle(handle)


def resume_process(pid: int) -> bool:
    if sys.platform != "win32" or not pid:
        return False
    kernel32 = None
    handle = None
    try:
        kernel32, handle = _open_process(pid, PROCESS_SUSPEND_RESUME)
        if not handle:
            return False
        ntdll = ctypes.WinDLL("ntdll")
        ntdll.NtResumeProcess.argtypes = [ctypes.c_void_p]
        ntdll.NtResumeProcess.restype = ctypes.c_long
        return ntdll.NtResumeProcess(handle) == 0
    except Exception:
        return False
    finally:
        if kernel32 and handle:
            kernel32.CloseHandle(handle)


def kill_process_tree(pid: int) -> None:
    if not pid:
        return
    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except Exception:
        try:
            os.kill(pid, 9)
        except Exception:
            pass


GPU_MUTEX_NAME = "Local\\AIZimuGpuAsr_v1"


class GpuMutex:
    """跨进程的显卡任务互斥锁；另一个实例正在识别时等待其释放。"""

    WAIT_OBJECT_0 = 0
    WAIT_ABANDONED = 0x80
    WAIT_TIMEOUT = 0x102

    def __init__(self, log=None):
        self.log = log or (lambda level, msg: None)
        self._handle = None
        self._held = False
        if sys.platform != "win32":
            return
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.CreateMutexW.restype = ctypes.c_void_p
            kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
            handle = kernel32.CreateMutexW(None, False, GPU_MUTEX_NAME)
            self._handle = handle or None
        except Exception:
            self._handle = None

    def acquire(self, timeout_ms: int = 500) -> bool:
        if sys.platform != "win32" or not self._handle:
            return True
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            kernel32.WaitForSingleObject.restype = ctypes.c_uint32
            rc = kernel32.WaitForSingleObject(self._handle, int(timeout_ms))
            if rc in (self.WAIT_OBJECT_0, self.WAIT_ABANDONED):
                self._held = True
                return True
            return False
        except Exception:
            return True

    def release(self) -> None:
        if not self._held or not self._handle:
            return
        try:
            ctypes.windll.kernel32.ReleaseMutex(self._handle)
        except Exception:
            pass
        self._held = False

    def close(self) -> None:
        self.release()
        if self._handle:
            try:
                ctypes.windll.kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()


def safe_rmtree(path: Path, allowed_root: Path) -> bool:
    """只允许删除 allowed_root 下的目录，防止误删。"""
    try:
        path = path.resolve()
        allowed_root = allowed_root.resolve()
        if path == allowed_root or allowed_root not in path.parents:
            return False
        if path.exists():
            shutil.rmtree(path, ignore_errors=False)
        return True
    except Exception:
        return False


def unique_name(base: str, existing: Iterable[str]) -> str:
    names = set(existing)
    if base not in names:
        return base
    stem, dot, ext = base.rpartition(".")
    if not dot:
        stem, ext = base, ""
    i = 1
    while True:
        candidate = f"{stem} ({i})" + (f".{ext}" if ext else "")
        if candidate not in names:
            return candidate
        i += 1


def sanitize_message(text: str, limit: int = 500) -> str:
    text = re.sub(r"\s+", " ", str(text)).strip()
    text = re.sub(r"(?i)(api[_-]?key|authorization|bearer)\s*[:=]\s*\S+", r"\1=***", text)
    return text[:limit]


def now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")
