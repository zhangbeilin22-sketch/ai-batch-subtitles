"""Hy-MT2-1.8B Q8_0 本地翻译服务管理（llama.cpp CUDA，端口 8086）。

服务与 AI 字幕主程序解耦：
- 主程序启动批次前自动确认/启动 8086；
- 服务窗口可独立启动，退出主程序不会停止服务；
- 不读取、不修改 8085 的千问服务。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

from .utils import CREATE_NO_WINDOW, app_root, ascii_directory, atomic_write_text, kill_process_tree

HOST = "127.0.0.1"
PORT = 8086
ALIAS = "Hy-MT2-1.8B-Q8_0"
BASE_URL = f"http://{HOST}:{PORT}/v1"
HEALTH_URL = f"http://{HOST}:{PORT}/health"
ROOT = app_root()
ENGINE_DIR = ROOT / "软件" / "llama.cpp-hy-mt2"
SERVER_EXE = ENGINE_DIR / "llama-server.exe"
MODEL_DIR = ROOT / "模型" / "Hy-MT2-1.8B-GGUF"
MODEL_PATH = MODEL_DIR / "Hy-MT2-1.8B-Q8_0.gguf"
LOG_PATH = ROOT / "日志" / "hy-mt2-8086.log"
PID_PATH = ROOT / "缓存" / "hy-mt2-8086.pid"
ENGINE_VERSION = "llama.cpp b10891 CUDA"

_start_lock = threading.RLock()
_log_fn: Callable[[str, str], None] = lambda level, msg: None


class ServiceError(RuntimeError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ServiceError("本地翻译服务不允许重定向")


def _set_logger(log) -> None:
    global _log_fn
    _log_fn = log or (lambda level, msg: None)


def _log(level: str, msg: str) -> None:
    try:
        _log_fn(level, msg)
    except Exception:
        pass


def _opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


def _request(path: str, payload: dict | None = None, timeout: int = 10) -> dict:
    url = BASE_URL + path
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    req = urllib.request.Request(url, data=data, headers=headers, method="GET" if data is None else "POST")
    try:
        with _opener().open(req, timeout=timeout) as resp:
            raw = resp.read()
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8", "replace"))
    except ServiceError:
        raise
    except Exception as exc:
        raise ServiceError(f"无法访问本地 Hy-MT2 服务 {BASE_URL}：{exc}") from exc


def health(timeout: int = 2) -> bool:
    """只访问 loopback，不走系统代理。"""
    try:
        with _opener().open(HEALTH_URL, timeout=timeout) as resp:
            if resp.status != 200:
                return False
            raw = resp.read()
        if not raw:
            return True
        data = json.loads(raw.decode("utf-8", "replace"))
        return str(data.get("status", "ok")).lower() in ("ok", "ready", "healthy")
    except Exception:
        return False


def discover_model(timeout: int = 10) -> str:
    data = _request("/models", timeout=timeout)
    models = data.get("data") or []
    ids = [str(x.get("id", "")) for x in models if isinstance(x, dict)]
    matches = [x for x in ids if "hy-mt2" in x.lower() or "hy_mt2" in x.lower()]
    if len(matches) == 1:
        return matches[0]
    if len(ids) == 1:
        return ids[0]
    if not ids:
        raise ServiceError("8086 服务已响应，但没有加载模型")
    raise ServiceError(f"8086 服务返回了多个模型，无法确定翻译模型：{ids}")


def chat_completion(payload: dict, timeout: int = 240) -> dict:
    return _request("/chat/completions", payload, timeout=timeout)


def _is_hy_model(model: str) -> bool:
    m = (model or "").lower()
    return "hy-mt2" in m or "hy_mt2" in m or "hy-mt" in m


def service_info(timeout: int = 3) -> dict:
    info = {"ok": False, "url": BASE_URL, "model": "", "health": False, "engine": ENGINE_VERSION}
    try:
        info["health"] = health(timeout=timeout)
        if info["health"]:
            info["model"] = discover_model(timeout=timeout)
            info["ok"] = _is_hy_model(info["model"])
            if not info["ok"]:
                info["error"] = f"8086 上的模型不是 Hy-MT2：{info['model']}"
    except ServiceError as exc:
        info["error"] = str(exc)
    return info


def _port_open() -> bool:
    try:
        with socket.create_connection((HOST, PORT), timeout=1):
            return True
    except OSError:
        return False


def _log_tail(lines: int = 50) -> str:
    try:
        data = LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(data[-lines:])
    except OSError:
        return ""


def _serve_model_path() -> Path:
    return ascii_directory(MODEL_DIR, Path("E:/HyMT2")) / MODEL_PATH.name


def _server_args() -> list[str]:
    return [
        str(SERVER_EXE),
        "--model", str(_serve_model_path()),
        "--alias", ALIAS,
        "--host", HOST,
        "--port", str(PORT),
        "-c", "16384",
        "-ngl", "99",
        "--jinja",
        "--flash-attn", "on",
        "--parallel", "2",
        "--cont-batching",
        "--threads", str(max(4, min(12, (os.cpu_count() or 8) // 2))),
        "--temp", "0.0",
        "--top-p", "0.6",
        "--top-k", "20",
        "--repeat-penalty", "1.05",
    ]


def ensure_service(
    log: Callable[[str, str], None] | None = None,
    progress: Callable[[str], None] | None = None,
    wait_seconds: int = 180,
) -> dict:
    """确保 8086 可用；必要时启动独立 llama-server，返回服务信息。

    已运行则直接返回；端口被其他程序占用时绝不杀进程，只报错。
    """
    if log:
        _set_logger(log)
    with _start_lock:
        if health(timeout=2):
            model = discover_model()
            if not _is_hy_model(model):
                raise ServiceError(f"8086 已被其他模型占用：{model}；不会结束该进程。")
            _log("INFO", f"Hy-MT2 服务已运行：{BASE_URL}，模型 {model}")
            return {"ok": True, "url": BASE_URL, "model": model, "started": False}

        if not SERVER_EXE.exists():
            raise ServiceError(f"找不到 llama-server：{SERVER_EXE}")
        if not MODEL_PATH.exists():
            raise ServiceError(f"找不到 Hy-MT2 模型：{MODEL_PATH}")
        if MODEL_PATH.stat().st_size < 1_500_000_000:
            raise ServiceError(f"Hy-MT2 模型文件不完整：{MODEL_PATH}")

        if _port_open():
            # 端口已有进程但还没健康：可能正在加载，等待它而不是再启动一个。
            if progress:
                progress("8086 已有进程，正在等待其加载完成…")
            deadline = time.time() + min(60, wait_seconds)
            while time.time() < deadline:
                if health(timeout=1):
                    model = discover_model()
                    if not _is_hy_model(model):
                        raise ServiceError(f"8086 上的模型不是 Hy-MT2：{model}")
                    return {"ok": True, "url": BASE_URL, "model": model, "started": False}
                time.sleep(1.0)
            raise ServiceError(
                f"端口 {PORT} 已被其他程序占用，且不是可用的 Hy-MT2 服务。"
                "为避免影响 8085 千问或 Hermes，本程序不会结束该进程。"
            )

        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        PID_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8", buffering=1) as logf:
            logf.write("\n" + "=" * 80 + "\n")
            logf.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} 启动 Hy-MT2 翻译服务\n")
            logf.write(" ".join(_server_args()) + "\n")
            logf.flush()
            flags = CREATE_NO_WINDOW | 0x00000200 if sys.platform == "win32" else 0  # 独立进程组
            proc = subprocess.Popen(
                _server_args(),
                cwd=str(ENGINE_DIR),
                stdin=subprocess.DEVNULL,
                stdout=logf,
                stderr=subprocess.STDOUT,
                creationflags=flags,
                env={**os.environ, "CUDA_VISIBLE_DEVICES": "0"},
            )
        atomic_write_text(PID_PATH, str(proc.pid))
        _log("INFO", f"正在启动 Hy-MT2 8086（PID {proc.pid}），模型 {MODEL_PATH.name}")
        if progress:
            progress("正在加载 Hy-MT2-1.8B Q8_0 到 CUDA…")

        deadline = time.time() + wait_seconds
        last_note = 0.0
        while time.time() < deadline:
            rc = proc.poll()
            if rc is not None:
                tail = _log_tail(60)
                raise ServiceError(
                    f"Hy-MT2 服务启动失败（退出码 {rc}）。日志：\n{tail[-1800:]}"
                )
            if health(timeout=2):
                try:
                    model = discover_model()
                except ServiceError:
                    model = ALIAS
                _log("INFO", f"Hy-MT2 服务就绪：{BASE_URL}，模型 {model}")
                if progress:
                    progress(f"Hy-MT2 已就绪：{model}")
                return {"ok": True, "url": BASE_URL, "model": model, "started": True}
            if progress and time.time() - last_note > 5:
                progress("正在加载 Hy-MT2 模型（CUDA）…")
                last_note = time.time()
            time.sleep(1.0)
        raise ServiceError(
            f"Hy-MT2 服务在 {wait_seconds} 秒内未就绪。请查看日志：{LOG_PATH}"
        )


def stop_service(log: Callable[[str, str], None] | None = None) -> bool:
    """只停止本程序记录的 8086 llama-server，不碰其他端口。"""
    if log:
        _set_logger(log)
    pid = 0
    try:
        pid = int(PID_PATH.read_text(encoding="utf-8").strip())
    except Exception:
        pid = 0
    if not pid:
        if health(timeout=1):
            raise ServiceError("8086 服务正在运行，但没有本程序记录的 PID；为避免误杀，请在对应窗口手动停止。")
        return False
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=10,
            creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        ).stdout
        if "llama-server" not in out.lower():
            try:
                PID_PATH.unlink(missing_ok=True)
            except OSError:
                pass
            _log("WARN", f"PID {pid} 已不是 llama-server（可能已退出），已清理过期 PID")
            return False
        _log("INFO", f"停止 Hy-MT2 服务 PID {pid}")
        kill_process_tree(pid)
        try:
            PID_PATH.unlink(missing_ok=True)
        except OSError:
            pass
        return True
    except ServiceError:
        raise
    except Exception as exc:
        raise ServiceError(f"停止 Hy-MT2 服务失败：{exc}") from exc


def print_status() -> int:
    info = service_info(timeout=3)
    print(f"URL: {BASE_URL}")
    print(f"健康: {info.get('health')}  模型: {info.get('model') or '-'}")
    if info.get("error"):
        print(f"错误: {info['error']}")
    print(f"引擎: {ENGINE_DIR}")
    print(f"模型: {MODEL_PATH}")
    print(f"日志: {LOG_PATH}")
    return 0 if info.get("ok") else 1


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Hy-MT2 8086 service helper")
    parser.add_argument("action", choices=["start", "stop", "status", "restart"], nargs="?", default="status")
    parser.add_argument("--wait", type=int, default=180)
    args = parser.parse_args()

    def _print_log(level, msg):
        print(f"[{level}] {msg}", flush=True)

    try:
        if args.action in ("start", "restart"):
            if args.action == "restart":
                try:
                    stop_service(_print_log)
                except ServiceError as exc:
                    print(exc, flush=True)
            info = ensure_service(_print_log, lambda m: print(m, flush=True), args.wait)
            print(json.dumps(info, ensure_ascii=False, indent=2))
            sys.exit(0)
        if args.action == "stop":
            print("stopped" if stop_service(_print_log) else "not running")
            sys.exit(0)
        sys.exit(print_status())
    except ServiceError as exc:
        print(f"SERVICE ERROR: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)
