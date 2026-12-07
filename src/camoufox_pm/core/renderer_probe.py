"""Camoufox host renderer watchdog for Windows and Intel macOS."""

import platform
import sys


def configure_renderer_probe() -> None:
    if sys.platform == "win32" or (sys.platform == "darwin" and platform.machine() == "x86_64"):
        from camoucore.camoufox import host_rendering

        # The SDK's 30 s covers a cold helper, Playwright, Firefox, WebGL and
        # teardown. Allow half of a 180 s launch request for the auxiliary
        # browser on these hosts, leaving time for the persistent one. Keep
        # the SDK's kill/reap behavior and any higher limit set by the caller.
        host_rendering.HOST_GPU_PROBE_TIMEOUT_S = max(90.0, host_rendering.HOST_GPU_PROBE_TIMEOUT_S)
