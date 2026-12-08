# Profile browser options implementation plan

**Goal** — Implement issues #170 and #171 with Python 3.11+, SDK 0.5.10b3 and its paired browser.

**Design** — See [profile browser options](../specs/2026-12-07-profile-browser-options-design.md). The profile model owns the choices, the normal session launcher applies them, and archive and sync serializers own portability.

- [x] Upgrade pyproject.toml and uv.lock, CI and packaged browser resource discovery. Check the actual SDK imports and its reported browser pin from an isolated install.
- [x] Cover custom build validation, version display, launch readiness, admin access and archive opt-in with backend tests. Implement in the profile model, manager, API and portable serializers. Cover missing binaries after save and portable restore.
- [x] Cover native SOCKS5 selection, relay fallback and auth confidentiality. Implement in the browser session with the SDK credential helper, keeping cleanup under the existing session lifecycle. Verify a real persistent browser and a loopback authenticated SOCKS5 server.
- [x] Add profile form fields and localized labels for both settings. Preserve omitted fields and unrelated edits, and expose archive opt-in to administrators.
- [x] Run backend, frontend and fresh-install checks. Inspect the aggregate diff for auth, persistence, packaging and cleanup regressions.
