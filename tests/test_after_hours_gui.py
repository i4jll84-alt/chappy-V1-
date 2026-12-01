"""Exercise Rakuten launcher cutoff and bounded Tk startup recovery."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from trading_system import desktop_launcher as gui
from trading_system import tk_startup


def instant(value):
    return datetime.fromisoformat(value)


def ns(value):
    return int(instant(value).timestamp()) * 1_000_000_000


def view(tmp_path, selected):
    screen = SimpleNamespace(
        project=tmp_path,
        settings=gui.default_settings(),
        settings_path=tmp_path / "settings.json",
        selected=lambda: list(selected),
        busy=lambda _: False,
        workbook=tmp_path / "fixture.xlsx",
        children={},
        stopping=set(),
        message=Mock(),
    )
    screen.open_workbook = lambda cutoff: gui.Launcher.open_workbook(screen, cutoff)
    return screen


@pytest.mark.parametrize(
    "at,exists,opens,starts",
    [
        ("2026-11-02T15:58:59+09:00", True, 1, 1),
        ("2026-11-02T15:58:59+09:00", False, 0, 0),
        ("2026-11-02T15:59:00+09:00", False, 0, 1),
        ("2026-11-02T15:59:59+09:00", True, 0, 1),
        ("2026-11-02T07:00:00+00:00", False, 0, 1),
        ("2026-11-02T16:01:00+09:00", True, 0, 1),
    ],
)
def test_rakuten_workbook_and_launch_boundary(tmp_path, monkeypatch, at, exists, opens, starts):
    screen = view(tmp_path, ["rakuten"])
    if exists:
        screen.workbook.touch()
    shell_open, child, error = Mock(), Mock(), Mock()
    monkeypatch.setattr(gui, "time_ns", lambda: ns(at))
    monkeypatch.setattr(gui.os, "startfile", shell_open, raising=False)
    monkeypatch.setattr(gui.subprocess, "Popen", child)
    monkeypatch.setattr("tkinter.messagebox.showerror", error)
    gui.Launcher.start(screen)
    assert shell_open.call_count == opens
    assert child.call_count == starts
    assert error.call_count == 1 - starts
    if starts:
        command = child.call_args.args[0]
        cutoff = command[command.index("-RecoveryCutoffUnix") + 1]
        assert int(cutoff) == int(instant("2026-11-02T15:59:00+09:00").timestamp())


def test_manual_workbook_button_opens_even_after_close(tmp_path, monkeypatch):
    screen = view(tmp_path, ["rakuten"])
    screen.workbook.touch()
    shell_open = Mock()
    monkeypatch.setattr(gui.os, "startfile", shell_open, raising=False)
    clock = [ns("2026-11-02T16:00:00+09:00")]
    monkeypatch.setattr(gui, "time_ns", lambda: clock[0])
    assert gui.Launcher.open_workbook(screen)
    shell_open.assert_called_once_with(screen.workbook)
    shell_open.reset_mock()
    clock[0] = ns("2026-11-03T09:00:00+09:00")
    assert gui.Launcher.open_workbook(screen)
    shell_open.assert_called_once_with(screen.workbook)


def test_elapsed_cutoff_between_preflight_and_native_open(tmp_path, monkeypatch):
    screen = view(tmp_path, ["rakuten"])
    screen.workbook.touch()
    start = ns("2026-11-02T15:58:59+09:00")
    cutoff = gui.rss_cutoff(start)
    monkeypatch.setattr(gui, "time_ns", lambda: ns("2026-11-02T15:59:00+09:00"))
    monkeypatch.setattr(gui.os, "startfile", Mock(side_effect=AssertionError), raising=False)
    assert gui.Launcher.open_workbook(screen, cutoff) is None


@pytest.mark.parametrize(
    "message",
    [
        "Can't find a usable init.tcl",
        "Can't find a usable tk.tcl",
        'invalid command name "tcl_findLibrary"',
    ],
)
def test_prompt_recovers_from_transient_library_read(monkeypatch, message):
    import tkinter as tk

    window = object()
    create = Mock(side_effect=[tk.TclError(message), window])
    monkeypatch.setattr(tk, "Tk", create)
    delay = Mock()
    monkeypatch.setattr(tk_startup, "sleep", delay)
    assert tk_startup.create_window(tk, lambda: None) is window
    delay.assert_called_once_with(0.05)
    assert create.call_count == 2


@pytest.mark.parametrize("reason", ["operator_stop", "daytime_1600"])
def test_stop_during_tk_retry_prevents_another_window(monkeypatch, reason):
    import tkinter as tk

    pending_stop = []
    create = Mock(side_effect=tk.TclError("Can't find a usable tk.tcl"))
    monkeypatch.setattr(tk, "Tk", create)
    monkeypatch.setattr(tk_startup, "sleep", lambda _: pending_stop.append(reason))
    assert tk_startup.create_window(tk, lambda: next(iter(pending_stop), None)) is None
    create.assert_called_once()


@pytest.mark.parametrize(
    "message,attempts", [("Can't find a usable tk.tcl", 3), ("other Tk failure", 1)]
)
def test_persistent_or_unrelated_tk_error_is_reported(monkeypatch, message, attempts):
    import tkinter as tk

    create = Mock(side_effect=tk.TclError(message))
    monkeypatch.setattr(tk, "Tk", create)
    delay = Mock()
    monkeypatch.setattr(tk_startup, "sleep", delay)
    with pytest.raises(tk.TclError, match=message):
        tk_startup.create_window(tk, lambda: None)
    assert create.call_count == attempts and delay.call_count == attempts - 1
