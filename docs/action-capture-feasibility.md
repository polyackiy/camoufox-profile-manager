# Interactive capture feasibility

See the [local preview](interactive-synchronizer-design.md) for the administrator
panel and scope. The native tests and the application use the same controller.
The tests create disposable profiles and never attach to personal sessions.

## Exercise the live panel

After the locked setup below, build the static UI and install Playwright Chromium.
Set `CPM_CAPTURE_FROZEN_HOST` to the built helper for the packaged-host check.
Source runs on macOS and Linux can omit it. On Linux use an X server or Xvfb.

```sh
(cd web && npm ci && NEXT_EXPORT=1 npm run build:static)
uv run --no-sync playwright install chromium
CPM_LIVE_PANEL_TEST=1 uv run --no-sync pytest tests/browser/test_live_action_panel.py -q -m browser --no-network
```

The test signs a temporary administrator into Chromium and uses the panel
to control two headed Camoufox profiles. It verifies paused input, Start,
click delivery, rapid scrolling, matching final positions and isolation after Stop.
The administrator interface and API run from source. An installed desktop
manager and physical mouse or trackpad require separate acceptance.

## Optional public document check

Use a machine with internet access and the same temporary profile setup.
This test contacts Python documentation and RFC Editor over HTTPS. It sends
three rapid wheel bursts with a direction reversal, checks the final positions
after each burst and confirms that Stop leaves the follower stationary. It
does not click, submit forms or enter text on the sites. It is excluded from
offline CI. Both disposable profiles use the same device preset and viewport.
Check page zoom, fonts and responsive layout when using existing profiles.
Different line wrapping can change the total document height even when the
windows match. A size mismatch stops playback before scrolling that region.
Public layout or availability changes can affect this check.

```sh
CPM_PUBLIC_ACTION_CHECK=1 uv run --no-sync pytest -m browser -q tests/browser/test_live_action_panel.py -k public_document
```

Offline acceptance also checks an isolated HTTPS document with substituted
page-world DOM methods, replacement targets and a nested region. The browser
routes that test document locally. It does not depend on third-party websites.

## What the gate checks

Two disposable local browser profiles open a controlled local page. An
origin-limited Firefox WebExtension in the leader captures trusted top-frame
single clicks and bounded wheel input. A single extension port carries the
document handshake and ordered input. Disconnecting or replacing the port
ends capture without reconnecting or retrying input. The background sends messages through
Firefox Native Messaging to a separate console host. The probe authenticates a
launch-scoped key and challenge, then checks the actual native-host ancestry,
browser executable, profile path and browser process birth time. An extension ID
or copied key alone cannot enroll another profile.

The protocol binds one generation, tab, exact origin and 900 × 700 viewport. It
rejects ambiguous JSON, unknown fields, oversized/truncated frames, invalid
geometry, wrong proofs, expired generations and out-of-order messages. Input
stays in a bounded memory queue. The manager owns the session deadline, and the
host relays one bounded message and acknowledgement at a time until the channel
closes. Disconnect ends the generation without retry or reconnection. The test maps its known follower explicitly, checks click delivery
and native wheel capture, and invalidates the channel on navigation.

No text, keys, paste, clipboard, selectors, DOM snapshots, frames or form values
are transmitted. Synthetic page events and editable controls, labels for controls
and shadow hosts (including closed roots on ordinary elements) are excluded.
`isTrusted` does not prove physical human input: these tests also use upstream
browser automation, which can create trusted events.

The per-launch key is passed in the process environment, outside add-on files and
browser profile storage. Closed disposable profiles are checked for the original
credential. This trusts the local OS account and installed extensions; it does
not promise protection from another process with that account's privileges.

## Run locally

Use the repository's locked Python environment and installed paired browser;
the probe never downloads or selects another browser. Install the ordinary
development/build dependencies and prepare the paired browser using the same
documented development prerequisites as the browser compatibility suite.

```sh
uv sync --locked --extra dev --extra build --extra sync
uv run --no-sync pytest tests/unit/test_action_capture.py tests/unit/test_action_capture_host.py tests/unit/test_action_capture_extension.py -q
CPM_ACTION_CAPTURE_ACCEPTANCE=1 uv run --no-sync pytest tests/browser/test_action_capture.py -q -m browser --no-network
```

Node is needed for the extension contract test. On Linux, run browser tests under
`xvfb-run -a`. The source console host is supported on macOS/Linux; Windows uses
the frozen console executable:

```sh
uv run --no-sync pyinstaller --noconfirm --clean --onedir --console --paths src --name cpm-capture-host scripts/action_capture_probe_entry.py
```

Set `CPM_CAPTURE_FROZEN_HOST` to the absolute generated executable path (with
`.exe` on Windows) and run the same explicitly enabled browser tests. In
PowerShell, set environment variables with `$env:NAME = 'value'` before running
the commands. Ordinary test runs skip these two native tests.

