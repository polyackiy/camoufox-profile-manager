# Per-profile Camoufox builds and authenticated SOCKS5

## Custom builds (#171)

Let an administrator set or clear an absolute executable_path per profile. Validate an executable regular file and read its version from application.ini at save and launch, including macOS bundle layout. Show the version in the profile. A missing build must allow editing the profile to repair the path. Use the selected build for readiness and launch while preserving profile pins, leases and scheduling. Action Sync capture uses a separate trusted executable and should report incompatible selection before starting capture.

Exclude the path from portable exports and synchronization by default. Allow an administrator to include it explicitly in a profile archive. Only restore an imported path with explicit opt-in and local validation. Device synchronization uses the managed browser on both devices. A profile with a host-local selection can move via a portable archive after explicit local selection on the receiving device. Preserve Firefox downgrade metadata while removing installation directories from portable transfers. Preserve unrelated edits by restricted accounts.

## Native SOCKS5 (#170)

Upgrade the standard SDK to 0.5.10b3 and its paired browser. The user chose a standard upgrade over leaving 0.5.9 as the default. The new SDK requires Python 3.11+. The selected minimum is Python 3.11 for every installation. The wheel pins browser 159.0-beta.44.

A per-profile proxy_auth setting defaults to relay. For native authenticated SOCKS5, pass the server to the persistent launcher and register the SDK's Juggler credential script before releasing the context. Choose relay before launch for builds lacking confirmed native support. Preserve SOCKS4, HTTP, remote DNS and error cleanup. Keep credentials out of page code, logs and diagnostics.

## Acceptance

Cover normal profile create, edit, launch, archive and restore, invalid and missing builds, restricted users, legacy profiles, and incompatible proxy builds. Verify authenticated traffic with a real persistent browser, a local SOCKS5 server and a local HTTP origin. Confirm that native mode opens no relay and fallback requires authentication. Constrain transport claims to verified behavior. Check package resources, dependency lock, backend tests and frontend build.
