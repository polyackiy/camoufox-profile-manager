"""Apply an opt-in checkout exception to one persistent browser profile."""

import json
import os
import re
import shutil
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from packaging.version import Version

from ..sync.quiescence import browser_profile_lock

_FIREFOX_PERMISSION = "trackingprotection"
_MANAGED_PERMISSIONS = ".cpm-stripe-permissions"
_UBO_ID = "uBlock0@raymondhill.net"


def _create_permissions_database(connection: sqlite3.Connection) -> None:
    # Native Firefox permission database format used by the paired browser.
    connection.execute(
        "CREATE TABLE moz_perms (id INTEGER PRIMARY KEY, origin TEXT, type TEXT, "
        "permission INTEGER, expireType INTEGER, expireTime INTEGER, modificationTime INTEGER)"
    )
    connection.execute(
        "CREATE TABLE moz_hosts (id INTEGER PRIMARY KEY, host TEXT, type TEXT, "
        "permission INTEGER, expireType INTEGER, expireTime INTEGER, modificationTime INTEGER, "
        "isInBrowserElement INTEGER)"
    )
    connection.execute(
        "CREATE TABLE moz_origin_interactions (origin TEXT PRIMARY KEY, lastInteractionTime INTEGER)"
    )
    connection.execute("PRAGMA user_version = 13")


def prepare_firefox_permissions(profile_dir: Path, hostname: str | None) -> None:
    """Change only the manager's ETP entry, while the profile lease is held."""
    marker = profile_dir / _MANAGED_PERMISSIONS
    if hostname is None and not marker.exists():
        return

    profile_dir.mkdir(parents=True, exist_ok=True)
    with browser_profile_lock(profile_dir):
        _set_firefox_permission(profile_dir, marker, hostname)


def _set_firefox_permission(profile_dir: Path, marker: Path, hostname: str | None) -> None:
    database = profile_dir / "permissions.sqlite"
    if hostname is None and not database.exists():
        marker.unlink(missing_ok=True)
        return
    paths = [
        database,
        marker,
        *(profile_dir / f"permissions.sqlite-{suffix}" for suffix in ("wal", "shm", "journal")),
    ]
    if any(path.is_symlink() for path in paths):
        raise ValueError("Invalid Firefox checkout permission storage")

    with closing(sqlite3.connect(database, timeout=1.0)) as connection, connection:
        connection.execute("PRAGMA trusted_schema = OFF")
        connection.execute("BEGIN IMMEDIATE")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version == 0 and not connection.execute("SELECT 1 FROM sqlite_schema").fetchone():
            _create_permissions_database(connection)
        elif version not in (12, 13):
            raise ValueError("Unsupported Firefox permissions file for Stripe checkout")
        # Write the marker before committing the permission so a crash can
        # still be recovered on the next launch, even after clearing the option.
        if hostname is not None:
            marker.touch()

        # Record both the native row ID and its contents in the same transaction.
        # A manual permission created or changed by Firefox remains user-owned.
        connection.execute(
            "CREATE TABLE IF NOT EXISTS cpm_stripe_permission "
            "(id INTEGER PRIMARY KEY, origin TEXT, modified INTEGER)"
        )
        connection.execute(
            "DELETE FROM moz_perms WHERE type = ? AND permission = 1 AND expireType = 0 "
            "AND EXISTS (SELECT 1 FROM cpm_stripe_permission AS c "
            "WHERE c.id = moz_perms.id AND c.origin = moz_perms.origin "
            "AND c.modified = moz_perms.modificationTime)",
            (_FIREFOX_PERMISSION,),
        )
        connection.execute("DELETE FROM cpm_stripe_permission")
        if hostname is not None:
            origin = f"https://{hostname}"
            modified = time.time_ns() // 1_000_000
            existing = connection.execute(
                "SELECT permission FROM moz_perms WHERE origin = ? AND type = ?",
                (origin, _FIREFOX_PERMISSION),
            ).fetchone()
            if existing is None:
                permission = connection.execute(
                    "INSERT INTO moz_perms (origin, type, permission, expireType, expireTime, "
                    "modificationTime) VALUES (?, ?, 1, 0, 0, ?)",
                    (origin, _FIREFOX_PERMISSION, modified),
                )
                connection.execute(
                    "INSERT INTO cpm_stripe_permission VALUES (?, ?, ?)",
                    (permission.lastrowid, origin, modified),
                )
            elif existing[0] != 1:
                raise ValueError(
                    "Firefox has an explicit tracking protection setting for this site"
                )

    if hostname is None:
        marker.unlink(missing_ok=True)


def prepare_ublock(options: dict[str, Any], hostname: str, directory: Path) -> None:
    """Add one session-only filter to a private copy of the active uBlock Origin."""
    from camoufox.addons import DefaultAddons, get_addon_path
    from camoufox.pkgman import launch_path

    if options.get("browser") or options.get("from_options"):
        raise ValueError("Stripe checkout requires a browser managed by the profile launcher")

    addons = list(options.get("addons") or [])
    excluded = list(options.get("exclude_addons") or [])
    for selected in addons:
        manifest = json.loads((Path(selected) / "manifest.json").read_text(encoding="utf-8"))
        settings = manifest.get("browser_specific_settings", manifest.get("applications", {}))
        if settings.get("gecko", {}).get("id") == _UBO_ID:
            addons.remove(selected)
            source = Path(selected)
            break
    else:
        if DefaultAddons.UBO in excluded:
            raise ValueError("Stripe checkout requires uBlock Origin in this profile")
        executable = options.get("executable_path") or os.environ.get("CAMOUFOX_EXECUTABLE_PATH")
        source = Path(get_addon_path(DefaultAddons.UBO.name, executable or launch_path()))
        manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))

    if Version(manifest["version"]) < Version("1.71"):
        raise ValueError("Stripe checkout requires uBlock Origin 1.71 or later")

    start = (source / "js/start.js").read_text(encoding="utf-8")
    load_selfie = "selfieIsValid = await µb.selfieManager.load();"
    if start.count(load_selfie) != 1:
        raise ValueError("This uBlock Origin build does not support the Stripe checkout option")

    # uBO already handles these filters in memory and skips saving its compiled
    # snapshot while they are active. Its normal lists and user settings survive.
    rule = rf"@@||r.stripe.com/b^$top=/^{re.escape(hostname)}$/,ping,script,xmlhttprequest"
    destination = directory / "uBlock"
    shutil.copytree(source, destination)
    (destination / "js/start.js").write_text(
        start.replace(load_selfie, f"µb.inMemoryFilters.push({json.dumps(rule)});"),
        encoding="utf-8",
    )

    if DefaultAddons.UBO not in excluded:
        excluded.append(DefaultAddons.UBO)
    options["exclude_addons"] = excluded
    options["addons"] = [*addons, str(destination)]
