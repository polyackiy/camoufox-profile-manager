# Action synchronization recovery

## Contract

Add an internal recovery command to the prepared #162 session. An explicit
request with a current administrator cookie and the reviewed cohort's leases
stops capture and starts closing only those exact browser instances. Start all
of their normal, owned browser teardowns before waiting for playback to drain.
Regular Stop still drains and keeps the browsers available.

Return a bounded pending status if teardown takes longer than the wait. Keep
the underlying close tasks, admission and leases until their existing fences
allow release. A second request with a current cookie observes the same tasks.
When teardown cannot confirm exit, report that outcome and preserve the tracked
session for ordinary close recovery. Report uncertain dispatched actions and
never replay them. No HTTP entry point or public-site playback is included.

## Steps

1. Reproduce the missing recovery path with a pending follower send and an
   unrelated browser. Cover a hung SDK teardown and a replaced browser instance.
2. Refactor the browser close entry point to reuse its owned close tasks for the
   exact cohort. Add the prepared session's authority check and bounded wait.
3. Verify concurrent callers, waiter cancellation, lease retention, normal Stop,
   and rejection after authority revocation. Run the native capture suite.
