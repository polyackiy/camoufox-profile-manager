"""Bounded CI renderer preparation must expose cold drift and fail closed."""

import base64
import json
from contextlib import nullcontext

import pytest
from scripts import prepare_ci_windows_renderer as preflight

from tests.browser import test_native_canvas_control as native
from tests.browser.support import LocalSites

BLANK = bytes(240 * 60 * 4)


def changed_pixel():
    pixels = bytearray(BLANK)
    offset = (27 * 240 + 29) * 4
    pixels[offset : offset + 4] = bytes([5, 0, 24, 1])
    return bytes(pixels)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "drawings,hashes,cold_transition",
    [
        (["cold", "warm", "warm"], ["a", "b", "b"], True),
        # Identical diagnostic labels must never hide a change in the actual PNG.
        (["cold", "warm", "warm"], ["a", "a", "a"], True),
        (["warm", "warm"], ["b", "b"], False),
    ],
)
async def test_preflight_requires_last_two_matches_keeps_every_baseline_and_warns(
    monkeypatch, tmp_path, capsys, drawings, hashes, cold_transition
):
    expected_launches = len(drawings)
    calls = []

    async def capture(profile, url, **kwargs):
        calls.append(profile)
        assert url == "http://127.0.0.1:1234/"
        return (
            {
                "pngHash": hashes[len(calls) - 1],
                "engineVersion": "153.0",
                "windowsHost": {"build": 26100},
            },
            "data:image/png;base64," + base64.b64encode(drawings[len(calls) - 1].encode()).decode(),
            changed_pixel() if len(calls) == 1 and cold_transition else BLANK,
        )

    monkeypatch.setattr(preflight, "capture_native_canvas", capture)
    monkeypatch.setattr(
        preflight,
        "serve_local_sites",
        lambda: nullcontext(LocalSites("http://127.0.0.1:1234/", "http://localhost:1234/")),
    )
    result = await preflight.prepare_renderer(tmp_path)
    assert len(result) == len(calls) == expected_launches
    assert len(set(calls)) == expected_launches
    assert all(not profile.parent.exists() for profile in calls)
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["converged"] is True
    assert summary["coldTransition"] is cold_transition
    assert summary["hashes"] == hashes
    assert summary["maxLaunches"] == 3
    assert summary["windowsHost"] == {"build": 26100}
    assert [diff["changedPixels"] for diff in summary["pixelDifferences"]] == (
        [1, 0] if cold_transition else [0]
    )
    for index, diff in enumerate(summary["pixelDifferences"], 2):
        metadata = json.loads((tmp_path / f"launch-{index}.json").read_text())
        assert metadata["pixelDifference"] == diff
        assert "rgba" not in metadata
    assert ("::warning::" in capsys.readouterr().out) is cold_transition
    for number in range(1, expected_launches + 1):
        assert (tmp_path / f"launch-{number}.png").read_bytes() == drawings[number - 1].encode()
        assert (
            json.loads((tmp_path / f"launch-{number}.json").read_text())["pngHash"]
            == hashes[number - 1]
        )


@pytest.mark.asyncio
async def test_nonconvergent_renderer_hard_fails_after_three_and_retains_evidence(
    monkeypatch, tmp_path
):
    calls = []

    async def capture(profile, _url, **kwargs):
        calls.append(profile)
        return (
            {"pngHash": str(len(calls)), "engineVersion": "153.0", "windowsHost": {"build": 26100}},
            "data:image/png;base64," + base64.b64encode(str(len(calls)).encode()).decode(),
            BLANK,
        )

    monkeypatch.setattr(preflight, "capture_native_canvas", capture)
    monkeypatch.setattr(
        preflight, "serve_local_sites", lambda: nullcontext(LocalSites("local", "local"))
    )
    with pytest.raises(preflight.RendererNotStable):
        await preflight.prepare_renderer(tmp_path)
    assert len(calls) == 3
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["converged"] is False and summary["hashes"] == ["1", "2", "3"]
    assert (tmp_path / "launch-3.png").is_file()
    # Pixel equality cannot override different complete PNGs.
    assert [diff["changedPixels"] for diff in summary["pixelDifferences"]] == [0, 0]


