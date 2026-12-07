# Reviewed action controller implementation plan

**Goal** — Own preparation, confirmation, and shutdown from one manager task so a controller can present a safe, explicit session lifecycle.

**Architecture** — The existing prepared leader stays private to an owned worker. A controller request presents the original administrator login and names an exact session. Starting is explicit. Pause drains the generation and requires a fresh review for a later start.

**Spec** — [Interactive synchronizer design](../../interactive-synchronizer-design.md) and [#163](https://github.com/polyackiy/camoufox-profile-manager/issues/163).

- [x] Use the real session store in lifecycle tests. Reject ordinary launches, API keys, a second login and late Start after Stop or logout.
- [x] Keep preparation, pinned followers, Start, drain and teardown in one strongly owned task. Expose lifecycle and uncertain outcomes without native channel details.
- [x] Exercise the internal manager entry point and shutdown ownership. Keep the controller private until the installed-manager boundary and user interface are verified.
