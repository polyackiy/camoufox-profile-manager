# Save profile downloads to the Downloads folder — design

Date: 2026-12-15. Status: approved by the user in chat ("可以").

## Problem
`BrowserSessionManager.launch()` (src/camoufox_pm/core/browser_session.py) starts every profile
with `AsyncCamoufox(persistent_context=True)` and registers no download handling. Playwright
accepts downloads by default and keeps them as GUID-named artifacts under
`%TEMP%\playwright-artifacts-*`, deleting them when the context closes. A user who clicks a
download link in a launched profile never gets the file.

## Behaviour
- Every download started in any page of a launched profile is saved to the operating system's
  Downloads folder when it completes.
- File name = the site's suggested file name, sanitized.
- Sanitizing: keep only the final path component (both `/` and `\`), replace control characters
  and `<>:"/\|?*` with `_`, strip trailing dots and spaces, prefix Windows reserved device names
  (CON, PRN, AUX, NUL, COM1-9, LPT1-9, with or without extension) with `_`, limit to 200
  characters keeping the extension, and use `download` when nothing is left.
- No overwrite: an existing `name.ext` becomes `name (1).ext`, `name (2).ext`, ... The target is
  reserved by creating it exclusively, so two simultaneous downloads with one name cannot collide.
- A failed or cancelled save is logged (no URL or path content beyond the file name) and the
  reserved empty file is removed; the browser session is unaffected.
- Closing the browser while a download is still running discards that download (pending save
  tasks are cancelled and awaited during session teardown, so no task or resource leaks).

## Downloads folder
- Windows: `SHGetKnownFolderPath(FOLDERID_Downloads)` through ctypes (honours a relocated folder),
  falling back to `~/Downloads`.
- Other platforms: `XDG_DOWNLOAD_DIR` from the environment when set, else `~/Downloads`.
- The folder is created if missing.

## Out of scope
- No UI or per-profile setting for the folder in this change.
- Cookie-transfer launches (cookie_transfer.py) are not user browsing and are left alone.

## Components
- New module `src/camoufox_pm/core/browser_downloads.py`: `default_downloads_dir()`,
  `safe_download_name()`, `reserve_download_path()`, class `DownloadSaver` (`attach(context)`,
  `aclose()`).
- `BrowserSession` gains `downloads: DownloadSaver | None`; `launch()` attaches one to the
  context; `_terminate()` awaits `downloads.aclose()` after the context closes.

## Tests
Unit tests with fake page/download objects (no browser): naming, sanitizing, collision
numbering, save success, save failure cleanup, pages opened later are watched, teardown cancels
pending saves, launch wires a saver.
