"""线程安全日志：文件 + 界面回调。"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Callable

from .utils import sanitize_message


class AppLogger:
    def __init__(
        self,
        path: Path,
        ui_callback: Callable[[str, str], None] | None = None,
        verbose_ui: bool = False,
    ):
        self.path = Path(path)
        self.ui_callback = ui_callback
        self.verbose_ui = verbose_ui
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._rotate_if_needed()

    def _rotate_if_needed(self) -> None:
        try:
            if self.path.exists() and self.path.stat().st_size > 5 * 1024 * 1024:
                backup = self.path.with_name(self.path.stem + ".old.txt")
                if backup.exists():
                    backup.unlink()
                self.path.replace(backup)
        except OSError:
            pass

    def log(self, level: str, message: str) -> None:
        level = (level or "INFO").upper()
        message = sanitize_message(message, 4000)
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{level}] {message}"
        with self._lock:
            try:
                with self.path.open("a", encoding="utf-8", newline="\n") as f:
                    f.write(line + "\n")
            except OSError:
                pass
        if self.ui_callback and (self.verbose_ui or level != "DEBUG"):
            try:
                self.ui_callback(level, message)
            except Exception:
                pass

    def debug(self, message: str) -> None:
        self.log("DEBUG", message)

    def info(self, message: str) -> None:
        self.log("INFO", message)

    def warn(self, message: str) -> None:
        self.log("WARN", message)

    def error(self, message: str) -> None:
        self.log("ERROR", message)

    def session_start(self, title: str) -> None:
        self.info("=" * 70)
        self.info(title)

    def tail(self, lines: int = 80) -> str:
        try:
            data = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
            return "\n".join(data[-lines:])
        except OSError:
            return ""