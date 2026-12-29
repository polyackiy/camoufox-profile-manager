# Interactive profile action synchronization

## Local administrator preview

The Profiles page connects a local administrator to real managed browser
profiles. Ordinary profile launches do not capture input. Device snapshot sync
and [workflows](automation.md) are separate features.

1. Sign in with an administrator account on the bundled local web interface.
   Anonymous mode, API keys, remote access and split-origin deployments cannot
   operate the panel. Windows requires the desktop build with the console helper.
2. Launch one to three followers. In each, leave exactly one tab on the same
   HTTPS page. Use a DNS hostname on the default port. Local tests can use
   HTTP or HTTPS at `127.0.0.1` or `localhost` on a different port from the manager.
   Use the managed Camoufox build and match window size, zoom and layout.
3. Choose **Synchronize actions**, select a stopped leader and the followers,
   then choose **Prepare**. Open that test page in the leader's existing tab.
   Check the actual pages, profile IDs, origin and viewport sizes before
   confirming. On external sites the manager compares the complete URLs,
   including queries and fragments. The panel displays only the origin.
   Even matching URLs may show different buttons in different accounts.
   Use trusted sites and avoid actions with irreversible consequences.
4. Choose **Start** to mirror supported single clicks and wheel movement.
   Double-clicks are unsupported. Keep the panel open. Avoid forms and sensitive or irreversible actions.
   Playback is synthetic. Text, passwords, paste and keyboard input are excluded.
5. Choose **Stop** or **Pause** to end capture and drain submitted work.
   A prepared group remains open. Close the leader manually before preparing
   another session. Closing the dialog requests Stop. Missing status polls
   for 15 seconds revoke the session, including during preparation. The
   capture channel expires after at most 120 seconds of armed operation.

The manager resolves follower handles from its live sessions. The panel
accepts one tab per follower, so its displayed number is the sole tab's
position. The leader tab number comes from the capture extension. The
server checks the complete group and exact leader binding on Start.
Each command requires the originating login and a same-origin request
from the local interface. The API accepts no event stream or navigation URL.
The [browser tests](action-capture-feasibility.md) cover controlled pages and
optional public documentation checks. Site changes, personalized content and
different scroll dimensions may interrupt playback. Full installed security
acceptance remains open.

## Internal controller status

The originating administrator can inspect one in-memory status per follower.
Each entry records the profile ID, the last acknowledged sequence (zero before
the first acknowledgement), any sequence in flight and whether the outcome is
uncertain. An acknowledgement only confirms the playback adapter returned.
Check the site separately before deciding whether an action took effect.

After drain, different last acknowledgements set `partial`. Equal values can
still accompany an uncertain send. A transport failure stops admission before
another waiting follower can dispatch. Neither condition triggers a retry.
The per-follower snapshot survives teardown without retaining event contents.
The panel reads this status from the local administrator API.

## Product scope

One explicitly chosen local leader and a reviewed list of local followers form a
short-lived session. Profile selection never means all running browsers. The
first supported cohort should be deliberately small (two to four profiles in
all), with a single controller and administrator cookie authority. Existing
operators/grants can be considered separately after the admission model is
validated. API keys, a web page, relay membership and an extension ID alone do not
grant control authority.

The useful commercial ideas are an explicit leader, visible target selection,
stop/pause controls and clear tab/window compatibility. Dolphin documents those
flows and tab/window-size limitations; AdsPower documents target selection and a
separate synchronizer console. Their engine/platform support does not prove
Firefox/Camoufox compatibility. These are workflow references, not a security or
fingerprint guarantee:

