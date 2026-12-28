# Native canvas on a fresh Windows host

Tracked in [#73](https://github.com/polyackiy/camoufox-profile-manager/issues/73).
The per-profile `stable_canvas` option disables Firefox's baseline canvas
randomization. Pinned fonts help retain identity, but native text pixels also
depend on the browser and host renderer. The option does not guarantee identical
pixels after browser, font, driver or operating-system changes.

## Observed limit

On a fresh GitHub Windows runner, the first and second launches produced a
one-pixel difference in the same synthetic `16px Arial` drawing. The exact PNG
hash transition also occurred in **unmodified Playwright Firefox 153**, before
Camoufox or the manager used the renderer. A subsequent manager test passed with
a fresh profile. Another Python process and fresh profile directories retained
the later result; removing synthetic profile startup caches did not restore the
first result.

Evidence and downloadable synthetic artifacts:

- [Native Firefox control, followed by the unchanged manager test](https://github.com/polyackiy/camoufox-profile-manager/actions/runs/38319076724).
- [Independent Python processes on one Windows host](https://github.com/polyackiy/camoufox-profile-manager/actions/runs/38318561128).
- [Fresh profiles and profile-cache lifecycle](https://github.com/polyackiy/camoufox-profile-manager/actions/runs/38318099943).

This demonstrates a host-level first-use effect shared with native Firefox. It
does not establish which Windows cache or renderer operation causes it.
DirectWrite supports [shared caches](https://github.com/microsoft/WindowsAppSDK/blob/main/specs/dwritecore/DWriteCore.md),
but treating the FontCache service as a pixel-stability readiness signal would
require additional evidence. No manager warm-up launch, engine fork or speculative
rendering preference is used as a product workaround.

## Test boundary

Windows acceptance initializes the test host's renderer using at most three
independent native Firefox profiles. It saves every synthetic image and hash,
warns if the first result changes, and requires two consecutive equal results.
Nonconvergence fails setup. The manager suite then retains its exact canvas
restart assertion and three additional independent restart checks.

These are **renderer-initialized** acceptance checks. They do not cover an exact
cold-first-use pixel guarantee on a fresh Windows machine. The manual
`native-firefox` diagnostic bypasses preparation and preserves the strict native
comparison so maintainers can retest the known limitation. See the workflow's
manual inputs and [stage-two acceptance record](stage-two.md).

The profile option still changes a privacy tradeoff: disabling site/session noise
makes canvas output easier to correlate across sites. Native rendering changes
are a separate limitation, not a reason to silently regenerate the profile's
stored screen, GPU, CPU or font identity.

## Reading the native pixel comparison

Compare `engineVersion` and `windowsHost` before grouping runs. Native launch
records and the preflight summary include the Windows build number, plus
`imageOS` and `imageVersion` when the runner provides recognized image labels.
Missing or nonstandard labels are null. A matching image alone does not
establish a shared renderer cache state.

Each native `launch-N.json` after the first compares the fixed 240 × 60 drawing
with the preceding launch in `pixelDifference`. Preflight also lists these
comparisons in order in `summary.json` under `pixelDifferences`. The first
entry compares launches 1 and 2, even if launches 2 and 3 later converge.

- `changedPixels` counts each changed pixel once across all RGBA channels.
- `boundingBox` gives inclusive left, top, right and bottom coordinates from
  the upper-left origin (0, 0). It is null for identical pixels.
- `maxChannelDelta` gives the largest absolute difference for each of
  `r`, `g`, `b` and `a`, from 0 to 255.

These statistics use the same in-memory pixel read as the native pixel hash.
Only aggregates enter the JSON. A zero count can accompany different PNG
encodings. Complete PNG equality remains the acceptance criterion.

## Repeat the cold control on physical Windows

The [0.7.3 preparation job](https://github.com/polyackiy/camoufox-profile-manager/actions/runs/51777291084/job/160068280508)
on Windows Server 2025 (image `windows-2025-vs2026`, version `20261213.340.1`)
still observed the transition in Playwright Firefox 153.0. The three data URL
hash prefixes were `3c8c739b65a94186`, `66169d833c4b14a8`, `66169d833c4b14a8`.
The last two launches converged and the manager checks passed. The preflight
and strict control now compare the complete PNG data URLs. The short hashes
identify drawings in logs.

On a clean physical Windows installation, run the following in PowerShell from
the repository root before opening Firefox, Camoufox or the manager. Skip the
CI preflight because it would consume the first launch.

```powershell
uv sync --locked --extra dev --extra sync --python 3.12
uv run --no-sync playwright install firefox
$env:CPM_NATIVE_CANVAS_CONTROL = "1"
$env:CPM_CANVAS_DIAGNOSTIC_DIR = Join-Path $env:TEMP ("cpm-canvas-" + [guid]::NewGuid())
$env:CPM_CANVAS_DIAGNOSTIC_DIR
uv run --no-sync pytest tests/browser/test_native_canvas_control.py -m browser --no-network
```

A drift failure after both captures is evidence. Preserve both `launch-*.png`
and `launch-*.json` pairs from the printed directory. Record the Git revision,
Windows build, GPU driver version and display scaling alongside the result.
Check for personal details before sharing. A second run on this host measures
a previously used renderer, even with a fresh Firefox profile.
