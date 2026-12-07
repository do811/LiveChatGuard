import logging
from pathlib import Path

from livechat_guard.diagnostics import _SensitiveDataFilter, log_path, safe_error_detail


def test_sensitive_strings_are_redacted_in_log():
    record = logging.makeLogRecord({
        "msg": "Request Authorization: Bearer abc123 access_token=sekret refresh_token=refreshvalue",
        "levelno": logging.WARNING,
        "levelname": "WARNING",
    })
    assert _SensitiveDataFilter().filter(record)
    message = record.getMessage()
    assert "abc123" not in message
    assert "sekret" not in message
    assert "refreshvalue" not in message
    assert "REDACTED" in message


def test_error_detail_redaction_and_length():
    error = RuntimeError("Bearer secret-token x" * 100)
    detail = safe_error_detail(error, max_chars=70)
    assert "secret-token" not in detail
    assert len(detail) < 100


def test_diagnostic_path_belongs_to_local_data(tmp_path):
    assert log_path(tmp_path) == tmp_path / "logs" / "livechat_guard.log"



def test_project_mode_logs_near_launcher_not_in_localappdata():
    from livechat_guard.diagnostics import application_dir, log_path
    root = Path(__file__).parents[1].resolve()
    assert application_dir() == root
    assert log_path() == root / "logs" / "livechat_guard.log"


def test_frozen_mode_logs_next_to_exe(monkeypatch, tmp_path):
    import sys
    from livechat_guard.diagnostics import application_dir
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "LiveChatGuard.exe"))
    assert application_dir() == tmp_path


def test_log_initialization_creates_files(monkeypatch, tmp_path):
    import livechat_guard.diagnostics as diag
    logger = logging.getLogger("test-diagnostics-file")
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
    monkeypatch.setattr(diag, "_LOGGER", logger)
    monkeypatch.setattr(diag, "_ACTIVE_PATH", None)
    monkeypatch.setattr(diag, "_FALLBACK_NOTICE", None)
    try:
        diag.configure_logging(tmp_path)
        logger.info("test_opened")
        assert (tmp_path / "logs" / "livechat_guard.log").is_file()
        contents = (tmp_path / "logs" / "livechat_guard.log").read_text(encoding="utf-8")
        from livechat_guard import __version__
        assert "test_opened" in contents
        assert f"version={__version__}" in contents
        assert diag.logging_fallback_notice() is None
        assert diag.active_log_path() == tmp_path / "logs" / "livechat_guard.log"
    finally:
        for handler in list(logger.handlers):
            handler.flush()
            handler.close()
            logger.removeHandler(handler)


def test_log_fallback_reports_actual_path(monkeypatch, tmp_path):
    import livechat_guard.diagnostics as diag
    logger = logging.getLogger("test-diagnostics-fallback")
    monkeypatch.setattr(diag, "_LOGGER", logger)
    monkeypatch.setattr(diag, "_ACTIVE_PATH", None)
    monkeypatch.setattr(diag, "_FALLBACK_NOTICE", None)
    preferred = tmp_path / "blocked"
    preferred.write_text("not a directory", encoding="utf-8")
    fallback = tmp_path / "fallback"
    monkeypatch.setattr(diag, "data_dir", lambda: fallback)
    try:
        diag.configure_logging(preferred)
        assert diag.active_log_path() == fallback / "logs" / "livechat_guard.log"
        assert diag.active_log_path().is_file()
        assert str(diag.active_log_path()) in diag.logging_fallback_notice()
    finally:
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)
