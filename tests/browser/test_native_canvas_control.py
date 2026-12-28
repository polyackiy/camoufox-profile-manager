"""Opt-in native Firefox control for Windows machine-level canvas diagnostics.

This is not a product warmup: the control retains exact restart equality and
its failure artifacts, then CI runs the unchanged manager test independently.
Record the packaged Firefox version separately from the paired Camoufox build.
"""

import hashlib
import os
import re
import sys

import pytest
from playwright.async_api import async_playwright

from tests.browser.test_fingerprint_stability import (
    CANVAS_DIAGNOSTIC,
    canvas_profile_diagnostic,
    save_canvas_diagnostic,
)

# Reuse the same post-PNG getImageData read as the pixel hash. Only the
# synthetic control carries these bytes between adjacent launches in memory.
_WIDTH, _HEIGHT = 240, 60
_NATIVE_DIAGNOSTIC = CANVAS_DIAGNOSTIC.replace(
    "return {value, pixelHash,", "return {rgba: Array.from(pixelBytes), value, pixelHash,", 1
)


def windows_renderer_host() -> dict:
    """Fixed diagnostic fields for comparisons across Windows image upgrades."""
    version = getattr(sys, "getwindowsversion", None)
    image = os.environ.get("ImageOS", "")
    release = os.environ.get("ImageVersion", "")
    return {
        "build": version().build if version else None,
        "imageOS": image if re.fullmatch(r"win[0-9]{2,4}", image) else None,
        "imageVersion": release
        if re.fullmatch(r"[0-9]{8}\.[0-9]{1,6}\.[0-9]{1,4}", release)
        else None,
    }


def pixel_difference(previous: bytes, current: bytes) -> dict:
    """Bounded RGBA statistics for the fixed 240 x 60 synthetic drawing."""
    if len(previous) != _WIDTH * _HEIGHT * 4 or len(current) != len(previous):
        raise ValueError("Unexpected synthetic canvas dimensions")
    left, top, right, bottom = _WIDTH, _HEIGHT, 0, 0
    count = 0
    maxima = [0, 0, 0, 0]
    for offset in range(0, len(current), 4):
        if previous[offset : offset + 4] == current[offset : offset + 4]:
            continue
        count += 1
        y, x = divmod(offset // 4, _WIDTH)
        left, top = min(left, x), min(top, y)
        right, bottom = max(right, x), max(bottom, y)
        for channel in range(4):
            i = offset + channel
            maxima[channel] = max(maxima[channel], abs(current[i] - previous[i]))
    return {
        "changedPixels": count,
        "boundingBox": {"left": left, "top": top, "right": right, "bottom": bottom}
        if count
        else None,
        "maxChannelDelta": dict(zip("rgba", maxima, strict=True)),
    }


async def capture_native_canvas(profile_directory, url, *, observe_processes=None):
    """One independent native browser/driver launch of the fixed synthetic draw."""
    async with async_playwright() as playwright:
        context = await playwright.firefox.launch_persistent_context(
            user_data_dir=str(profile_directory),
            headless=True,
            locale="en-US",
            firefox_user_prefs={
                "privacy.baselineFingerprintingProtection": False,
                "privacy.fingerprintingProtection": False,
                "privacy.resistFingerprinting": False,
            },
        )
        if observe_processes is not None:
            observe_processes(playwright)
        try:
            page = await context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            snapshot = await page.evaluate(_NATIVE_DIAGNOSTIC)
            pixels = bytes(snapshot.pop("rgba"))
            record = {
                **{key: value for key, value in snapshot.items() if key != "value"},
                "pngHash": hashlib.sha256(snapshot["value"].encode()).hexdigest()[:16],
                "engine": "Playwright packaged Firefox",
                "windowsHost": windows_renderer_host(),
                "engineVersion": context.browser.version if context.browser else "unavailable",
            }
        finally:
            if observe_processes is not None:
                observe_processes(playwright)
            await context.close()
    record.update(canvas_profile_diagnostic(profile_directory))
    return record, snapshot["value"], pixels


@pytest.mark.browser
@pytest.mark.asyncio
@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("CPM_NATIVE_CANVAS_CONTROL") != "1",
    reason="Opt-in fresh Windows runner diagnostic with packaged Playwright Firefox",
)
async def test_native_firefox_canvas_survives_a_relaunch(tmp_path, local_sites):
    records = []
    drawings = []
    previous_pixels = None
    for number in (1, 2):
        record, value, pixels = await capture_native_canvas(tmp_path / "native", local_sites.first)
        if previous_pixels is not None:
            record["pixelDifference"] = pixel_difference(previous_pixels, pixels)
        previous_pixels = pixels
        record["phase"] = "initial" if number == 1 else "restart"
        records.append(record)
        drawings.append(value)
        directory = os.environ.get("CPM_CANVAS_DIAGNOSTIC_DIR")
        if directory:
            save_canvas_diagnostic(directory, number, value, record)
    if drawings[0] != drawings[1]:
        pytest.fail(f"native Firefox canvas drifted: {records}")
