"""CI-only native renderer precondition, never imported by the product.

Plain Firefox153 and Camoufox156 produced the same first-host Arial pixel
transition in native control run38319076724. Keep that cold result visible,
and require two consecutive exact native drawings before manager acceptance.
Evidence: https://github.com/polyackiy/camoufox-profile-manager/actions/runs/38319076724
Run from the repository root: python -m scripts.prepare_ci_windows_renderer.
"""

import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path

from tests.browser.support import serve_local_sites
from tests.browser.test_fingerprint_stability import save_canvas_diagnostic
from tests.browser.test_native_canvas_control import capture_native_canvas, pixel_difference


class RendererNotStable(RuntimeError):
    """The native renderer did not converge within the bounded precondition."""


async def prepare_renderer(output_directory: Path) -> list[dict]:
    output_directory.mkdir(parents=True, exist_ok=True)
    records = []
    previous_png = None
    previous_pixels = None
    cold_transition = False
    with tempfile.TemporaryDirectory(prefix="cpm-ci-native-renderer-") as temporary:
        with serve_local_sites() as sites:
            for number in range(1, 4):
                from camoufox_pm.core.browser_session import _OwnedProcessTree, _resolve_process_id

                owned = None

                def observe_processes(playwright):
                    nonlocal owned
                    if owned is None:
                        owned = _OwnedProcessTree(_resolve_process_id(playwright))
                    else:
                        owned.refresh()

                # Fresh profile and native browser/driver each time: convergence
                # must describe the host, not a warmed persistent test profile.
                record, png, pixels = await asyncio.wait_for(
                    capture_native_canvas(
                        Path(temporary) / f"native-{number}",
                        sites.first,
                        observe_processes=observe_processes,
                    ),
                    timeout=180,
                )
                if previous_pixels is not None:
                    record["pixelDifference"] = pixel_difference(previous_pixels, pixels)
                previous_pixels = pixels
                record["phase"] = f"host-preflight-{number}"
                try:
                    record["owned_children_remaining"] = (
                        min(8, sum(process.is_running() for process in owned.children))
                        if owned is not None and owned.root is not None
                        else None
                    )
                except Exception:
                    record["owned_children_remaining"] = None
                records.append(record)
                save_canvas_diagnostic(output_directory, number, png, record)
                hashes = [entry["pngHash"] for entry in records]
                print(f"Native renderer preflight {number}: {hashes[-1]}", flush=True)
                # The short hashes are display labels. Compare complete PNG data URLs.
                converged = previous_png is not None and png == previous_png
                previous_png = png
                if number == 2 and not converged:
                    cold_transition = True
                    print(
                        "::warning::Cold Windows native canvas changed on the second draw; "
                        "baseline PNGs and hashes are retained in renderer preflight artifacts.",
                        flush=True,
                    )
                (output_directory / "summary.json").write_text(
                    json.dumps(
                        {
                            "converged": converged,
                            "hashes": hashes,
                            "coldTransition": cold_transition,
                            "pixelDifferences": [entry["pixelDifference"] for entry in records[1:]],
                            "engineVersion": records[-1]["engineVersion"],
                            "windowsHost": records[-1]["windowsHost"],
                            "maxLaunches": 3,
                            "requiredConsecutiveMatches": 2,
                            "owned_children_remaining": [
                                entry.get("owned_children_remaining") for entry in records
                            ],
                        },
                        indent=2,
                    )
                )
                if converged:
                    return records
    raise RendererNotStable("Native renderer did not stabilize within three launches")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != "win32":
        print("This renderer preflight is only for Windows CI", file=sys.stderr)
        return 2
    try:
        asyncio.run(prepare_renderer(args.output))
    except Exception as exc:
        print(f"::error::Windows renderer preflight failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
