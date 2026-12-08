"""The renderer helper keeps a bounded deadline on cold Windows and Intel macOS launches."""

import platform
import subprocess
import sys
from unittest.mock import Mock

import pytest
from camoucore.camoufox import host_rendering

from camoufox_pm.core import browser_session, fingerprint_store


@pytest.mark.parametrize(
    ("system", "machine", "required", "success"),
    [
        ("darwin", "x86_64", 40, True),
        ("win32", "AMD64", 40, True),
        ("win32", "AMD64", 120, False),
        ("darwin", "arm64", 40, False),
        ("linux", "x86_64", 40, False),
        ("darwin", "x86_64", 120, False),
    ],
)
def test_renderer_child_finishes_or_is_terminated_within_platform_budget(
    monkeypatch, system, machine, required, success
):
    # Isolate a cold manager process with the SDK's original watchdog.
    monkeypatch.setattr(host_rendering, "HOST_GPU_PROBE_TIMEOUT_S", 30.0)
    monkeypatch.setattr(sys, "platform", system)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    child = Mock(returncode=0)

    def communicate(request=None, timeout=None):
        if request is not None and required > timeout:
            raise subprocess.TimeoutExpired("synthetic renderer", timeout)
        return '["vendor","renderer"]', ""

    child.communicate.side_effect = communicate
    monkeypatch.setattr(host_rendering.subprocess, "Popen", lambda *args, **kwargs: child)
    browser_session._browser_launch_options({"headless": True})
    if success:
        assert host_rendering._probe_host_gpu("synthetic", True, (), ()) == ("vendor", "renderer")
        child.terminate.assert_not_called()
    else:
        with pytest.raises(TimeoutError):
            host_rendering._probe_host_gpu("synthetic", True, (), ())
        child.terminate.assert_called_once_with()


@pytest.mark.parametrize(("system", "machine"), [("darwin", "x86_64"), ("win32", "AMD64")])
@pytest.mark.parametrize(("prior", "expected"), [(30.0, 90.0), (110.0, 110.0)])
def test_pin_resolution_configures_the_probe_before_reading_the_renderer(
    monkeypatch, prior, expected, system, machine
):
    from camoufox import utils

    monkeypatch.setattr(sys, "platform", system)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    monkeypatch.setattr(host_rendering, "HOST_GPU_PROBE_TIMEOUT_S", prior)

    def resolve(**options):
        assert host_rendering.HOST_GPU_PROBE_TIMEOUT_S == expected
        return {"env": {"CAMOU_CONFIG_1": '{"navigator.platform": "MacIntel"}'}}

    monkeypatch.setattr(utils, "launch_options", resolve)
    assert fingerprint_store.resolve({"headless": True})["navigator.platform"] == "MacIntel"
