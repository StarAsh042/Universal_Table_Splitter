"""入口分派测试：python -m 走 CLI/GUI，以及 GUI 启动顺序与退出码。"""

from __future__ import annotations

from universal_table_splitter import __main__ as entrypoint
from universal_table_splitter import cli
from universal_table_splitter.config import APP_NAME, APP_SLUG
from universal_table_splitter.ui import app as app_module


def test_main_dispatches_arguments_to_cli(monkeypatch):
    received = []
    monkeypatch.setattr(cli, "main", lambda argv: received.append(list(argv)) or 7)
    monkeypatch.setattr(entrypoint.sys, "argv", ["table-splitter", "in.csv", "--lang", "en"])

    assert entrypoint.main() == 7
    assert received == [["in.csv", "--lang", "en"]]


def test_main_dispatches_no_arguments_to_gui(monkeypatch):
    monkeypatch.setattr(app_module, "main", lambda: 5)
    monkeypatch.setattr(entrypoint.sys, "argv", ["table-splitter"])

    assert entrypoint.main() == 5


def test_app_main_configures_logging_metadata_and_event_loop(monkeypatch):
    events = []

    class FakeApplication:
        def setApplicationName(self, value):
            events.append(("name", value))

        def setApplicationDisplayName(self, value):
            events.append(("display", value))

        def setOrganizationName(self, value):
            events.append(("org", value))

        def setApplicationVersion(self, value):
            events.append(("version", value))

        def exec(self):
            events.append("exec")
            return 5

    class FakeWindow:
        def __init__(self, settings):
            events.append(("window", settings))

        def show(self):
            events.append("show")

    class FakeSettings:
        @classmethod
        def load(cls):
            events.append("settings")
            return "sentinel"

    def fake_application(argv):
        events.append(("qapp", list(argv)))
        return FakeApplication()

    monkeypatch.setattr(app_module, "setup_logging", lambda: events.append("logging"))
    monkeypatch.setattr(app_module, "QApplication", fake_application)
    monkeypatch.setattr(app_module, "apply_dark_theme", lambda app: events.append("theme"))
    monkeypatch.setattr(app_module, "MainWindow", FakeWindow)
    monkeypatch.setattr(app_module, "Settings", FakeSettings)
    monkeypatch.setattr(app_module.sys, "argv", ["table-splitter"])

    assert app_module.main() == 5
    assert events == [
        "logging",
        ("qapp", ["table-splitter"]),
        ("name", APP_NAME),
        ("display", APP_NAME),
        ("org", APP_SLUG),
        ("version", app_module.__version__),
        "theme",
        "settings",
        ("window", "sentinel"),
        "show",
        "exec",
    ]
