"""Crash-safe single-instance watchdog supervisor for Viral Video Stüdyosu."""

from __future__ import annotations

import logging
import os
import signal
import socket
import subprocess
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

import config


def _acquire_lock(port: int) -> socket.socket | None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", port))
        sock.listen(1)
        return sock
    except OSError:
        sock.close()
        return None


def _python_exe() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        candidate = exe.with_name("python.exe")
        if candidate.is_file():
            return str(candidate)
    return str(exe)


def main() -> None:
    config.ensure_directories()
    lock_sock = _acquire_lock(config.WATCHDOG_LOCK_PORT)
    if lock_sock is None:
        # Another watchdog instance is already running.
        return

    log_file = config.LOGS_DIR / "server.log"
    logger = logging.getLogger("watchdog")
    logger.setLevel(logging.INFO)
    handler = RotatingFileHandler(log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger.addHandler(handler)

    try:
        config.WATCHDOG_PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass

    stop_requested = False
    child: subprocess.Popen[bytes] | None = None

    def _handle_stop(_signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True
        if child and child.poll() is None:
            child.terminate()

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    py_exe = _python_exe()
    server_script = str(config.BASE_DIR / "server.py")
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    backoff = 2.0

    logger.info("Watchdog started (PID %s). Launching %s", os.getpid(), server_script)

    try:
        while not stop_requested:
            started = time.monotonic()
            with log_file.open("ab") as lf:
                child = subprocess.Popen(
                    [py_exe, server_script],
                    cwd=str(config.BASE_DIR),
                    stdout=lf,
                    stderr=subprocess.STDOUT,
                    creationflags=creationflags,
                )
                rc = child.wait()
            elapsed = time.monotonic() - started
            if stop_requested:
                break
            if elapsed > 30.0:
                backoff = 2.0
            else:
                backoff = min(backoff * 2.0, 20.0)
            logger.warning("server.py exited with code %s after %.1fs. Restarting in %.1fs...", rc, elapsed, backoff)
            time.sleep(backoff)
    finally:
        if child and child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
        lock_sock.close()
        logger.info("Watchdog stopped cleanly.")


if __name__ == "__main__":
    main()
