"""Offline end-to-end *worker loop* tests using fake Qt and gRPC streams.

The production GUI dependencies are deliberately not imported. Only the
worker orchestration is exercised; these tests never contact YouTube.
"""

import importlib.util
import logging
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

import grpc


class _Signal:
    def __init__(self, *_args):
        self.values = []

    def emit(self, *args):
        self.values.append(args)


class _QThread:
    def __init__(self):
        pass


class _FakeStop:
    def __init__(self):
        self.stopped = False
        self.waited = []

    def is_set(self):
        return self.stopped

    def set(self):
        self.stopped = True

    def wait(self, delay):
        self.waited.append(delay)
        return self.stopped


class _FakeStream:
    def __init__(self, outcomes):
        self.outcomes = iter(outcomes)
        self.requests = []

    def cancel(self):
        pass

    def responses(self, chat_id, page_token, stop):
        self.requests.append((chat_id, page_token))
        outcome = next(self.outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        yield from outcome


class _RpcError(grpc.RpcError):
    def __init__(self, code, detail="simulated error"):
        self._code = code
        self._detail = detail

    def code(self):
        return self._code

    def details(self):
        return self._detail

    def __str__(self):
        return self._detail


def _load_worker(monkeypatch):
    """Import the actual worker with minimal fake platform/network modules."""
    qt = types.ModuleType("PySide6.QtCore")
    qt.QThread = _QThread
    qt.Signal = _Signal
    pyqt = types.ModuleType("PySide6")
    pyqt.QtCore = qt
    monkeypatch.setitem(sys.modules, "PySide6", pyqt)
    monkeypatch.setitem(sys.modules, "PySide6.QtCore", qt)

    stubs = {
        "livechat_guard.auth": {"connect_google": lambda p: None},
        "livechat_guard.ban_control": {"release_permanent_ban": lambda *a: None},
        "livechat_guard.api_errors": {
            "is_quota_exhausted": lambda exc: False,
            "is_rate_limited": lambda exc: False,
            "readable_api_error": lambda exc: str(exc),
        },
        "livechat_guard.cleanup": {"cleanup_observed_messages": lambda *a, **k: None},
        "livechat_guard.youtube_api": {"YouTubeAPI": object},
    }
    for module_name, attributes in stubs.items():
        stub = types.ModuleType(module_name)
        for name, value in attributes.items():
            setattr(stub, name, value)
        monkeypatch.setitem(sys.modules, module_name, stub)

    file = Path(__file__).parents[1] / "src" / "livechat_guard" / "worker.py"
    spec = importlib.util.spec_from_file_location("livechat_guard._test_worker", file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "get_logger", lambda: logging.getLogger("test-worker"))
    clock = iter(range(1_000_000))
    monkeypatch.setattr(module, "monotonic", lambda: next(clock))
    return module


def _monitor(module, outcomes):
    from livechat_guard.settings import Settings
    worker = module.MonitorThread(Settings(), Path("fake-sqlite-not-accessed"),
                                  {"chat_id": "CHAT", "id": "BROADCAST"})
    worker._stream = _FakeStream(outcomes)
    worker._stop_signal = _FakeStop()
    observed = []
    worker._handle_message = lambda *_args: observed.append("item")
    return worker, observed


class _FakeRestAPI:
    def __init__(self, items=None):
        self.requests = []
        self.items = items or []

    def list_messages(self, chat_id, page_token):
        self.requests.append((chat_id, page_token))
        return {"items": self.items, "nextPageToken": "REST-TOKEN",
                "offlineAt": "2026-11-11T00:00:00Z"}


def test_repeated_productive_short_eof_switches_to_rest_with_resume_token(monkeypatch):
    worker_module = _load_worker(monkeypatch)
    outcomes = [iter([{"items": [{"id": str(i)}], "nextPageToken": str(i)}])
                for i in range(1, 7)]
    worker, observed = _monitor(worker_module, outcomes)
    api = _FakeRestAPI([{"id": "4"}, {"id": "5"}, {"id": "6"}, {"id": "7"}])
    worker._run_stream(None, api, None, datetime.now(timezone.utc))
    assert len(observed) == 7
    assert len(worker._stream.requests) == 3
    assert worker._stream.requests[1][1] == "1"
    assert api.requests == [("CHAT", "3")]
    assert worker.failed.values == []
    assert 120 in worker._stop_signal.waited
    assert any("REST" in args[0] for args in worker.notice.values)


def test_repeated_empty_eof_switches_to_rest_without_5min_gap(monkeypatch):
    worker_module = _load_worker(monkeypatch)
    # A server response that only advances nextPageToken is NOT a stable stream.
    outcomes = [iter([{"items": [], "nextPageToken": str(i)}]) for i in range(1, 10)]
    worker, _ = _monitor(worker_module, outcomes)
    api = _FakeRestAPI()
    worker._run_stream(None, api, None, datetime.now(timezone.utc))
    assert len(worker._stream.requests) == 3
    assert worker.failed.values == []
    assert api.requests == [("CHAT", "3")]
    assert worker._stop_signal.waited[-1] == 120
    assert max(worker._stop_signal.waited) <= 120
    assert any("REST" in args[0] for args in worker.notice.values)


def test_transient_rpc_error_is_logged_and_retried(monkeypatch):
    worker_module = _load_worker(monkeypatch)
    outcomes = [_RpcError(grpc.StatusCode.UNAVAILABLE),
                iter([{"offlineAt": "2026-11-11T00:00:00Z"}])]
    worker, _ = _monitor(worker_module, outcomes)
    worker._run_stream(None, None, None, datetime.now(timezone.utc))
    assert len(worker._stream.requests) == 2
    assert worker.failed.values == []
    assert any("UNAVAILABLE" in args[0] for args in worker.notice.values)


def test_resource_exhausted_stops_without_retry(monkeypatch):
    worker_module = _load_worker(monkeypatch)
    worker, _ = _monitor(worker_module,
                         [_RpcError(grpc.StatusCode.RESOURCE_EXHAUSTED,
                                    "quotaExceeded")])
    worker._run_stream(None, None, None, datetime.now(timezone.utc))
    assert len(worker._stream.requests) == 1
    assert worker._fatal_error
    assert "クォータ超過" in worker.failed.values[0][0]


def test_auth_error_stops_without_retry(monkeypatch):
    worker_module = _load_worker(monkeypatch)
    worker, _ = _monitor(worker_module, [_RpcError(grpc.StatusCode.UNAUTHENTICATED)])
    worker._run_stream(None, None, None, datetime.now(timezone.utc))
    assert len(worker._stream.requests) == 1
    assert worker._fatal_error
    assert "UNAUTHENTICATED" in worker.failed.values[0][0]


def test_resource_exhausted_rate_limit_uses_rest_not_fatal(monkeypatch):
    worker_module = _load_worker(monkeypatch)
    worker, _ = _monitor(worker_module,
                         [_RpcError(grpc.StatusCode.RESOURCE_EXHAUSTED,
                                    "Requests too frequent")])
    api = _FakeRestAPI()
    worker._run_stream(None, api, None, datetime.now(timezone.utc))
    assert not worker._fatal_error
    assert api.requests == [("CHAT", None)]
    assert worker._stop_signal.waited[0] == 120


def test_fallback_rest_respects_minimum_120_even_if_config_is_short(monkeypatch):
    worker_module = _load_worker(monkeypatch)
    worker, _ = _monitor(worker_module, [])
    api = _FakeRestAPI()
    worker._run_rest(None, api, None, datetime.now(timezone.utc), fallback=True)
    assert api.requests == [("CHAT", None)]
    assert any("最短120秒" in args[0] for args in worker.status.values)
