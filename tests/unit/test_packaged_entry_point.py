"""A frozen multiprocessing helper must not start another desktop window."""

import builtins
import io
import json
import multiprocessing
import os
import runpy
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

ENTRY_POINT = Path(__file__).resolve().parents[2] / "packaging" / "launch.py"


def test_normal_entry_dispatches_freeze_support_before_desktop(monkeypatch):
    events = []
    monkeypatch.setattr(multiprocessing, "freeze_support", lambda: events.append("dispatch"))
    monkeypatch.setitem(
        sys.modules,
        "camoufox_pm.desktop",
        SimpleNamespace(
            main=lambda: events.append("desktop"),
            finish_packaged_desktop=lambda: events.append("finish"),
        ),
    )
    runpy.run_path(str(ENTRY_POINT), run_name="__main__")
    assert events == ["dispatch", "desktop", "finish"]


def test_failed_desktop_never_takes_successful_process_exit(monkeypatch):
    monkeypatch.setattr(multiprocessing, "freeze_support", lambda: None)
    finished = []

    def fail():
        raise SystemExit(1)

    monkeypatch.setitem(
        sys.modules,
        "camoufox_pm.desktop",
        SimpleNamespace(main=fail, finish_packaged_desktop=lambda: finished.append(True)),
    )
    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(ENTRY_POINT), run_name="__main__")
    assert result.value.code == 1
    assert finished == []


@pytest.mark.parametrize(
    "arguments",
    [
        [
            "camoufox-pm",
            "-B",
            "-S",
            "-I",
            "-c",
            "from multiprocessing.resource_tracker import main;main(22)",
        ],
        ["camoufox-pm", "--multiprocessing-fork", "tracker_fd=6", "pipe_handle=8"],
    ],
)
def test_helper_dispatch_exits_without_importing_desktop(monkeypatch, arguments):
    monkeypatch.setattr(sys, "argv", arguments)
    imports = []
    real_import = builtins.__import__

    def record_import(name, *args, **kwargs):
        if name == "camoufox_pm.desktop":
            imports.append(name)
        return real_import(name, *args, **kwargs)

    def helper_dispatch():
        # PyInstaller's runtime hook handles these arguments and exits the
        # helper when its protocol ends. The app must never continue past it.
        assert sys.argv == arguments
        raise SystemExit(0)

    monkeypatch.setattr(builtins, "__import__", record_import)
    monkeypatch.setattr(multiprocessing, "freeze_support", helper_dispatch)
    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(ENTRY_POINT), run_name="__main__")
    assert result.value.code == 0
    assert imports == []


def test_sdk_renderer_child_uses_pipes_without_opening_desktop(monkeypatch, capsys):
    from playwright import sync_api

    probe = MagicMock()
    browser = probe.return_value.__enter__.return_value.firefox.launch.return_value
    browser.new_page.return_value.evaluate.return_value = ["test vendor", "test renderer"]
    monkeypatch.setattr(sync_api, "sync_playwright", probe)
    monkeypatch.setitem(
        sys.modules,
        "camoufox_pm.desktop",
        SimpleNamespace(
            main=lambda: pytest.fail("Renderer helper opened desktop"),
            finish_packaged_desktop=lambda: None,
        ),
    )
    monkeypatch.setattr(sys, "argv", ["camoufox-pm", "-m", "camoucore.camoufox.host_rendering"])
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "executable_path": "test-executable",
                    "headless": True,
                    "env": {},
                    "prefs": {},
                }
            )
        ),
    )
    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(ENTRY_POINT), run_name="__main__")
    assert result.value.code == 0
    assert json.loads(capsys.readouterr().out) == ["test vendor", "test renderer"]
    browser.close.assert_called_once_with()


@pytest.mark.browser
def test_time_real_frozen_renderer_probe(monkeypatch):
    """Run the same cold renderer child as the installed manager, without opening the UI."""
    binary = os.environ.get("CPM_TEST_FROZEN_DESKTOP")
    if not binary:
        pytest.skip("Requires a packaged desktop executable")
    from camoucore.camoufox import host_rendering
    from camoufox.multiversion import get_active_path
    from camoufox.pkgman import launch_path

    from camoufox_pm.core.renderer_probe import configure_renderer_probe

    selected = get_active_path()
    assert selected is not None, "Install the paired browser before timing the renderer probe"
    configure_renderer_probe()
    # The SDK normally runs with the packaged manager as sys.executable.
    monkeypatch.setattr(sys, "executable", str(Path(binary).resolve(strict=True)))
    started = time.monotonic()
    try:
        # Exercise the uncached path so an earlier launch cannot satisfy the check.
        renderer = host_rendering._probe_host_gpu(
            launch_path(selected), True, tuple(os.environ.items()), ()
        )
    finally:
        print(
            f"Frozen renderer round trip: {time.monotonic() - started:.1f} s "
            f"(watchdog {host_rendering.HOST_GPU_PROBE_TIMEOUT_S:g} s)"
        )
    assert renderer is None or (
        len(renderer) == 2 and all(isinstance(value, str) for value in renderer)
    )
