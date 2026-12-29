"""Inspect a stopped disposable leader without opening the installed manager's DB."""

import json
import re
import tempfile
import zipfile
from pathlib import Path

from camoufox_pm.core.models import Profile
from camoufox_pm.core.profile_archive import extract_data, read_archive
from camoufox_pm.core.update_permissions import create_private_directory
from camoufox_pm.sync.runtime import installed_compatibility
from camoufox_pm.sync.snapshots import build_snapshot

_CAPTURE = (
    b"CPM_CAPTURE_CONFIG",
    b"CPM_ACTION_CAPTURE_PROBE",
    b"Camoufox Profile Manager action capture",
    b"cpm.capture.",
)


def _check_archive(path, cookie, markers):
    found = False
    with zipfile.ZipFile(path) as archive:
        for entry in archive.infolist():
            name = entry.filename.encode()
            content = archive.read(entry)
            if any(marker in name or marker in content for marker in markers):
                raise RuntimeError("Archive contains transient action capture data")
            if name.endswith(b"/cookies.sqlite") and cookie in content:
                found = True
    if not found:
        raise RuntimeError("Archive lacks persistent leader cookie")


def _backup(device, profile_id):
    # A backup can outlast an ordinary UI request on a busy desktop.
    # This mutation is attempted once, even if the response is lost.
    response = device.context.request.post(
        f"{device.origin}/api/v1/system/backups",
        data={"profile_ids": [profile_id]},
        headers={"Origin": device.origin},
        timeout=600000,
        max_retries=0,
    )
    if not response.ok:
        raise RuntimeError("Backup request failed")
    result = response.json()["data"]
    if result["skipped"] or len(result["backups"]) != 1:
        raise RuntimeError("Installed leader backup unavailable")
    backup = result["backups"][0]
    if backup["profile_id"] != profile_id or not re.fullmatch("[0-9a-f]{32}", backup["id"]):
        raise RuntimeError("Unexpected leader backup")
    # Identical restore points can share the ZIP of an earlier automatic backup.
    folder = device.work / "data" / "backups"
    record = json.loads((folder / f"{backup['id']}.json").read_bytes())
    if record["profile_id"] != profile_id or not re.fullmatch("[0-9a-f]{32}", record["archive_id"]):
        raise RuntimeError("Unexpected leader backup record")
    return folder / f"{record['archive_id']}.zip"


def verify_archives(device, profile_id, cookie, *, markers=()):
    """Pass the unique persistent cookie value and optional in-memory channel canaries.

    Export and backup run in the installed app. Exercise the device snapshot
    writer separately on a private copy, never on a running manager's files.
    """
    if not cookie:
        raise ValueError("A cookie canary is required")
    markers = _CAPTURE + tuple(m.encode() if isinstance(m, str) else m for m in markers)
    with tempfile.TemporaryDirectory(dir=device.work) as temporary:
        root = Path(temporary).resolve() / "archives"
        create_private_directory(root)
        exported = root / "export.zip"
        response = device.context.request.get(
            f"{device.origin}/api/v1/profiles/{profile_id}/export",
            headers={"Origin": device.origin},
            timeout=180000,
        )
        try:
            if not response.ok:
                raise RuntimeError("Installed leader export unavailable")
            exported.write_bytes(response.body())
        finally:
            response.dispose()
        _check_archive(exported, cookie.encode(), markers)
        _check_archive(_backup(device, profile_id), cookie.encode(), markers)
        restored = root / "restored"
        extract_data(exported, restored)
        snapshot = root / "snapshot.zip"
        build_snapshot(
            Profile(**read_archive(exported)), restored, snapshot, installed_compatibility()
        )
        _check_archive(snapshot, cookie.encode(), markers)
    return {"export": True, "backup": True, "device_snapshot_from_export": True}
