"""Offline tests of the actual GUI startup callbacks, with Qt/API doubles.

No real Qt event loop, network, or moderation API is used.
"""
import importlib.util
import logging
import sys
import types
from dataclasses import replace
from pathlib import Path

import pytest

from livechat_guard.settings import Settings, load_settings, save_settings


class Signal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def emit(self, *args):
        for slot in self.slots:
            slot(*args)


class Job:
    def __init__(self, *args):
        self.args = args
        self.running = False
        for name in ('completed', 'failed', 'finished', 'notification', 'status', 'notice'):
            setattr(self, name, Signal())

    def isRunning(self):
        return self.running

    def start(self):
        self.running = True

    def complete(self, result=None, error=None):
        if error is None:
            self.completed.emit(result)
        else:
            self.failed.emit(error)
        self.running = False
        self.finished.emit()

    def stop(self):
        self.running = False


class Widget:
    def __init__(self):
        self.enabled = True
        self.text = ''
        self.items = []
        self.index = 0

    def setEnabled(self, value):
        self.enabled = value

    def setText(self, text):
        self.text = text

    def currentText(self):
        return self.text

    def clear(self):
        self.items = []
        self.index = 0

    def addItem(self, title, data):
        self.items.append(data)

    def setCurrentIndex(self, index):
        self.index = index

    def currentData(self):
        return self.items[self.index] if self.items else None


class Dialog:
    class StandardButton:
        Yes = 1
        No = 2

    answer = StandardButton.No
    calls = 0

    @classmethod
    def question(cls, *args):
        cls.calls += 1
        return cls.answer

    @staticmethod
    def warning(*args):
        pass

    information = warning


@pytest.fixture
def gui(monkeypatch):
    def stub(name, attrs):
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, mod)
        return mod

    stub('PySide6', {})
    stub('PySide6.QtCore', {name: object for name in ('Qt', 'QTimer', 'QUrl')})
    stub('PySide6.QtGui', {'QDesktopServices': object})
    names = ('QApplication QCheckBox QComboBox QFileDialog QFormLayout QGroupBox QHBoxLayout '
             'QHeaderView QInputDialog QLabel QLineEdit QMainWindow QPlainTextEdit QProgressBar '
             'QPushButton QScrollArea QSpinBox QTabWidget QTableWidget QTableWidgetItem QVBoxLayout QWidget')
    stub('PySide6.QtWidgets', dict.fromkeys(names.split(), object) | {'QMessageBox': Dialog})
    stub('livechat_guard.auth', {'disconnect_google': lambda: None})
    stub('livechat_guard.worker', dict.fromkeys(('AuthThread', 'BanLiftThread', 'BroadcastThread', 'MonitorThread'), Job))
    path = Path(__file__).resolve().parents[1] / 'src/livechat_guard/gui.py'
    spec = importlib.util.spec_from_file_location('livechat_guard._startup_gui_test', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, 'get_logger', lambda: logging.getLogger('startup-test'))
    Dialog.calls = 0
    Dialog.answer = Dialog.StandardButton.No
    return mod


def window(gui, **settings):
    w = gui.MainWindow.__new__(gui.MainWindow)
    w.saved = Settings(**settings)
    w._closing = w._fetch_in_progress = w._startup_attempted = False
    w._startup_settings = None
    w.broadcast_job = w.auth_job = w.monitor = w.unban_job = None
    w.broadcasts = []
    w.db_path = Path('not-used.sqlite3')
    for name in ('fetch_button', 'start_button', 'stop_button', 'login_button', 'disconnect_button',
                 'broadcast_combo', 'connection', 'monitor_state', 'mode'):
        setattr(w, name, Widget())
    w._update_unban_button = lambda: None
    w._collect = lambda: replace(w.saved)
    w._save_settings = lambda: True
    return w


STREAM = {'id': 'video1', 'title': '配信1', 'chat_id': 'chat1'}


def test_one_live_starts_once(gui):
    w = window(gui)
    w._auto_startup()
    job = w.broadcast_job
    w._auto_startup()
    w._fetch_broadcasts()
    assert w.broadcast_job is job
    assert not w.start_button.enabled
    job.complete([STREAM])
    assert w.monitor.isRunning()
    assert w.monitor.args[2] == STREAM
    assert w.monitor.args[0].dry_run
    assert Dialog.calls == 0
    w._stop()
    w._monitor_finished()
    w._auto_startup()
    assert not w.monitor.isRunning()
    assert w.broadcast_job is job


@pytest.mark.parametrize('streams', [[], [STREAM, dict(STREAM, id='video2')]])
def test_zero_or_multiple_no_auto_start(gui, streams):
    w = window(gui)
    w._auto_startup()
    job = w.broadcast_job
    job.complete(streams)
    assert w.monitor is None
    assert w.start_button.enabled == bool(streams)
    assert w.fetch_button.enabled
    w._auto_startup()
    assert w.broadcast_job is job


def test_disabled(gui):
    w = window(gui, auto_start_on_launch=False)
    w._auto_startup()
    assert w.broadcast_job is None


@pytest.mark.parametrize('error', ['未認証です', 'quotaExceeded', 'network error'])
def test_error_no_retry(gui, error):
    w = window(gui)
    w._auto_startup()
    job = w.broadcast_job
    job.complete(error=error)
    assert w.monitor is None
    assert error in w.connection.text
    assert not w.start_button.enabled
    w._auto_startup()
    assert w.broadcast_job is job


@pytest.mark.parametrize('opt_in, answer, expected_calls, starts', [
    (False, Dialog.StandardButton.No, 1, False),
    (False, Dialog.StandardButton.Yes, 1, True),
    (True, Dialog.StandardButton.No, 0, True),
])
def test_real_moderation_requires_confirmation_or_opt_in(gui, opt_in, answer, expected_calls, starts):
    w = window(gui, dry_run=False, auto_start_real_moderation=opt_in)
    Dialog.answer = answer
    w._auto_startup()
    w.broadcast_job.complete([STREAM])
    assert (w.monitor is not None) == starts
    assert Dialog.calls == expected_calls


def test_manual_fetch_never_auto_starts_and_manual_start_confirms(gui):
    w = window(gui, dry_run=False, auto_start_real_moderation=True)
    w._fetch_broadcasts()
    w.broadcast_job.complete([STREAM])
    assert w.monitor is None
    w._start()
    assert Dialog.calls == 1
    assert w.monitor is None


def test_changed_settings_cancel_start(gui):
    w = window(gui)
    w._auto_startup()
    w._collect = lambda: replace(w.saved, dry_run=False)
    w.broadcast_job.complete([STREAM])
    assert w.monitor is None
    assert '設定が変更' in w.connection.text


def test_closing_cancels_start(gui):
    w = window(gui)
    w._auto_startup()
    w._closing = True
    w.broadcast_job.complete([STREAM])
    assert w.monitor is None


def test_old_settings_and_roundtrip(tmp_path):
    path = tmp_path / 'settings.json'
    path.write_text('{"dry_run": false}', encoding='utf-8')
    s = load_settings(path)
    assert s.auto_start_on_launch is True
    assert s.auto_start_real_moderation is False
    assert s.dry_run is False
    s.auto_start_real_moderation = True
    save_settings(s, path)
    assert load_settings(path) == s
