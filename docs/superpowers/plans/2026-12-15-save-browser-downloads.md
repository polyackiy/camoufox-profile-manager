# Save profile downloads Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Files downloaded inside a launched profile are saved to the OS Downloads folder instead of being lost in Playwright's temp artifacts.

**Architecture:** A small `DownloadSaver` listens for `download` on every page of the persistent context and calls `download.save_as()` into a reserved, sanitized path. The session owns it and drains it on teardown.

**Tech Stack:** Python 3.11+, Playwright async API (via Camoufox), pytest + pytest-asyncio, loguru.

**Spec:** docs/superpowers/specs/2026-12-15-save-browser-downloads-design.md

## Global Constraints
- Python >= 3.11; no new dependencies.
- Code, comments, docstrings in English; Conventional Commits.
- Checks: `uv run ruff check src tests`, `uv run ruff format --check src tests`, `uv run mypy src/camoufox_pm`, `uv run pytest -m "not browser" -W error::ResourceWarning -W error::pytest.PytestUnraisableExceptionWarning`.
- Never log full URLs or paths beyond the saved file name.

## Review Focus
- Site-supplied name with `..\\` or an absolute path must stay inside the Downloads folder.
- Two downloads with the same name at once must produce two files.
- Browser closed mid-download: no pending-task warning, no empty file left behind.
- Windows reserved names (`CON.txt`) must not be written as device names.
- Fake contexts without `pages` (existing tests) must still launch.

---

### Task 1: browser_downloads module

**Files:**
- Create: `src/camoufox_pm/core/browser_downloads.py`
- Test: `tests/unit/test_browser_downloads.py`

**Interfaces:**
- Produces: `default_downloads_dir() -> Path`; `safe_download_name(name: str) -> str`; `reserve_download_path(directory: Path, name: str) -> Path`; `class DownloadSaver(directory_factory: Callable[[], Path] = default_downloads_dir)` with `attach(context: Any) -> None` and `async aclose() -> None`.

- [ ] Step 1: Write failing tests: sanitizing (`"../../evil.exe"` -> `"evil.exe"`, `"a\\b.txt"` -> `"b.txt"`, `"CON.txt"` -> `"_CON.txt"`, `'re:port?.pdf'` -> `"re_port_.pdf"`, `"  "` -> `"download"`, `"x. "` -> `"x"`); reserve numbering (`report.pdf`, `report (1).pdf`); saver saves to reserved path; failure removes reserved file; pages opened after attach are watched; aclose cancels a pending save and removes its file.
- [ ] Step 2: Run `uv run pytest tests/unit/test_browser_downloads.py -q` -> FAIL (module missing).
- [ ] Step 3: Implement the module.
- [ ] Step 4: Run tests -> PASS.
- [ ] Step 5: Commit `fix: save profile downloads to the Downloads folder` (with Task 2 if done together).

### Task 2: wire into BrowserSession + changelog

**Files:**
- Modify: `src/camoufox_pm/core/browser_session.py`
- Modify: `CHANGELOG.md` (Unreleased -> Fixed)
- Test: `tests/unit/test_browser_session.py`

- [ ] Step 1: Failing test: a launch attaches a `DownloadSaver` (session.downloads not None, FakeBrowser has a `page` handler); terminate awaits `aclose()`.
- [ ] Step 2: Run -> FAIL.
- [ ] Step 3: In `launch()` after `session.context = browser`: create saver, `attach(browser)`, store on session. In `_terminate()` after the context `__aexit__`: `await self.downloads.aclose()` (log, never raise).
- [ ] Step 4: Full checks from Global Constraints -> all pass.
- [ ] Step 5: Commit.
