"""Tests for saving profile downloads (no real browser launched).

Without a download handler Playwright keeps every file a profile downloads as a
GUID-named artifact in a temporary folder and deletes it when the browser
closes, so users never got the file.
"""

import asyncio
from pathlib import Path

import pytest

import camoufox_pm.core.browser_downloads as browser_downloads
from camoufox_pm.core.browser_downloads import (
    DownloadSaver,
    default_downloads_dir,
    reserve_download_path,
    safe_download_name,
)


class FakeDownload:
    def __init__(self, name: str, *, fail: Exception | None = None, hold: bool = False):
        self.suggested_filename = name
        self.fail = fail
        self.release = asyncio.Event()
        if not hold:
            self.release.set()
        self.saved_to: Path | None = None

    async def save_as(self, path) -> None:
        await self.release.wait()
        if self.fail is not None:
            raise self.fail
        Path(path).write_bytes(b"payload")
        self.saved_to = Path(path)


class FakePage:
    def __init__(self):
        self.handlers: dict[str, list] = {}

    def on(self, event: str, handler) -> None:
        self.handlers.setdefault(event, []).append(handler)

    def fire(self, event: str, arg) -> None:
        for handler in self.handlers.get(event, []):
            handler(arg)


class FakeContext(FakePage):
    def __init__(self, pages=()):
        super().__init__()
        self.pages = list(pages)


async def drain(saver: DownloadSaver) -> None:
    while saver._tasks:
        await asyncio.gather(*list(saver._tasks), return_exceptions=True)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("report.pdf", "report.pdf"),
        ("../../evil.exe", "evil.exe"),
        ("C:\\Windows\\b.txt", "b.txt"),
        ("CON.txt", "_CON.txt"),
        ("lpt1", "_lpt1"),
        ("LPT².txt", "_LPT².txt"),
        ("con .txt", "_con .txt"),
        ("CONIN$", "_CONIN$"),
        ("re:port?.pdf", "re_port_.pdf"),
        ("tab\there.txt", "tab_here.txt"),
        ("x. ", "x"),
        ("  ", "download"),
        ("..", "download"),
        ("", "download"),
    ],
)
def test_site_names_cannot_escape_or_name_devices(raw, expected):
    assert safe_download_name(raw) == expected


def test_long_names_keep_their_extension():
    name = safe_download_name("a" * 300 + ".zip")
    assert len(name) <= 200
    assert name.endswith(".zip")


def test_existing_files_are_never_overwritten(tmp_path):
    (tmp_path / "report.pdf").write_bytes(b"old")
    first = reserve_download_path(tmp_path, "report.pdf")
    second = reserve_download_path(tmp_path, "report.pdf")
    assert first.name == "report (1).pdf"
    assert second.name == "report (2).pdf"
    assert (tmp_path / "report.pdf").read_bytes() == b"old"


async def test_download_is_saved_into_the_downloads_folder(tmp_path):
    page = FakePage()
    saver = DownloadSaver(tmp_path)
    saver.attach(FakeContext([page]))
    download = FakeDownload("../report.pdf")
    page.fire("download", download)
    await drain(saver)
    assert download.saved_to == tmp_path / "report.pdf"
    assert (tmp_path / "report.pdf").read_bytes() == b"payload"


async def test_pages_opened_later_are_watched(tmp_path):
    context = FakeContext()
    saver = DownloadSaver(tmp_path)
    saver.attach(context)
    page = FakePage()
    context.fire("page", page)
    page.fire("download", FakeDownload("late.txt"))
    await drain(saver)
    assert (tmp_path / "late.txt").exists()


async def test_two_simultaneous_downloads_with_one_name_both_survive(tmp_path):
    page = FakePage()
    saver = DownloadSaver(tmp_path)
    saver.attach(FakeContext([page]))
    page.fire("download", FakeDownload("same.txt"))
    page.fire("download", FakeDownload("same.txt"))
    await drain(saver)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["same (1).txt", "same.txt"]


async def test_failed_save_leaves_no_empty_file(tmp_path):
    page = FakePage()
    saver = DownloadSaver(tmp_path)
    saver.attach(FakeContext([page]))
    page.fire("download", FakeDownload("broken.bin", fail=RuntimeError("canceled")))
    await drain(saver)
    assert list(tmp_path.iterdir()) == []


async def test_closing_discards_unfinished_downloads(tmp_path):
    page = FakePage()
    saver = DownloadSaver(tmp_path)
    saver.attach(FakeContext([page]))
    page.fire("download", FakeDownload("big.iso", hold=True))
    await asyncio.sleep(0)
    await saver.aclose()
    assert saver._tasks == set()
    assert list(tmp_path.iterdir()) == []


async def test_downloads_after_close_are_ignored(tmp_path):
    page = FakePage()
    saver = DownloadSaver(tmp_path)
    saver.attach(FakeContext([page]))
    await saver.aclose()
    page.fire("download", FakeDownload("late.txt"))
    assert saver._tasks == set()


def test_linux_downloads_folder_honours_xdg(monkeypatch, tmp_path):
    monkeypatch.setattr(browser_downloads.sys, "platform", "linux")
    monkeypatch.setenv("XDG_DOWNLOAD_DIR", str(tmp_path))
    assert default_downloads_dir() == tmp_path


@pytest.mark.parametrize(
    ("value", "relative_path"),
    [
        ('"$HOME/Загрузки"', "Загрузки"),
        (r'"$HOME/Local \"downloads\" \$files"', 'Local "downloads" $files'),
        ('"$HOME/"', None),
    ],
)
def test_linux_downloads_folder_reads_user_dirs(monkeypatch, tmp_path, value, relative_path):
    monkeypatch.setattr(browser_downloads.sys, "platform", "linux")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DOWNLOAD_DIR", raising=False)
    config = tmp_path / ".config"
    config.mkdir()
    (config / "user-dirs.dirs").write_text(
        f'# User special directories\nXDG_DESKTOP_DIR="$HOME/Desktop"\nXDG_DOWNLOAD_DIR={value}\n',
        encoding="utf-8",
    )
    expected = None if relative_path is None else tmp_path / relative_path
    assert default_downloads_dir() == expected


def test_linux_downloads_folder_reads_absolute_path_under_xdg_config_home(monkeypatch, tmp_path):
    monkeypatch.setattr(browser_downloads.sys, "platform", "linux")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("XDG_DOWNLOAD_DIR", raising=False)
    config = tmp_path / "settings"
    config.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    directory = tmp_path / "Other downloads"
    (config / "user-dirs.dirs").write_text(
        f'XDG_DOWNLOAD_DIR="{directory.as_posix()}" # selected in desktop settings\n',
        encoding="utf-8",
    )
    assert default_downloads_dir() == directory


def test_downloads_folder_falls_back_to_home(monkeypatch, tmp_path):
    monkeypatch.setattr(browser_downloads.sys, "platform", "linux")
    monkeypatch.delenv("XDG_DOWNLOAD_DIR", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(browser_downloads.Path, "home", lambda: tmp_path)
    assert default_downloads_dir() == tmp_path / "Downloads"