- [Dolphin synchronizer](https://docs.dolphin-anty.com/en/working-with-profiles/profile-synchronizer-in-dolphin-anty).
- [AdsPower synchronizer](https://help.adspower.com/docs/synchronizer).

The first feasibility trials use disposable local-only profiles; compatibility
with device-synchronized profiles requires its own closed-profile/export proof.
The initial capture prototype should cover trusted pointer clicks, scrolling
and explicit tab mapping on controlled test pages. Text/IME, passwords, paste,
clipboard, file dialogs, downloads, browser chrome and arbitrary keyboard
shortcuts are outside that initial acceptance scope. Do not describe this limited
prototype as a complete synchronizer. Sensitive form values must never be
captured, forwarded or retained. Followers can already contain authenticated site
sessions: even a click may have lasting effects, and accepted actions cannot be
rolled back as a transaction.

## Maintain upstream browser ownership

Keep using the upstream Camoufox binary and supported add-on/Playwright APIs.
Do not fork Firefox, modify installed browser files or CSS, install a global
keyboard/mouse hook, expose a debug server, or change proxy/fingerprint settings.
Window tiling is a separate optional capability; it must not silently resize a
profile's declared screen or promise native window positioning through viewport
APIs. Unequal viewport geometry blocks coordinate replay until explicitly
resolved; do not silently scale coordinates onto a different layout.

Do not promise attachment to an arbitrary already-running browser. The supported
Camoufox add-on loader operates at launch; until a supported live-attachment path
is proven, joining requires an explicitly prepared launch and review of any
needed restart. Never close a working browser implicitly.

A privileged, bundled Firefox WebExtension is the preferred capture candidate,
subject to the feasibility gates below. Firefox content scripts have a separate
extension execution environment, and Native Messaging supports a restricted
extension-to-host channel. Neither mechanism is sufficient authentication by
itself. The prototype must establish the complete process/profile/session binding
and prevent ordinary web content from injecting capture messages.

[Playwright expose_binding](https://playwright.dev/python/docs/api/class-page#page-expose-binding)
makes a callable available to page JavaScript. A secret URL, randomized binding
name or a claimed `isTrusted` boolean in its payload cannot turn such a page-callable
bridge into trusted operator input. Do not use that bridge as control authority.
Likewise, [isTrusted](https://developer.mozilla.org/en-US/docs/Web/API/Event/isTrusted)
distinguishes some synthetic events but is not proof of a physical human action:
user-agent operations can generate trusted events. Test automation feedback and
script-induced navigation explicitly.

Primary integration references:
[Firefox content scripts](https://developer.mozilla.org/en-US/docs/Mozilla/Add-ons/WebExtensions/Content_scripts),
[Native Messaging](https://developer.mozilla.org/en-US/docs/Mozilla/Add-ons/WebExtensions/Native_messaging),
[existing managed extensions](extensions.md), and
[upstream browser interface policy](browser-interface.md).

## Boundaries and lifetime

The manager owns admission, authority, target identity and playback. A capture
adapter may only report a bounded event for the already accepted leader/tab;
it cannot choose a follower, provide JavaScript/selectors to evaluate, launch a
browser, enroll synchronization, read files or change configuration.

A run-scoped capability must be bound to the exact accepted browser session,
profile, extension channel and generation. Keep it out of page-accessible globals,
URLs, logs, API responses, browser storage and synchronized profile metadata.
A native-host allowlist/extension ID alone does not prove which profile is sending.
The spike must demonstrate a practical credential bootstrap and stale-session
rejection on all four desktop targets; this is an unresolved implementation gate,
not a guarantee already supplied by the platform. Treat the local OS account and
explicitly installed third-party extensions as existing trust boundaries.

Use bounded private IPC, no public listener or web-callable action receiver. Any
required per-user native-host registration must be explicit, versioned and removed
without touching another installation's manifest. Source and installed modes
need distinct executable discovery; HTTP input cannot supply executable paths.
Do not silently add broad permissions to every profile. Loading the adapter must
be explicit, separate from user-assigned library extensions, and its capture capability invalidated on
Stop, process exit or restart. Detach capture listeners on Stop; do not promise
that Firefox unloads the add-on without closing the browser. Prepared launches
never imply automatic session start. A closed-profile backup/snapshot must contain no
usable active capability, run journal or captured event. Prove this in tests;
do not assume that a temporary source add-on leaves no Firefox cache behind.

## State, ordering and failure

Use `idle → preparing → paused → running → draining → stopped`. Preparation checks
live administrator authority, exact browser/profile identities, existing leases,
maintenance and workflow admission, target tabs, allowed origins and viewport
compatibility. No actions run before an explicit start. Membership/leader changes
require draining and a new reviewed generation. Only one cohort may control a
profile; normal Close and authority revocation remain available.

Each event has a generation, monotonically increasing sequence, mapped tab and
bounded payload. Reject extras, stale generations, unrecognized tabs/origins and
out-of-range coordinates. Verify authority and session/admission immediately before
playback, not only when the controller opens. Keep one bounded ordered queue per
follower with acknowledgement and a short deadline. A queue overflow or unknown
result pauses the cohort and discards undispatched events; never replay a click
automatically after disconnect, timeout, restart or reauthorization. Acknowledged
input dispatch is not proof that the website completed the intended business action.

Only the leader produces events. Follower playback cannot become a new source.
Tab mapping uses explicit handles within the accepted session, not matching tab
indices or page titles. A popup, unmapped/new tab, closed tab, navigation outside
the selected origins, geometry change, modal dialog, target loss, authority change
or update maintenance pauses/stops the cohort after draining already accepted
playback. Revocation/controller loss stops it instead of leaving a resumable
authorized session. Cross-origin frames and privileged
browser pages are unsupported initially. Do not equate a navigation event with
user intent or blindly broadcast redirect/query-bearing URLs to other accounts.

Stop rejects new events immediately, cancels waiting events and drains accepted
playback before releasing control admission. Repeated cancellation cannot release
admission while a worker still dispatches. Disconnect/logout/process restart never
resumes a cohort. Update/checkpoint and shutdown use the same stop/drain path.
An unresponsive browser must fail closed, with a bounded recovery path that does
not falsely mark an unconfirmed input as cancelled.

## Records and acceptance

Store only allowlisted lifecycle/activity metadata: actor, reviewed profile IDs,
start/pause/stop and fixed outcome categories under the existing activity policy.
Do not persist capture payloads, text, coordinates, page URLs/titles, selectors,
clipboard data, site cookies, IPC capabilities, screenshots or DOM snapshots.
No cloud relay is involved. Support reports follow the
[closed diagnostic contract](operation-diagnostics.md).

Before enabling even an experimental preview:

1. Prove trusted-channel/profile binding and capability bootstrap on Windows,
   Linux and macOS ARM/Intel with installed packages and source-mode controls.
2. Demonstrate that a hostile page/frame, forged event, stale/replayed message,
   copied extension ID and reconnect cannot dispatch follower actions. Cover
   follower feedback, unsupported/sensitive input and authority revocation.
3. Exercise ordering, overflow, slow/hung follower, partial completion, tab/origin
   changes, controller loss, repeated cancellation and concurrent workflow/update
   admission. Stop must drain without an automatic replay.
4. Verify unchanged proxy routing, pinned fingerprint and normal tabs; record
   page-observable adapter effects without claiming undetectability. Preserve
   cookies/data through restart. Show that closed-profile backups/exports/device
   snapshots contain no active control capability or captured event data.
5. Record native package identities, compatibility limits and reproducible tests.
   Verify English/Russian/Simplified Chinese controls and accessibility before a
   user-facing implementation ships. Do not infer physical/enterprise coverage
   from same-runner tests or conflate this feature with device-sync production sign-off.

Implement in separately reviewable blocks: capture/channel feasibility; broker and
admission; explicit controller and tab mapping; native/security acceptance. If the
privileged channel cannot satisfy the first two gates without a browser fork,
keep capture disabled and revise this design rather than substituting an
untrusted page bridge.

### Manager lifecycle implementation

The first #162 block reserves one cohort per manager and keeps an ordered queue
for each reviewed follower. Stop revokes the capture gate and discards waiting
clicks immediately. The reservation remains held until startup authorization,
preflight and already submitted commands return. An expired wait reports that the
cohort is still draining. Browser close keeps the tracked session and lease until
the drain is confirmed. Group close starts the cohort's transports closing
together, and deferred exit callbacks are bound to the exact browser instance.

An internal adapter separates read-only asynchronous preflight from submission.
The manager rechecks authority, exact session identity and the action deadline
after preflight, before invoking the reviewed send callable. That callable must
begin submission on invocation and settle only when it can send no further input.
Production native transport and this settlement contract, current administrator
cookie and lease checks, scoped close-all and maintenance coordination, reviewed
tab geometry and unit-aware wheel playback are covered by the installed checks required in #163.

The internal manager path now takes an authenticated cookie session and pins the
immutable user ID. It checks current administrator authority and every live
profile lease from one database snapshot. The prepared leader has one owner-only
socket or named pipe. The host proves its PID and ancestry against the actual
manager-owned browser process and profile, and the extension binds arm to the
foreground document's private nonce. Start waits for the signed acknowledgement
that the selected tab installed its input listeners. A channel close revokes
the run immediately. An idle native host also notices closure and disconnects
its extension port.

External HTTPS playback requires a managed browser with isolated evaluation.
The manager checks the owned launcher, executable and persistent profile,
then retains the browser process identity. It rechecks the exact open documents
and addresses before dispatch. Camoufox Xray wrappers keep page-defined DOM
methods out of the hit checks. A synthetic click requires the same element,
rectangle, link and destination at preflight and delivery. A page may still
change the meaning of its controls or react to a click. A document change
ends the session. A pending command must settle before admission is released.

The leader launch disables Firefox's mouse-wheel animation for this browser
session. This prevents a late animation frame from crossing into the next
gesture. Regular launches and followers keep their usual settings. The wheel
adapter observes actual movement after trusted input in the leader. It preserves the native unit and forwards bounded changes in one
scroll region's actual position. The follower checks the region's bounds,
starting position, document and hit again during the final evaluation. It
applies a single instant scroll with no native wheel or delayed follow-up.
A canceled wheel, different region, expired action or changed document rejects
the action. Page scripts can also change the scroll offset during real input.
Only use pages whose layout and behavior you trust. The preview supports
ordinary top-level and nested scrolling regions with matching geometry.
Regions inside frames or shadow trees, right-to-left scrolling, snap points,
and clicks on potential closed shadow hosts fall outside this scope.
Over ordinary text on HTTPS, the leader checks for closed roots and the
follower can scroll the top-level document directly without sending input to
the element under the pointer. A delayed end from an earlier wheel event and
duplicate notifications cannot consume the next pending gesture.
If an inner region reaches its limit and the browser starts scrolling an
outer region, that chained movement stays local to the leader.

During rapid scrolling each follower can combine consecutive packets at the
tail of its waiting queue. The point, unit, region geometry and active axes
must match. The next movement must start exactly at the previous endpoint
and continue in the same direction. Combined movement stays within the
2,000-pixel limit per axis. The first starting position and deadlines stay in
force. The last sequence is acknowledged only after the combined send returns.
Clicks, reversals and work already taken for preflight stay separate. If any
follower cannot accept a packet, the whole group stops before enqueueing it.

The prepared session has an explicit, internal recovery command. It rechecks
the originating administrator cookie and the reviewed cohort's leases, revokes
input, and starts closing only those exact browser instances. The existing
owned close tasks keep running if a caller times out or cancels. A subsequent
request with a current cookie reports the same closure attempt as pending,
closed or unconfirmed. An interrupted send is recorded as uncertain. Admission
remains held through playback drain and scoped teardown. If exit remains
unconfirmed, the browser stays tracked with its lease for ordinary Close
recovery. An SDK that never returns leaves that browser pending. Regular Stop
still drains the run and leaves the browsers open.

The internal controller owns the prepared cohort from review through teardown.
It prepares with capture paused. Only the originating administrator login can
start it, and Start names the exact reviewed leader tab, origin, and viewport.
Pause and Stop revoke admission while preserving the browser group. A new Start
requires preparing and confirming a fresh cohort. Status reports active drain
and uncertain input outcomes. Application shutdown revokes the controller before
closing browsers and waits for its task before releasing profile leases and
closing the database.