def test_native_launch_error_returns_failure_without_dumping_private_details(
    monkeypatch, tmp_path, capsys
):
    async def fail(_directory):
        raise RuntimeError("synthetic-private-error-detail")

    monkeypatch.setattr(preflight, "prepare_renderer", fail)
    monkeypatch.setattr(preflight.sys, "platform", "win32")
    monkeypatch.setattr(preflight.sys, "argv", ["preflight", "--output", str(tmp_path)])
    assert preflight.main() == 1
    message = capsys.readouterr().err
    assert "::error::" in message
    assert "synthetic-private-error-detail" not in message


def test_pixel_difference_counts_coordinates_once_and_keeps_channel_maxima():
    assert native.pixel_difference(changed_pixel(), BLANK) == {
        "changedPixels": 1,
        "boundingBox": {"left": 29, "top": 27, "right": 29, "bottom": 27},
        "maxChannelDelta": {"r": 5, "g": 0, "b": 24, "a": 1},
    }
    other = bytearray(BLANK)
    other[:4] = bytes([1, 9, 2, 0])
    other[-1] = 255
    assert native.pixel_difference(changed_pixel(), bytes(other)) == {
        "changedPixels": 3,
        "boundingBox": {"left": 0, "top": 0, "right": 239, "bottom": 59},
        "maxChannelDelta": {"r": 5, "g": 9, "b": 24, "a": 255},
    }


def test_pixel_difference_rejects_bad_dimensions_and_bounds_output():
    with pytest.raises(ValueError):
        native.pixel_difference(BLANK, BLANK[:-4])
    with pytest.raises(ValueError):
        native.pixel_difference(BLANK * 2, BLANK * 2)
    assert native.pixel_difference(BLANK, BLANK)["boundingBox"] is None
    diff = native.pixel_difference(BLANK, b"\xff" * len(BLANK))
    assert diff["changedPixels"] == 240 * 60
    assert len(json.dumps(diff)) < 200


@pytest.mark.asyncio
async def test_strict_native_control_exports_diff_and_fails_on_exact_png_change(
    tmp_path, monkeypatch
):
    captures = iter([(BLANK, "first"), (changed_pixel(), "second")])

    async def capture(*args):
        pixels, value = next(captures)
        return {"pngHash": "collision"}, value, pixels

    monkeypatch.setenv("CPM_CANVAS_DIAGNOSTIC_DIR", str(tmp_path))
    monkeypatch.setattr(native, "capture_native_canvas", capture)
    with pytest.raises(pytest.fail.Exception, match="native Firefox canvas drifted"):
        await native.test_native_firefox_canvas_survives_a_relaunch(
            tmp_path, LocalSites("local", "local")
        )
    restart = json.loads((tmp_path / "launch-2.json").read_text())
    assert restart["pngHash"] == "collision"
    assert restart["pixelDifference"] == native.pixel_difference(BLANK, changed_pixel())


def test_windows_host_metadata_excludes_machine_details(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(
        native, "sys", SimpleNamespace(getwindowsversion=lambda: SimpleNamespace(build=26100))
    )
    monkeypatch.setenv("ImageOS", "win25")
    monkeypatch.setenv("ImageVersion", "20261213.340.1")
    assert native.windows_renderer_host() == {
        "build": 26100,
        "imageOS": "win25",
        "imageVersion": "20261213.340.1",
    }
    monkeypatch.setenv("ImageOS", "win25/private-host")
    monkeypatch.setenv("ImageVersion", "20261213.340.1\nprivate")
    assert native.windows_renderer_host() == {
        "build": 26100,
        "imageOS": None,
        "imageVersion": None,
    }
