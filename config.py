"""Configuration and path helpers for Viral Video Stüdyosu."""

from __future__ import annotations

import os
import socket
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def _load_dotenv(env_path: Path) -> None:
    """Load simple KEY=VALUE pairs from .env if present without overwriting env."""
    if not env_path.is_file():
        return
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
    except OSError:
        pass


_load_dotenv(BASE_DIR / ".env")

DATA_DIR = Path(os.getenv("VIRAL_DATA_DIR", str(BASE_DIR / "data"))).resolve()
UPLOADS_DIR = DATA_DIR / "uploads"
OUTPUTS_DIR = DATA_DIR / "outputs"
WORK_DIR = DATA_DIR / "work"
LOGS_DIR = DATA_DIR / "logs"
STATIC_DIR = BASE_DIR / "static"

DB_PATH = DATA_DIR / "viral.db"
SERVER_PID_PATH = DATA_DIR / "server.pid"
WATCHDOG_PID_PATH = DATA_DIR / "watchdog.pid"
INITIAL_PASSWORD_PATH = DATA_DIR / "initial_password.txt"

HOST = os.getenv("PANEL_HOST", "0.0.0.0")
PORT = int(os.getenv("PANEL_PORT", "8765"))
WATCHDOG_LOCK_PORT = int(os.getenv("WATCHDOG_LOCK_PORT", "18766"))

MAX_UPLOAD_BYTES = 1024 * 1024 * 1024  # 1 GB
SESSION_TTL_SECONDS = 30 * 24 * 3600   # 30 days
COOKIE_NAME = "vp_session"

DEFAULT_GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
DEFAULT_VOICE = "tr-TR-AhmetNeural"
DEFAULT_LANGUAGE = "tr"
DEFAULT_ASPECT_RATIO = "9:16"

ALLOWED_VIDEO_EXTS = {
    ".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v",
    ".mpeg", ".mpg", ".wmv", ".flv", ".3gp", ".ts",
}


def ensure_directories() -> None:
    """Ensure all runtime data directories exist."""
    for folder in (DATA_DIR, UPLOADS_DIR, OUTPUTS_DIR, WORK_DIR, LOGS_DIR, STATIC_DIR):
        folder.mkdir(parents=True, exist_ok=True)


def get_lan_ip() -> str:
    """Return the primary LAN IPv4 address using a non-blocking UDP socket probe."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(0.2)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    finally:
        sock.close()
    try:
        hostname_ip = socket.gethostbyname(socket.gethostname())
        if hostname_ip and not hostname_ip.startswith("127."):
            return hostname_ip
    except OSError:
        pass
    return "127.0.0.1"
