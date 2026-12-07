# Reviewed scrolling implementation plan

**Goal** — Reproduce wheel and trackpad movement in the exact reviewed follower document on the paired Camoufox build.

**Architecture** — The prepared leader's existing isolated extension observes a bounded change of one scrollable element after trusted wheel input. The private channel carries the original wheel unit and the actual before/after CSS-pixel positions. The manager applies the observed position to the same reviewed region in the follower in a single guarded browser evaluation.

**Spec** — [Interactive synchronizer design](../../interactive-synchronizer-design.md) and [#162](https://github.com/polyackiy/camoufox-profile-manager/issues/162).

- [ ] Validate signed scroll positions, geometry, native units and movement limits. Test invalid or replayed measurements and interleaving with clicks through the existing queue.
- [ ] Bind the measurement to trusted wheel input in the leader and match the follower element during preflight and delivery. A changed document, target, scroll position or geometry rejects the send. Test actual scroll offsets, nested scrolling, sensitive targets and expiry before delivery.
- [ ] Exercise the two native event modes with real Camoufox, including the native host and browser teardown. Retain the restricted loopback scope until the installed-manager and arbitrary-site gates are satisfied.
- [ ] Review the change, run the focused and full checks, and record the evidence on GitHub before moving to the controller in #163.
