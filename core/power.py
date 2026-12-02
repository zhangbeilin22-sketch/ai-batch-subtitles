"""全部任务完成后自动关机（Windows）。

只做三件事：
- 判断现在是否适合关机（全部任务进入终态、没有失败）；
- 调用系统 shutdown.exe 计划关机（默认 60 秒，可取消）；
- 取消已计划的关机。

不直接调用 ExitWindowsEx，避免权限/会话差异；shutdown.exe 在 Win10/11 稳定可用。
shutdown.exe 在中文 Windows 上输出 OEM 代码页，不能用 UTF-8 直接解码。
"""
from __future__ import annotations

import locale
import subprocess
import sys

from .utils import CREATE_NO_WINDOW

SHUTDOWN_DELAY_SECONDS = 60
DONE_STATUSES = ("completed", "partial", "skipped")
RUNNING_STATUSES = ("preparing", "extracting", "recognizing", "translating", "writing", "paused")


def _run_shutdown(cmd: list[str]) -> tuple[int, str]:
    """执行 shutdown 命令，按控制台 OEM 代码页解码输出。"""
    try:
        out = subprocess.run(
            cmd,
            capture_output=True,
            timeout=20,
            creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc
    raw = (out.stdout or b"") + (out.stderr or b"")
    candidates = []
    try:
        candidates.append(locale.getpreferredencoding(False))
    except Exception:
        pass
    candidates.extend(["oem", "utf-8"])
    text = ""
    for codec in candidates:
        if not codec:
            continue
        try:
            text = raw.decode(codec)
            break
        except (LookupError, UnicodeDecodeError):
            continue
    else:
        text = raw.decode("utf-8", "replace")
    return out.returncode, text.strip()


def evaluate(counts: dict) -> tuple[bool, str]:
    """根据队列状态决定是否关机。

    返回 (可以关机, 说明)。没有失败、没有待处理/运行中、且至少完成 1 个任务时才允许。
    """
    counts = counts or {}
    try:
        pending = int(counts.get("pending", 0) or 0)
        failed = int(counts.get("failed", 0) or 0)
        running = sum(int(counts.get(s, 0) or 0) for s in RUNNING_STATUSES)
        done = sum(int(counts.get(s, 0) or 0) for s in DONE_STATUSES)
    except (TypeError, ValueError):
        return False, "队列状态无法解析，已跳过自动关机"
    if running or pending:
        return False, f"仍有未完成任务（待处理 {pending}，进行中 {running}）"
    if failed:
        return False, f"有 {failed} 个任务失败，已跳过自动关机，请先查看失败原因"
    if not done:
        return False, "没有已完成的字幕任务，已跳过自动关机"
    return True, f"全部 {done} 个任务已结束"


def schedule(seconds: int = SHUTDOWN_DELAY_SECONDS, reason: str = "") -> tuple[bool, str]:
    """计划关机，默认 60 秒后执行。返回 (成功, 说明)。"""
    if sys.platform != "win32":
        return False, "自动关机仅支持 Windows"
    try:
        delay = max(10, min(86400, int(seconds)))
    except (TypeError, ValueError):
        delay = SHUTDOWN_DELAY_SECONDS
    cmd = ["shutdown", "/s", "/t", str(delay)]
    text = (reason or "").strip()
    if text:
        cmd += ["/c", text[:500]]
    try:
        code, detail = _run_shutdown(cmd)
    except Exception as exc:
        return False, f"调用系统关机命令失败：{exc}"
    if code == 0:
        return True, detail or f"已计划 {delay} 秒后关机"
    return False, detail or f"系统关机命令返回 {code}"


def cancel() -> tuple[bool, str]:
    """取消已计划的关机。返回 (成功, 说明)。"""
    if sys.platform != "win32":
        return False, "自动关机仅支持 Windows"
    try:
        code, detail = _run_shutdown(["shutdown", "/a"])
    except Exception as exc:
        return False, f"取消关机失败：{exc}"
    if code == 0:
        return True, detail or "已取消自动关机"
    if code == 1116:  # ERROR_NO_SHUTDOWN_IN_PROGRESS，也可能已由用户在系统中取消。
        return True, detail or "系统已没有待执行的关机计划"
    return False, detail or f"取消关机的系统命令返回 {code}"


def shutdown_now() -> tuple[bool, str]:
    if sys.platform != "win32":
        return False, "自动关机仅支持 Windows"
    try:
        code, detail = _run_shutdown(["shutdown", "/s", "/t", "0"])
    except Exception as exc:
        return False, f"立即关机失败：{exc}"
    return code == 0, detail or "正在关机"


def shutdown_available() -> bool:
    return sys.platform == "win32"