During each test, one random native-host name is registered in Firefox's real
per-user manifest directory on macOS/Linux, or a new HKCU native-host key on
Windows. An existing manifest/key is never replaced. Cleanup removes only the
unchanged registration owned by that test and its disposable files. Firefox on
macOS does not reliably redirect native-host discovery with a temporary `HOME`;
using only a pretend browser home is insufficient. Do not run the gate against
personal browser profiles or interrupt it without allowing teardown.

The dedicated **Interactive capture feasibility** workflow runs the locked
browser on Linux, Windows, macOS ARM and macOS Intel, with a frozen helper on all
four and source controls on POSIX. General CI does not enable capture. A helper
executable is not the installed manager; these results cannot establish installer
registration, lifecycle or updater acceptance.

The Intel runner has a five-minute per-test outer deadline: a measured successful
two-browser setup spent 126 seconds launching and 33 seconds opening tabs, before
the native channel could connect. Other runners use three minutes. A two-minute
watchdog reports only coroutine locations. These outer test budgets include cold
SDK startup; host authentication/arming deadlines and the 120-second capture
lifetime are separate. This is not a claim that underlying SDK/OS launch stalls
have been repaired.

## Long sessions and rapid input

The frozen-host controller case sends a click and more than 64 accepted
scroll packets. It waits for the leader's native scroll end and checks the
follower position after each gesture. The test list has enough space for
line-based wheel input on Camoufox 159.

The separate `controller-fast` case sends wheel input at 60 ms intervals
without waiting for playback. It requires more than 64 accepted packets,
matching final positions and a clean stop. Both cases run in the frozen-host
matrix. With the same host and acceptance environment, select only the rapid
case with `-k controller-fast`. Neither case simulates a physical trackpad.

## Physical wheel and trackpad

Run this from a desktop session with the same paired browser and the frozen
console helper prepared above. Use one device per run. Set
`CPM_ACTION_PHYSICAL_DEVICE` to `mouse` for a physical mouse wheel or `trackpad`
for the touchpad. Ordinary CI skips this operator-run case.

```sh
CPM_ACTION_CAPTURE_ACCEPTANCE=1 CPM_ACTION_PHYSICAL_DEVICE=trackpad \
CPM_CAPTURE_FROZEN_HOST="$PWD/dist/cpm-capture-host/cpm-capture-host" \
uv run --no-sync pytest -q -s --no-network -m browser \
  tests/browser/test_action_capture.py -k physical
```

On Windows, set the three environment variables in PowerShell first and use
`cpm-capture-host.exe` as the executable. Run in the real desktop session on
Linux so input arrives from the physical device.

1. Wait for the two disposable windows titled **LEADER** and **FOLLOWER**. Click
   **Start test** in **LEADER** and keep the pointer over its blue scroll region.
2. Follow the prompts on that page. Start with one or two mouse wheel notches
   or a short, slow trackpad gesture. Try ratcheted and free-spinning wheels in separate runs. For a trackpad, make
   one quick downward gesture and let the momentum finish. Then scroll up.
   After each prompt, let the movement settle and wait for the next one.
3. When **Stopped** appears, scroll down once more. The leader should move and
   the follower should stay still. The test closes both windows when it ends.

Each step allows 25 seconds for input. A successful run matches the nested
region in both windows, keeps the follower's outer page stationary, and confirms
that the follower stays still after Stop. Report the OS, Camoufox build, device,
and pass or the first prompt that failed. On a timeout, include the one line
starting with `Scroll diagnostic`. The scenario uses disposable local test
profiles and the source manager with its frozen native helper.

## Remaining installed acceptance

Use [#163](https://github.com/polyackiy/camoufox-profile-manager/issues/163) for
both the broker and controller. On each installed build verify administrator
cookie authority, live session and tab identity, private IPC, helper discovery,
ordered playback and bounded I/O. Confirm that Stop drains work before shutdown,
maintenance or release of profile leases. Check closed-profile exports, backups
and device snapshots for capture data.

- The wheel adapter uses trusted wheel events and reads the source region's
  actual scroll offsets. The event path and the live hit must resolve to the
  same scroll region. A direction change starts from a fresh measurement.
  The follower applies measured offsets after checking its own starting
  position and geometry. Line and pixel events keep
  their browser-reported units. Variations in direction on an unavailable axis
  can accompany real movement on the available axis. Every axis that actually
  moves must resolve to the same reviewed region. Physical-device and
  broader site acceptance remain open. See [MDN's unit contract](https://developer.mozilla.org/en-US/docs/Web/API/WheelEvent/deltaMode)
  and the [upstream input implementation](https://github.com/daijro/camoufox/blob/main/browser/additions/juggler/protocol/PageHandler.js).
- Verify the paused start, reviewed origins, matching viewports, visible targets,
  tab mapping and keyboard controls in English, Russian and Simplified Chinese.
- No arbitrary attachment to running profiles, physical-device parity, browser
  chrome, text/IME, keyboard or cloud relay is covered. Browser binaries,
  fingerprints and proxy settings remain owned by upstream/current manager
  behavior. No undetectability claim is made.

Keep these restrictions explicit in issue and release descriptions. Passing the
capture gate does not close #117 or constitute a security audit of a complete
synchronizer.
