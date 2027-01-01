"""日志初始化测试：路径脱敏、降级回退、编码安全化与异常钩子。"""

from __future__ import annotations

import logging
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from universal_table_splitter import logging_setup


@pytest.fixture
def log_env(tmp_path, monkeypatch):
    """隔离根 logger，避免测试替换/关闭 pytest 自己的日志处理器。"""
    root = logging.getLogger()
    old_handlers = list(root.handlers)
    old_level = root.level
    old_configured = logging_setup._configured
    old_sys_hook = sys.excepthook
    old_thread_hook = threading.excepthook
    for handler in old_handlers:
        root.removeHandler(handler)
    monkeypatch.setattr(logging_setup, "log_dir", lambda: tmp_path / "logs")
    try:
        yield logging_setup, tmp_path / "logs"
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
            handler.close()
        for handler in old_handlers:
            root.addHandler(handler)
        root.setLevel(old_level)
        logging_setup._configured = old_configured
        sys.excepthook = old_sys_hook
        threading.excepthook = old_thread_hook


def test_setup_logging_redacts_paths_and_reuses_configuration(log_env, capsys):
    ls, log_root = log_env
    target = ls.setup_logging(level=logging.INFO, console_level=logging.INFO, force=True)
    assert target == log_root / "app.log"

    logger = logging.getLogger("tests.redaction")
    logger.warning("failed at %s", r"C:\Users\alice\secret\data.csv")

    handler_count = len(logging.getLogger().handlers)
    assert ls.setup_logging(force=False) == target
    assert len(logging.getLogger().handlers) == handler_count

    file_text = target.read_text(encoding="utf-8")
    assert "failed at data.csv" in file_text
    assert "alice" not in file_text
    console = capsys.readouterr().err
    assert "failed at data.csv" in console
    assert "alice" not in console


def test_redact_paths_keeps_urls_and_strips_absolute_paths():
    assert logging_setup.redact_paths(r"failed C:\Users\alice\data.csv") == "failed data.csv"
    assert logging_setup.redact_paths("failed /home/alice/data.csv") == "failed data.csv"
    assert logging_setup.safe_log_path("") == "<path>"
    assert (
        logging_setup.redact_paths("see https://example.com/a/b") == "see https://example.com/a/b"
    )


def test_setup_logging_falls_back_to_console_when_log_dir_unwritable(
    log_env, tmp_path, monkeypatch, capsys
):
    ls, _ = log_env
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(ls, "log_dir", lambda: blocker / "logs")

    target = ls.setup_logging(console_level=logging.INFO, force=True)

    assert target == Path("<unavailable>")
    logging.getLogger("tests.fallback").warning("console only")
    assert "console only" in capsys.readouterr().err


@pytest.mark.parametrize("error_cls", [ValueError, OSError])
def test_make_console_encoding_safe_suppresses_reconfigure_errors(monkeypatch, error_cls):
    calls = []

    class _BrokenStream:
        def reconfigure(self, **kwargs):
            calls.append(kwargs)
            raise error_cls("closed")

    class _GoodStream:
        def reconfigure(self, **kwargs):
            calls.append(kwargs)

    monkeypatch.setattr(logging_setup.sys, "stdout", _BrokenStream())
    monkeypatch.setattr(logging_setup.sys, "stderr", _GoodStream())
    logging_setup.make_console_encoding_safe()

    assert calls == [{"errors": "replace"}, {"errors": "replace"}]


def test_make_console_encoding_safe_skips_streams_without_reconfigure(monkeypatch):
    monkeypatch.setattr(logging_setup.sys, "stdout", object())
    monkeypatch.setattr(logging_setup.sys, "stderr", object())
    logging_setup.make_console_encoding_safe()


def test_excepthooks_log_uncaught_errors_and_ignore_keyboard_interrupt(log_env):
    ls, log_root = log_env
    ls.setup_logging(level=logging.INFO, console_level=logging.CRITICAL, force=True)

    try:
        raise RuntimeError("boom at /home/alice/secret")  # noqa: TRY003, TRY301
    except RuntimeError:
        sys.excepthook(*sys.exc_info())
    sys.excepthook(KeyboardInterrupt, KeyboardInterrupt(), None)
    threading.excepthook(
        SimpleNamespace(
            exc_type=ValueError,
            exc_value=ValueError("thread at /tmp/alice/file.txt"),
            exc_traceback=None,
        )
    )

    text = (log_root / "app.log").read_text(encoding="utf-8")
    assert "uncaught exception" in text
    assert "RuntimeError: boom at secret" in text
    assert "ValueError: thread at file.txt" in text
    assert "KeyboardInterrupt" not in text
