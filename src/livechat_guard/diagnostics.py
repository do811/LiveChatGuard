"""Bounded operational logs alongside the application, with a visible fallback.

No chat bodies, full API responses or OAuth credentials are intentionally logged.
When run as a .py/.bat project, ``logs`` lives at the project root alongside
``start_windows.bat``. When frozen, it lives next to the executable.
"""

from __future__ import annotations

import logging
import re
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import __version__
from .settings import data_dir

_LOCK = threading.Lock()
_LOGGER = logging.getLogger("livechat_guard")
_ACTIVE_PATH: Path | None = None
_FALLBACK_NOTICE: str | None = None


class _SensitiveDataFilter(logging.Filter):
    # Defense in depth: callers must NOT record request headers or chat text.
    _patterns = (
        (re.compile(r"(?i)Bearer\s+[^\s,'\"]+"), "Bearer [REDACTED]"),
        (re.compile(r"(?i)(access_token|refresh_token|client_secret|id_token)\s*[:=]\s*[^\s,}\"]+"),
         r"\1=[REDACTED]"),
    )

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        for pattern, replacement in self._patterns:
            message = pattern.sub(replacement, message)
        record.msg = message
        record.args = ()
        return True


def application_dir() -> Path:
    """Resolve the user's launch directory, never ``.venv/Scripts``.

    A packaged app uses the location of its executable. Editable installations
    prefer the project containing ``start_windows.bat`` and ``pyproject.toml``.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    for parent in Path(__file__).resolve().parents:
        if (parent / "pyproject.toml").is_file() and (parent / "start_windows.bat").is_file():
            return parent
    # Normal noneditable install: user launches from the working directory.
    return Path.cwd().resolve()


def log_path(base: Path | None = None) -> Path:
    return (base if base is not None else application_dir()) / "logs" / "livechat_guard.log"


def active_log_path() -> Path:
    """Actual destination, including fallback if executable folder was unwritable."""
    if _ACTIVE_PATH is None:
        configure_logging()
    assert _ACTIVE_PATH is not None
    return _ACTIVE_PATH


def logging_fallback_notice() -> str | None:
    if _ACTIVE_PATH is None:
        configure_logging()
    return _FALLBACK_NOTICE


def configure_logging(base: Path | None = None) -> logging.Logger:
    """Initialize once, create logs immediately, rotate at 2 MiB x four files.

    If installation is read-only, preserve error reporting via LocalAppData but
    prominently report the actual folder in the GUI instead of silently hiding it.
    """
    global _ACTIVE_PATH, _FALLBACK_NOTICE
    with _LOCK:
        if _LOGGER.handlers:
            return _LOGGER
        preferred = log_path(base)
        destinations = [preferred]
        fallback = data_dir() / "logs" / "livechat_guard.log"
        if fallback != preferred:
            destinations.append(fallback)
        failures = []
        for dest in destinations:
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                handler = RotatingFileHandler(dest, maxBytes=2 * 1024 * 1024,
                                              backupCount=3, encoding="utf-8")
            except OSError as exc:
                failures.append(f"{type(exc).__name__}: {exc}")
                continue
            handler.setFormatter(logging.Formatter(
                "%(asctime)s %(levelname)s %(threadName)s %(message)s", "%Y-%m-%d %H:%M:%S"))
            handler.addFilter(_SensitiveDataFilter())
            _LOGGER.addHandler(handler)
            _LOGGER.setLevel(logging.INFO)
            _LOGGER.propagate = False
            _ACTIVE_PATH = dest
            if dest != preferred:
                _FALLBACK_NOTICE = (
                    "実行フォルダにログを作成できなかったため、別の場所に保存します。\n"
                    f"本来の保存先: {preferred}\n実際の保存先: {dest}\n"
                    f"原因: {failures[0] if failures else '不明'}"
                )
                _LOGGER.warning("log_primary_unavailable fallback=local_app_data")
            _LOGGER.info("app_logging_initialized version=%s", __version__)
            return _LOGGER
        raise OSError("ログ保存先を作成できませんでした: " + " / ".join(failures))


def get_logger() -> logging.Logger:
    return configure_logging()


def safe_error_detail(exc: BaseException, max_chars: int = 350) -> str:
    """Concise error detail; do not include full request/response objects."""
    try:
        message = str(exc)
    except Exception:
        message = "<detail unavailable>"
    message = message.replace("\r", " ").replace("\n", " ")
    for pattern, replacement in _SensitiveDataFilter._patterns:
        message = pattern.sub(replacement, message)
    return f"{type(exc).__name__}: {message[:max_chars]}"
