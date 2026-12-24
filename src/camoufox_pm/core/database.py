"""
SQLite storage layer for the Camoufox profile management system.
"""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from loguru import logger
from pydantic import ValidationError

from .crypto import decrypt, encrypt
from .leases import lease_expired
from .models import (
    BrowserExitRecord,
    Profile,
    ProfileGroup,
    ProfileStatus,
    ProxyCheckRecord,
    ProxyConfig,
    Schedule,
    ScheduleRun,
    UsageStats,
    normalize_tags,
)


def _serialize_proxy(proxy: ProxyConfig) -> dict:
    """Serialize a proxy for storage, encrypting the password."""
    data = proxy.model_dump()
    if data.get("password"):
        data["password"] = encrypt(data["password"])
    return data


def _deserialize_proxy(data: dict) -> ProxyConfig:
    """Rebuild a proxy from storage, decrypting the password."""
    if data.get("password"):
        data["password"] = decrypt(data["password"])
    return ProxyConfig(**data)


def _timestamp_is_live(value: object, now: datetime, separator: str) -> bool:
    if not isinstance(value, str):
        return False
    try:
        expires = datetime.fromisoformat(value)
    except ValueError:
        return False
    # Require a complete timestamp in the format written by the corresponding
    # storage method. In particular, fromisoformat also accepts bare dates.
    return expires.tzinfo is None and expires.isoformat(separator) == value and expires > now


class StaleWriteError(Exception):
    """A save built on an older version of the row than the one stored.

    The optimistic half of this project's concurrency story; core/leases.py is
    the pessimistic half. A lease answers "who may *run* this profile"; this
    answers "who may *save* this row", which is a different question because a
    profile can be edited while nobody is running it.

    Raised when a version-checked update matched no rows: somebody saved first.
    The later edit is lost loudly instead of silently overwriting theirs.
    """

    def __init__(self, profile_id: str, expected_row_version: int | None = None):
        self.profile_id = profile_id
        self.expected_row_version = expected_row_version
        super().__init__(
            f"Profile {profile_id} was changed by someone else since it was read; "
            "reload it and apply the edit again"
        )


class DatabaseManager:
    """Async-friendly SQLite database manager."""

    def __init__(self, db_path: str = "data/profiles.db"):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._connection: sqlite3.Connection = None  # type: ignore[assignment]
        logger.info(f"DatabaseManager initialized with database: {self.db_path}")

    async def initialize(self):
        """Initialize the database and create tables (safe to call twice)."""
        if self._connection is not None:
            return
        self._connection = sqlite3.connect(str(self.db_path), timeout=30.0)
        self._connection.row_factory = sqlite3.Row
        from .schema_migrations import check_schema, complete_migration

        try:
            check_schema(self._connection)
        except Exception:
            self._connection.close()
            self._connection = None
            raise
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA journal_mode = WAL")

        await self._create_tables()
        await self._migrate()
        await self._create_indexes()
        complete_migration(self._connection)
        logger.info("Database initialized")

    async def _migrate(self):
        """Bring an existing database up to the current schema.

        Tables are created with ``CREATE TABLE IF NOT EXISTS``, so a database made
        by an older version keeps its original columns forever. Each entry here
        adds one column when it is missing; adding a column is safe to re-run and
        never touches existing rows.
        """
        added_columns = {
            "profiles": [
                ("fingerprint", "TEXT"),
                ("proxy_check", "TEXT"),
                # Lease columns (see core/leases.py). NULL means free, which is
                # what an existing row gets when the column is added — every
                # profile in an upgraded database starts unleased.
                ("locked_by", "TEXT"),
                ("lock_expires", "TIMESTAMP"),
                # Optimistic-concurrency counter. Existing rows start at 0, so
                # the first version-checked save of an upgraded database has a
                # version to match against.
                ("row_version", "BIGINT NOT NULL DEFAULT 0"),
                ("deleted_at", "TIMESTAMP"),
                ("tags", "TEXT NOT NULL DEFAULT '[]'"),
            ],
        }
        for table, columns in added_columns.items():
            cursor = self._connection.execute(f"PRAGMA table_info({table})")
            existing = {row["name"] for row in cursor.fetchall()}
            for name, column_type in columns:
                if name in existing:
                    continue
                self._connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {column_type}")
                logger.info(f"Migrated {table}: added column {name}")
        self._connection.commit()

    async def _create_tables(self):
        """Create the database tables."""
        self._connection.execute("""
            CREATE TABLE IF NOT EXISTS recovery_lock (
                id INTEGER PRIMARY KEY CHECK(id = 1), holder TEXT, expires TIMESTAMP
            )
        """)
        self._connection.execute("INSERT OR IGNORE INTO recovery_lock (id) VALUES (1)")

        # Named proxies are templates. Assignment copies their configuration
        # into a profile; no foreign key can retroactively change that identity.
        self._connection.execute("""
            CREATE TABLE IF NOT EXISTS proxy_inventory (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                type TEXT NOT NULL,
                server TEXT NOT NULL,
                username TEXT,
                password TEXT,
                country TEXT,
                row_version BIGINT NOT NULL DEFAULT 0,
                last_check TEXT,
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL
            )
        """)

        # Profiles table
        self._connection.execute("""
            CREATE TABLE IF NOT EXISTS profiles (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                group_id TEXT,
                status TEXT DEFAULT 'active',
                browser_settings TEXT NOT NULL,
                proxy_config TEXT,
                extensions TEXT,
                tags TEXT NOT NULL DEFAULT '[]',
                storage_path TEXT,
                notes TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_used TIMESTAMP,
                fingerprint TEXT,
                proxy_check TEXT,
                locked_by TEXT,
                lock_expires TIMESTAMP,
                row_version BIGINT NOT NULL DEFAULT 0,
                deleted_at TIMESTAMP
            )
        """)

        # Profile groups table
        self._connection.execute("""
            CREATE TABLE IF NOT EXISTS profile_groups (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                description TEXT,
                profile_count INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Usage statistics table
        self._connection.execute("""
            CREATE TABLE IF NOT EXISTS usage_stats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                profile_id TEXT NOT NULL,
                action TEXT NOT NULL,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                duration INTEGER,
                success BOOLEAN DEFAULT 1,
                details TEXT
            )
        """)

        # User accounts for the web UI. Their mere existence turns login on, so a
        # database without rows here behaves exactly as before the table existed.
        self._connection.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                password_hash TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Login sessions, keyed by the SHA-256 of the cookie token — the token
        # itself is never stored, so this table cannot be replayed if leaked.
        self._connection.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at TIMESTAMP NOT NULL
            )
        """)

        # Scheduled tasks. New tables need no _migrate entry: IF NOT EXISTS adds
        # them to an existing database without touching what is already there.
        self._connection.execute("""
            CREATE TABLE IF NOT EXISTS schedules (
                id TEXT PRIMARY KEY,
                profile_id TEXT NOT NULL,
                action TEXT NOT NULL,
                kind TEXT NOT NULL,
                interval_minutes INTEGER,
                at_time TEXT,
                days TEXT,
                run_minutes INTEGER,
                enabled BOOLEAN DEFAULT 1,
                next_run_at TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        self._connection.execute("""
            CREATE TABLE IF NOT EXISTS schedule_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                schedule_id TEXT NOT NULL,
                started_at TIMESTAMP NOT NULL,
                finished_at TIMESTAMP,
                outcome TEXT NOT NULL,
                message TEXT
            )
        """)

        # Feature-owned table definitions keep metadata modules independent.
        from .extension_library import initialize_tables as initialize_extensions
        from .profile_templates import initialize_tables as initialize_templates
        from .saved_filters import initialize_tables as initialize_saved_filters
        from .template_batches import initialize_tables as initialize_template_batches

        initialize_extensions(self._connection)
        initialize_templates(self._connection)
        initialize_saved_filters(self._connection)
        initialize_template_batches(self._connection)
        self._connection.commit()

    async def _create_indexes(self):
        """Create indexes to optimize queries."""
        indexes = [
            "CREATE INDEX IF NOT EXISTS idx_profiles_group ON profiles(group_id)",
            "CREATE INDEX IF NOT EXISTS idx_profiles_status ON profiles(status)",
            "CREATE INDEX IF NOT EXISTS idx_profiles_created ON profiles(created_at)",
            "CREATE INDEX IF NOT EXISTS idx_usage_stats_profile ON usage_stats(profile_id)",
            "CREATE INDEX IF NOT EXISTS idx_usage_stats_timestamp ON usage_stats(timestamp)",
            "CREATE INDEX IF NOT EXISTS idx_schedules_profile ON schedules(profile_id)",
            "CREATE INDEX IF NOT EXISTS idx_schedule_runs_schedule ON schedule_runs(schedule_id)",
        ]

        for index_sql in indexes:
            self._connection.execute(index_sql)

        self._connection.commit()

    # --- Profiles ---

    def _profile_columns(self, profile: Profile) -> tuple:
        """The column values a save owns, in the order both writers use.

        Shared so the upsert and the version-checked update cannot drift apart:
        a column added to one and forgotten in the other would be written on a
        create and silently ignored on an edit.
        """
        profile.tags = normalize_tags(profile.tags)
        return (
            profile.id,
            profile.name,
            profile.group,
            profile.status.value if hasattr(profile.status, "value") else profile.status,
            json.dumps(profile.browser_settings.model_dump()),
            json.dumps(_serialize_proxy(profile.proxy)) if profile.proxy else None,
            json.dumps(profile.extensions),
            profile.storage_path,
            profile.notes,
            profile.created_at.isoformat(),
            profile.updated_at.isoformat(),
            profile.last_used.isoformat() if profile.last_used else None,
            json.dumps(profile.fingerprint) if profile.fingerprint else None,
            profile.proxy_check.model_dump_json() if profile.proxy_check else None,
            json.dumps(profile.tags, ensure_ascii=False),
        )

    def _proxy_changed(self, profile_id: str, proxy: ProxyConfig | None) -> bool:
        """Compare inside the writer transaction. Re-encrypted passwords differ on disk."""
        row = self._connection.execute(
            "SELECT proxy_config FROM profiles WHERE id = ?", (profile_id,)
        ).fetchone()
        if row is None:
            return False
        stored = _deserialize_proxy(json.loads(row[0])) if row[0] else None
        return stored != proxy

    def _upsert_profile(self, profile: Profile) -> None:
        """Insert the row, or overwrite the columns a save owns.

        An upsert rather than ``INSERT OR REPLACE``, which deletes the row and
        writes a new one: that would drop the lease and version columns, so
        renaming a profile would quietly unlock a browser another instance is
        running. ``DO UPDATE`` names only the columns a save owns, and the ones
        it does not name keep their values.
        """
        self._connection.execute(
            """
            INSERT INTO profiles (
                id, name, group_id, status, browser_settings, proxy_config,
                extensions, storage_path, notes, created_at, updated_at, last_used,
                fingerprint, proxy_check, tags
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name,
                group_id = excluded.group_id,
                status = excluded.status,
                browser_settings = excluded.browser_settings,
                proxy_config = excluded.proxy_config,
                extensions = excluded.extensions,
                storage_path = excluded.storage_path,
                notes = excluded.notes,
                created_at = excluded.created_at,
                updated_at = excluded.updated_at,
                last_used = excluded.last_used,
                fingerprint = excluded.fingerprint,
                proxy_check = excluded.proxy_check,
                tags = excluded.tags,
                proxy_revision = profiles.proxy_revision + ?
        """,
            (*self._profile_columns(profile), int(self._proxy_changed(profile.id, profile.proxy))),
        )

    async def insert_profile_if_absent(self, profile: Profile) -> bool:
        """Reserve a new local identity without overwriting an existing/trash row."""
        connection = self._connection
        if connection.in_transaction:
            raise ValueError("Profile insertion requires an idle transaction")
        previous = int(connection.execute("PRAGMA synchronous").fetchone()[0])
        connection.execute("PRAGMA synchronous=FULL")
        try:
            cursor = connection.execute(
                """INSERT INTO profiles (
                    id, name, group_id, status, browser_settings, proxy_config,
                    extensions, storage_path, notes, created_at, updated_at, last_used,
                    fingerprint, proxy_check, tags
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO NOTHING""",
                self._profile_columns(profile),
            )
            inserted = cursor.rowcount == 1
            connection.commit()
            return inserted
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.execute(f"PRAGMA synchronous={previous}")

    async def save_profile(self, profile: Profile, expected_row_version: int | None = None):
        """Save a profile.

        With ``expected_row_version`` the write lands only while the stored
        ``row_version`` still matches what the caller read, and bumps it;
        matching no rows raises ``StaleWriteError`` rather than overwriting
        whoever got there first. That is what makes editing one profile from
        two places safe. Without a version the row is written as before.

        Either way the lease columns survive untouched: a save must never break
        or take another instance's lease.
        """
        profile.updated_at = datetime.now()
        with self._connection:
            if not self._connection.in_transaction:
                self._connection.execute("BEGIN IMMEDIATE")
            if expected_row_version is None:
                self._upsert_profile(profile)
            else:
                self._save_profile_if_unchanged(profile, expected_row_version)
        logger.debug(f"Profile {profile.name} saved")

    def _save_profile_if_unchanged(self, profile: Profile, expected_row_version: int) -> None:
        """One guarded statement: update only while the version still matches.

        Never creates a row. There is nothing to guard on a row that does not
        exist yet, and silently inserting one would turn "somebody deleted this
        profile while you were editing it" into a resurrection.
        """
        cursor = self._connection.execute(
            """
            UPDATE profiles SET
                name = ?, group_id = ?, status = ?, browser_settings = ?,
                proxy_config = ?, extensions = ?, storage_path = ?, notes = ?,
                created_at = ?, updated_at = ?, last_used = ?, fingerprint = ?,
                proxy_check = ?, tags = ?, row_version = row_version + 1,
                proxy_revision = proxy_revision + ?
            WHERE id = ? AND row_version = ? AND deleted_at IS NULL
            """,
            (
                *self._profile_columns(profile)[1:],
                int(self._proxy_changed(profile.id, profile.proxy)),
                profile.id,
                expected_row_version,
            ),
        )
        if cursor.rowcount == 0:
            raise StaleWriteError(profile.id, expected_row_version)
        # Keep the caller's copy in step with the row it just wrote: the next
        # edit reads its row_version, and it must be the one this write produced.
        profile.row_version = expected_row_version + 1
        profile.proxy_revision = self._connection.execute(
            "SELECT proxy_revision FROM profiles WHERE id = ?", (profile.id,)
        ).fetchone()[0]

    async def get_profile(self, profile_id: str, include_deleted: bool = False) -> Profile | None:
        """Get an active profile, or explicitly include the trash."""
        query = "SELECT * FROM profiles WHERE id = ?"
        if not include_deleted:
            query += " AND deleted_at IS NULL"
        cursor = self._connection.execute(query, (profile_id,))
        row = cursor.fetchone()

        if row:
            return self._row_to_profile(row)
        return None

    async def update_profile(self, profile: Profile, expected_row_version: int | None = None):
        """Update a profile, optionally guarded against a concurrent save."""
        await self.save_profile(profile, expected_row_version)
        logger.debug(f"Profile {profile.name} updated")

    async def durable_update_profile(self, profile: Profile, expected_row_version: int) -> None:
        """Publish a journalled profile pointer with a FULL-synchronous CAS commit.

        This coroutine contains no suspension points: another event-loop task
        cannot use the shared connection while its durability setting is changed.
        Existing users/grants/schedules and lease columns remain untouched.
        """
        if type(expected_row_version) is not int or expected_row_version < 0:
            raise ValueError("A current profile version is required")
        connection = self._connection
        if connection.in_transaction:
            raise ValueError("Durable profile publication requires an idle transaction")
        previous = int(connection.execute("PRAGMA synchronous").fetchone()[0])
        original_version = profile.row_version
        original_proxy_revision = profile.proxy_revision
        connection.execute("PRAGMA synchronous=FULL")
        try:
            connection.execute("BEGIN IMMEDIATE")
            profile.updated_at = datetime.now()
            self._save_profile_if_unchanged(profile, expected_row_version)
            connection.commit()
        except BaseException:
            connection.rollback()
            profile.row_version = original_version
            profile.proxy_revision = original_proxy_revision
            raise
        finally:
            connection.execute(f"PRAGMA synchronous={previous}")

    async def set_proxy_check(self, profile_id: str, record: ProxyCheckRecord | None) -> None:
        """Write only the proxy check, leaving every other column alone.

        A check takes seconds — up to thirty against a proxy that never answers —
        and `save_profile` replaces the whole row. Writing back a Profile read
        before that wait would revert anything edited during it, which is the
        hazard already noted in profile_manager.launch_browser. This also keeps a
        check from touching `updated_at`: asking a proxy a question is not an
        edit, and a bulk check should not make a selection look modified.
        """
        self._connection.execute(
            "UPDATE profiles SET proxy_check = ? WHERE id = ?",
            (record.model_dump_json() if record else None, profile_id),
        )
        self._connection.commit()

    async def set_launch_pin(
        self, profile_id: str, fingerprint: dict | None, last_used: datetime
    ) -> None:
        """Write only what a launch owns: the pinned machine and the timestamp.

        A targeted write for the same reason as ``set_proxy_check``. A launch
        resolves a fingerprint, which can fetch the uBlock addon over the
        network on a fresh install, and writing a whole Profile back after that
        would revert anything edited while it ran. Naming the two columns a
        launch actually owns removes the hazard rather than guarding against it,
        and leaves the row's version alone: starting a browser is not an edit of
        the profile, so it must not make a concurrent editor's save go stale.
        """
        self._connection.execute(
            "UPDATE profiles SET fingerprint = ?, last_used = ?, updated_at = ? WHERE id = ?",
            (
                json.dumps(fingerprint) if fingerprint else None,
                last_used.isoformat(),
                last_used.isoformat(),
                profile_id,
            ),
        )
        self._connection.commit()

    async def set_last_browser_exit(self, profile_id: str, record: BrowserExitRecord) -> None:
        """A successful launch owns this field, independently of profile saves."""
        with self._connection:
            self._connection.execute(
                "UPDATE profiles SET last_browser_exit = ? WHERE id = ? AND deleted_at IS NULL",
                (record.model_dump_json(), profile_id),
            )

    async def delete_profile(self, profile_id: str) -> bool:
        """Delete a profile, and the schedules that would otherwise fire against it."""
        self._connection.execute(
            "DELETE FROM schedule_runs WHERE schedule_id IN "
            "(SELECT id FROM schedules WHERE profile_id = ?)",
            (profile_id,),
        )
        self._connection.execute("DELETE FROM schedules WHERE profile_id = ?", (profile_id,))
        cursor = self._connection.execute("DELETE FROM profiles WHERE id = ?", (profile_id,))
        self._connection.commit()
        deleted = cursor.rowcount > 0

        if deleted:
            logger.debug(f"Profile {profile_id} deleted")

        return deleted

    async def set_profile_trashed(self, profile_id: str, trashed: bool) -> bool:
        """Retain the row and directory; pause schedules when moving into trash."""
        with self._connection:
            cursor = self._connection.execute(
                "UPDATE profiles SET deleted_at = ?, row_version = row_version + 1 "
                "WHERE id = ? AND deleted_at IS " + ("NULL" if trashed else "NOT NULL"),
                (datetime.now().isoformat() if trashed else None, profile_id),
            )
            if cursor.rowcount and trashed:
                self._connection.execute(
                    "UPDATE schedules SET enabled = 0 WHERE profile_id = ?", (profile_id,)
                )
        return cursor.rowcount > 0

    def _profile_filters(self, filters: dict | None = None) -> tuple[str, list]:
        filters = filters or {}
        predicate = (
            "deleted_at IS NOT NULL"
            if filters.get("trashed")
            else "1=1"
            if filters.get("include_deleted")
            else "deleted_at IS NULL"
        )
        params: list = []
        if "group" in filters:
            if filters["group"] == "__ungrouped__" or filters["group"] is None:
                predicate += " AND group_id IS NULL"
            else:
                predicate += " AND group_id = ?"
                params.append(filters["group"])
        if "status" in filters:
            predicate += " AND status = ?"
            params.append(filters["status"])
        if "name_like" in filters:
            predicate += " AND name LIKE ?"
            params.append(f"%{filters['name_like']}%")
        if filters.get("search"):
            # Search is literal, including percent/underscore; never SQL syntax.
            value = (
                str(filters["search"]).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            )
            predicate += " AND (name LIKE ? ESCAPE '\\' OR id LIKE ? ESCAPE '\\')"
            params.extend([f"%{value}%", f"%{value}%"])
        requested = filters.get("tags", [])
        if filters.get("tag"):
            requested = [*requested, filters["tag"]]
        for tag in normalize_tags(requested):
            predicate += " AND EXISTS (SELECT 1 FROM json_each(profiles.tags) WHERE value = ?)"
            params.append(tag)
        return predicate, params

    async def list_profiles(
        self, filters: dict | None = None, limit: int | None = None, offset: int = 0
    ) -> list[Profile]:
        """Filter before pagination; listing and counting use identical predicates."""
        predicate, params = self._profile_filters(filters)
        query = f"SELECT * FROM profiles WHERE {predicate} ORDER BY created_at DESC, id"
        if limit is not None or offset:
            query += " LIMIT ?"
            params.append(limit if limit is not None else -1)
        if offset:
            query += " OFFSET ?"
            params.append(offset)
        rows = self._connection.execute(query, params).fetchall()
        return [self._row_to_profile(row) for row in rows]

    async def profile_list_state(self, visible: set[str] | None) -> tuple:
        """Revision of the committed list and groups visible to one subscriber.

        Normal writes, including bulk assignment and sync apply, change the
        version or update timestamp. Targeted diagnostic writes and group moves
        also participate. Lease renewals and unrelated database writes do not
        invalidate the list.
        """
        allowed = ""
        params: tuple = ()
        if visible is not None:
            allowed = " AND p.id IN (SELECT value FROM json_each(?))"
            params = (json.dumps(list(visible)),)
        rows = self._connection.execute(
            """
            SELECT p.id, p.row_version, p.updated_at, p.proxy_check, p.last_browser_exit, p.group_id,
                   g.name, g.description
            FROM profiles p LEFT JOIN profile_groups g ON p.group_id = g.id
            WHERE p.deleted_at IS NULL
            """
            + allowed
            + " ORDER BY p.id",
            params,
        )
        profiles = tuple(map(tuple, rows))
        groups: tuple[tuple, ...] = ()
        if visible is None:
            groups = tuple(
                map(
                    tuple,
                    self._connection.execute(
                        "SELECT id, name, description FROM profile_groups ORDER BY id"
                    ),
                )
            )
        return profiles, groups

    async def count_profiles(self, filters: dict | None = None) -> int:
        predicate, params = self._profile_filters(filters)
        return self._connection.execute(
            f"SELECT COUNT(*) FROM profiles WHERE {predicate}", params
        ).fetchone()[0]

    async def set_profile_tags(
        self, profile_id: str, tags: list[str], expected_row_version: int
    ) -> Profile:
        """A metadata-only CAS; never replaces browser settings, leases or launch pins."""
        with self._connection:
            cursor = self._connection.execute(
                "UPDATE profiles SET tags = ?, updated_at = ?, row_version = row_version + 1 "
                "WHERE id = ? AND row_version = ? AND deleted_at IS NULL",
                (
                    json.dumps(normalize_tags(tags), ensure_ascii=False),
                    datetime.now().isoformat(),
                    profile_id,
                    expected_row_version,
                ),
            )
            if not cursor.rowcount:
                raise StaleWriteError(profile_id, expected_row_version)
        profile = await self.get_profile(profile_id)
        assert profile is not None
        return profile

    # --- Profile groups ---

    async def save_profile_group(self, group: ProfileGroup):
        """Save a profile group."""
        self._connection.execute(
            """
            INSERT OR REPLACE INTO profile_groups (
                id, name, description, profile_count, created_at
            ) VALUES (?, ?, ?, ?, ?)
        """,
            (
                group.id,
                group.name,
                group.description,
                group.profile_count,
                group.created_at.isoformat(),
            ),
        )
        self._connection.commit()
        logger.debug(f"Group {group.name} saved")

    async def list_profile_groups(self) -> list[ProfileGroup]:
        """List all groups."""
        cursor = self._connection.execute("""
            SELECT pg.*, COUNT(p.id) as actual_count
            FROM profile_groups pg
            LEFT JOIN profiles p ON pg.id = p.group_id AND p.deleted_at IS NULL
            GROUP BY pg.id
            ORDER BY pg.created_at DESC
        """)
        rows = cursor.fetchall()

        groups = []
        for row in rows:
            group = ProfileGroup(
                id=row["id"],
                name=row["name"],
                description=row["description"],
                profile_count=row["actual_count"],
                created_at=datetime.fromisoformat(row["created_at"]),
            )
            groups.append(group)

        return groups

    async def delete_profile_group(self, group_id: str) -> bool:
        """Delete a profile group."""
        # Ungroup the profiles that belonged to this group
        self._connection.execute(
            "UPDATE profiles SET group_id = NULL WHERE group_id = ?", (group_id,)
        )

        # Delete the group
        cursor = self._connection.execute("DELETE FROM profile_groups WHERE id = ?", (group_id,))
        self._connection.commit()

        return cursor.rowcount > 0

    # --- Statistics ---

    async def log_usage(self, usage_stats: UsageStats):
        """Record a usage statistic."""
        self._connection.execute(
            """
            INSERT INTO usage_stats (
                profile_id, action, timestamp, duration, success, details
            ) VALUES (?, ?, ?, ?, ?, ?)
        """,
            (
                usage_stats.profile_id,
                usage_stats.action,
                usage_stats.timestamp.isoformat(),
                usage_stats.duration,
                usage_stats.success,
                json.dumps(usage_stats.details) if usage_stats.details else None,
            ),
        )
        self._connection.commit()

    async def get_profile_usage_stats(self, profile_id: str, limit: int = 100) -> list[UsageStats]:
        """Get usage statistics for a profile."""
        cursor = self._connection.execute(
            """
            SELECT * FROM usage_stats
            WHERE profile_id = ?
            ORDER BY timestamp DESC
            LIMIT ?
        """,
            (profile_id, limit),
        )

        rows = cursor.fetchall()
        stats = []

        for row in rows:
            stat = UsageStats(
                id=row["id"],
                profile_id=row["profile_id"],
                action=row["action"],
                timestamp=datetime.fromisoformat(row["timestamp"]),
                duration=row["duration"],
                success=bool(row["success"]),
                details=json.loads(row["details"]) if row["details"] else None,
            )
            stats.append(stat)

        return stats

    # --- Users and sessions ---

    async def create_user(
        self,
        user_id: str,
        username: str,
        password_hash: str,
        role: str = "administrator",
        actor=None,
    ) -> None:
        """Create a user; raises ``ValueError`` when the username is taken."""
        if role not in {"administrator", "operator", "viewer"}:
            raise ValueError("Invalid role")
        try:
            with self._connection:
                self._connection.execute(
                    "INSERT INTO users (id, username, password_hash, created_at, role) VALUES (?, ?, ?, ?, ?)",
                    (user_id, username, password_hash, datetime.now().isoformat(), role),
                )
                if actor is not None:
                    self._audit(actor, "user.create", username, "success")
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"User {username!r} already exists") from exc
        # Deliberately logs the name only, never the hash.
        logger.info(f"User {username} created")

    async def get_user_by_username(self, username: str) -> dict | None:
        cursor = self._connection.execute(
            "SELECT id, username, password_hash, role FROM users WHERE username = ?", (username,)
        )
        row = cursor.fetchone()
        return dict(row) if row else None

    async def update_user_password(self, username: str, password_hash: str, actor=None) -> bool:
        return await self.update_user_access(username, password_hash=password_hash, actor=actor)

    def _protect_admin(self, username, role=None):
        user = self._connection.execute(
            "SELECT role FROM users WHERE username = ?", (username,)
        ).fetchone()
        if user and user["role"] == "administrator" and role != "administrator":
            if (
                self._connection.execute(
                    "SELECT COUNT(*) FROM users WHERE role = 'administrator'"
                ).fetchone()[0]
                <= 1
            ):
                raise ValueError("Cannot remove the last administrator")

    async def update_user_access(self, username, role=None, password_hash=None, actor=None):
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            if role is not None:
                self._protect_admin(username, role)
                self._connection.execute(
                    "UPDATE users SET role = ? WHERE username = ?", (role, username)
                )
            user = self._connection.execute(
                "SELECT id FROM users WHERE username = ?", (username,)
            ).fetchone()
            if not user:
                return False
            if password_hash is not None:
                self._connection.execute(
                    "UPDATE users SET password_hash = ? WHERE username = ?",
                    (password_hash, username),
                )
            if password_hash is not None or role is not None:
                self._connection.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
            if actor is not None:
                self._audit(actor, "user.update", username, "success")
        return True

    async def delete_user(self, username: str, actor=None) -> bool:
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            self._protect_admin(username)
            cursor = self._connection.execute("DELETE FROM users WHERE username = ?", (username,))
            if cursor.rowcount and actor is not None:
                self._audit(actor, "user.delete", username, "success")
        return cursor.rowcount > 0

    def _audit(self, actor, action, object_id, result):
        self._connection.execute(
            "INSERT INTO audit_events(actor_kind,actor_username,action,object_id,result,created_at) VALUES (?,?,?,?,?,?)",
            (
                actor.kind,
                actor.username,
                action,
                object_id,
                result,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        self._connection.execute(
            "DELETE FROM audit_events WHERE id NOT IN (SELECT id FROM audit_events ORDER BY id DESC LIMIT 10000)"
        )

    async def append_audit(self, actor, action, object_id=None, result="success"):
        with self._connection:
            self._audit(actor, action, object_id, result)

    async def list_audit(self, offset=0, limit=100, actor=None, action=None, result=None):
        clauses, values = [], []
        for column, value in (("actor_username", actor), ("action", action), ("result", result)):
            if value is not None:
                clauses.append(column + " = ?")
                values.append(value)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = self._connection.execute(
            "SELECT * FROM audit_events" + where + " ORDER BY id DESC LIMIT ? OFFSET ?",
            (*values, min(max(limit, 1), 1000), min(max(offset, 0), 10000)),
        )
        return [dict(row) for row in rows]

    async def count_audit(self, actor=None, action=None, result=None):
        clauses, values = [], []
        for column, value in (("actor_username", actor), ("action", action), ("result", result)):
            if value is not None:
                clauses.append(column + " = ?")
                values.append(value)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        return self._connection.execute(
            "SELECT COUNT(*) FROM audit_events" + where, values
        ).fetchone()[0]

    async def set_profile_grant(self, username, profile_id, can_export=False, actor=None):
        with self._connection:
            self._connection.execute(
                "INSERT INTO profile_grants(username,profile_id,can_export) VALUES (?,?,?) ON CONFLICT(username,profile_id) DO UPDATE SET can_export=excluded.can_export",
                (username, profile_id, bool(can_export)),
            )
            if actor is not None:
                self._audit(actor, "grant.set", f"{username}/{profile_id}", "success")

    async def delete_profile_grant(self, username, profile_id, actor=None):
        with self._connection:
            cursor = self._connection.execute(
                "DELETE FROM profile_grants WHERE username=? AND profile_id=?",
                (username, profile_id),
            )
            if cursor.rowcount and actor is not None:
                self._audit(actor, "grant.delete", f"{username}/{profile_id}", "success")
        return cursor.rowcount > 0

    async def list_profile_grants(self, username):
        return [
            dict(row)
            for row in self._connection.execute(
                "SELECT profile_id,can_export FROM profile_grants WHERE username=? ORDER BY profile_id",
                (username,),
            )
        ]

    async def count_users(self) -> int:
        cursor = self._connection.execute("SELECT COUNT(*) FROM users")
        return cursor.fetchone()[0]

    async def list_users(self) -> list[dict]:
        """Usernames and creation times only — hashes stay in the table."""
        cursor = self._connection.execute(
            "SELECT id, username, created_at, role FROM users ORDER BY created_at"
        )
        return [dict(row) for row in cursor.fetchall()]

    async def create_session(self, token_hash: str, user_id: str, expires_at: datetime) -> None:
        self._connection.execute(
            "INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (token_hash, user_id, datetime.now().isoformat(), expires_at.isoformat()),
        )
        self._connection.commit()

    async def get_session(self, token_hash: str) -> dict | None:
        cursor = self._connection.execute(
            """
            SELECT s.token_hash, s.user_id, s.expires_at, u.username
            FROM sessions s JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = ?
            """,
            (token_hash,),
        )
        row = cursor.fetchone()
        return dict(row) if row else None

    async def action_sync_administrator(
        self, token_hash: str, username: str, holder: str, profile_ids: tuple[str, ...]
    ) -> str | None:
        """Read the live administrator and the entire requested lease cohort together."""
        placeholders = ",".join("?" for _ in profile_ids) or "NULL"
        rows = self._connection.execute(
            f"""
            SELECT s.user_id, s.expires_at, p.lock_expires
            FROM sessions s JOIN users u ON u.id = s.user_id
            LEFT JOIN profiles p ON p.id IN ({placeholders})
              AND p.locked_by = ? AND p.deleted_at IS NULL
            WHERE s.token_hash = ? AND u.username COLLATE BINARY = ? AND u.role = 'administrator'
            """,
            (*profile_ids, holder, token_hash, username),
        ).fetchall()
        if len(rows) != max(1, len(profile_ids)):
            return None
        # Sessions use local wall time, while leases are persisted in UTC.
        now = datetime.now(timezone.utc)
        local_now = now.astimezone().replace(tzinfo=None)
        if not _timestamp_is_live(rows[0]["expires_at"], local_now, "T"):
            return None
        utc_now = now.replace(tzinfo=None)
        if profile_ids and not all(
            _timestamp_is_live(row["lock_expires"], utc_now, " ") for row in rows
        ):
            return None
        return rows[0]["user_id"]

    async def delete_session(self, token_hash: str) -> bool:
        cursor = self._connection.execute(
            "DELETE FROM sessions WHERE token_hash = ?", (token_hash,)
        )
        self._connection.commit()
        return cursor.rowcount > 0

    async def delete_expired_sessions(self) -> int:
        cursor = self._connection.execute(
            "DELETE FROM sessions WHERE expires_at <= ?", (datetime.now().isoformat(),)
        )
        self._connection.commit()
        return cursor.rowcount

    # --- Schedules ---

    async def save_schedule(self, schedule: Schedule):
        """Insert or replace a schedule."""
        self._connection.execute(
            """
            INSERT OR REPLACE INTO schedules (
                id, profile_id, action, kind, interval_minutes, at_time, days,
                run_minutes, enabled, next_run_at, created_at, updated_at, actor_kind, actor_username, actor_user_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
            (
                schedule.id,
                schedule.profile_id,
                schedule.action,
                schedule.kind,
                schedule.interval_minutes,
                schedule.at_time,
                json.dumps(schedule.days) if schedule.days else None,
                schedule.run_minutes,
                schedule.enabled,
                schedule.next_run_at.isoformat() if schedule.next_run_at else None,
                schedule.created_at.isoformat(),
                schedule.updated_at.isoformat(),
                schedule.actor_kind,
                schedule.actor_username,
                schedule.actor_user_id,
            ),
        )
        self._connection.commit()

    async def get_schedule(self, schedule_id: str) -> Schedule | None:
        """Get a schedule by ID."""
        cursor = self._connection.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,))
        row = cursor.fetchone()
        return self._row_to_schedule(row) if row else None

    async def list_schedules(self, profile_id: str | None = None) -> list[Schedule]:
        """List schedules, oldest first so the UI order is stable."""
        if profile_id:
            cursor = self._connection.execute(
                "SELECT * FROM schedules WHERE profile_id = ? ORDER BY created_at",
                (profile_id,),
            )
        else:
            cursor = self._connection.execute("SELECT * FROM schedules ORDER BY created_at")
        return [self._row_to_schedule(row) for row in cursor.fetchall()]

    async def delete_schedule(self, schedule_id: str) -> bool:
        """Delete a schedule and its run history."""
        self._connection.execute("DELETE FROM schedule_runs WHERE schedule_id = ?", (schedule_id,))
        cursor = self._connection.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
        self._connection.commit()
        return cursor.rowcount > 0

    async def log_schedule_run(self, run: ScheduleRun, keep: int = 20) -> ScheduleRun:
        """Record one firing and prune the history to the newest ``keep`` rows.

        Bounded per schedule rather than by age: an every-five-minutes schedule
        would otherwise write hundreds of rows a day into a database that also
        holds the profiles.
        """
        cursor = self._connection.execute(
            """
            INSERT INTO schedule_runs (schedule_id, started_at, finished_at, outcome, message)
            VALUES (?, ?, ?, ?, ?)
        """,
            (
                run.schedule_id,
                run.started_at.isoformat(),
                run.finished_at.isoformat() if run.finished_at else None,
                run.outcome,
                run.message,
            ),
        )
        run.id = cursor.lastrowid
        self._connection.execute(
            """
            DELETE FROM schedule_runs WHERE schedule_id = ? AND id NOT IN (
                SELECT id FROM schedule_runs WHERE schedule_id = ? ORDER BY id DESC LIMIT ?
            )
        """,
            (run.schedule_id, run.schedule_id, keep),
        )
        self._connection.commit()
        return run

    async def list_schedule_runs(self, schedule_id: str, limit: int = 20) -> list[ScheduleRun]:
        """Get the newest runs of a schedule, newest first."""
        cursor = self._connection.execute(
            "SELECT * FROM schedule_runs WHERE schedule_id = ? ORDER BY id DESC LIMIT ?",
            (schedule_id, limit),
        )
        return [
            ScheduleRun(
                id=row["id"],
                schedule_id=row["schedule_id"],
                started_at=datetime.fromisoformat(row["started_at"]),
                finished_at=(
                    datetime.fromisoformat(row["finished_at"]) if row["finished_at"] else None
                ),
                outcome=row["outcome"],
                message=row["message"],
            )
            for row in cursor.fetchall()
        ]

    # --- Leases ---

    # See core/leases.py for what a lease is and why it exists. Every method
    # here is a single statement whose WHERE clause carries the decision, so
    # SQLite's write lock — not the application — picks the winner when two
    # processes ask at once.

    async def acquire_lease(
        self, profile_id: str, holder: str, ttl_seconds: int, include_deleted: bool = False
    ) -> bool:
        """Take the lease on a profile, if it is free. Never blocks.

        The three arms of the guard are the three ways a lease may be taken:
        nobody holds it, the holder's TTL ran out (their machine is gone), or
        we already hold it. That last arm makes re-acquisition idempotent — a
        process must be able to pick its own lease back up instead of waiting
        out a TTL it set itself.

        Returns ``False`` without touching the row when someone else holds an
        unexpired lease; callers turn that into ``ProfileLocked``.
        """
        cursor = self._connection.execute(
            """
            UPDATE profiles
               SET locked_by = ?,
                   lock_expires = datetime('now', '+' || ? || ' seconds')
             WHERE id = ? AND (deleted_at IS NULL OR ?)
               AND (locked_by IS NULL
                    OR locked_by = ?
                    OR julianday(lock_expires) < julianday('now'))
            """,
            (holder, ttl_seconds, profile_id, include_deleted, holder),
        )
        # Without the commit the lease lives inside this connection's open
        # transaction, where no other process can see it — the opposite of
        # what it is for.
        self._connection.commit()
        return cursor.rowcount > 0

    async def renew_lease(self, profile_ids: list[str], holder: str, ttl_seconds: int) -> int:
        """Push out the expiry of the leases we still hold; returns how many.

        A profile missing from the count has been taken over or has expired.
        The caller treats that as a lost lease rather than trying to win it
        back: something else is already driving that identity.
        """
        if not profile_ids:
            return 0
        placeholders = ",".join("?" for _ in profile_ids)
        cursor = self._connection.execute(
            f"""
            UPDATE profiles
               SET lock_expires = datetime('now', '+' || ? || ' seconds')
             WHERE id IN ({placeholders}) AND locked_by = ?
            """,
            (ttl_seconds, *profile_ids, holder),
        )
        self._connection.commit()
        return cursor.rowcount

    async def release_lease(self, profile_id: str, holder: str) -> bool:
        """Hand the lease back, but only if we still hold it.

        Guarded on the holder id so a slow teardown cannot clear the lease of
        whoever took the profile over after ours expired.
        """
        cursor = self._connection.execute(
            "UPDATE profiles SET locked_by = NULL, lock_expires = NULL "
            "WHERE id = ? AND locked_by = ?",
            (profile_id, holder),
        )
        self._connection.commit()
        return cursor.rowcount > 0

    async def force_release_lease(self, profile_id: str) -> str | None:
        """Clear a lease whoever holds it; returns the holder it was taken from.

        Read then clear, because the UPDATE cannot report the value it just
        erased. Nothing can interleave: SQLite admits one writer at a time.

        Deliberately absent from the HTTP API. A force-unlock button is the
        quickest route back to two machines on one identity, so it lives only
        behind the CLI, where reaching for it means deliberate shell access to
        the host (``camoufox-pm unlock``).
        """
        row = self._connection.execute(
            "SELECT locked_by FROM profiles WHERE id = ? AND locked_by IS NOT NULL",
            (profile_id,),
        ).fetchone()
        if row is None:
            return None
        self._connection.execute(
            "UPDATE profiles SET locked_by = NULL, lock_expires = NULL WHERE id = ?",
            (profile_id,),
        )
        self._connection.commit()
        return row["locked_by"]

    async def get_lease(self, profile_id: str) -> tuple[str | None, str | None] | None:
        """Return ``(locked_by, lock_expires)``, or ``None`` if no such profile.

        A plain read, so it reports an expired lease exactly as stored. Callers
        asking "is this held right now" pass the expiry through
        :func:`~camoufox_pm.core.leases.lease_expired`, or simply try to acquire.
        """
        cursor = self._connection.execute(
            "SELECT locked_by, lock_expires FROM profiles WHERE id = ?", (profile_id,)
        )
        row = cursor.fetchone()
        if row is None:
            return None
        return row["locked_by"], row["lock_expires"]

    async def get_lease_holders(self) -> list[dict]:
        """Every lease in the database, expired ones included, for inspection."""
        cursor = self._connection.execute(
            """
            SELECT id, name, locked_by, lock_expires
              FROM profiles
             WHERE locked_by IS NOT NULL
             ORDER BY id
            """
        )
        return [
            {
                "id": row["id"],
                "name": row["name"],
                "locked_by": row["locked_by"],
                "lock_expires": row["lock_expires"],
                "expired": lease_expired(row["lock_expires"]),
            }
            for row in cursor.fetchall()
        ]

    async def acquire_recovery_lock(self, holder: str, ttl_seconds: int) -> bool:
        cursor = self._connection.execute(
            "UPDATE recovery_lock SET holder = ?, expires = datetime('now', '+' || ? || ' seconds') "
            "WHERE id = 1 AND (holder IS NULL OR holder = ? "
            "OR julianday(expires) < julianday('now'))",
            (holder, ttl_seconds, holder),
        )
        self._connection.commit()
        return cursor.rowcount > 0

    async def release_recovery_lock(self, holder: str) -> None:
        self._connection.execute(
            "UPDATE recovery_lock SET holder = NULL, expires = NULL WHERE id = 1 AND holder = ?",
            (holder,),
        )
        self._connection.commit()

    # --- Utilities ---

    def _row_to_schedule(self, row) -> Schedule:
        """Convert a database row into a Schedule object."""
        return Schedule(
            id=row["id"],
            profile_id=row["profile_id"],
            action=row["action"],
            kind=row["kind"],
            interval_minutes=row["interval_minutes"],
            at_time=row["at_time"],
            days=json.loads(row["days"]) if row["days"] else None,
            run_minutes=row["run_minutes"],
            enabled=bool(row["enabled"]),
            next_run_at=(
                datetime.fromisoformat(row["next_run_at"]) if row["next_run_at"] else None
            ),
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
            actor_kind=row["actor_kind"],
            actor_username=row["actor_username"],
            actor_user_id=row["actor_user_id"],
        )

    def _row_to_profile(self, row) -> Profile:
        """Convert a database row into a Profile object."""
        from .models import BrowserSettings

        # Parse browser_settings
        browser_settings_data = json.loads(row["browser_settings"])
        browser_settings = BrowserSettings(**browser_settings_data)

        # Parse proxy_config if present (password is decrypted on read).
        proxy = None
        if row["proxy_config"]:
            proxy = _deserialize_proxy(json.loads(row["proxy_config"]))

        # Parse extensions
        extensions = json.loads(row["extensions"]) if row["extensions"] else []

        # Present only once the profile has been launched, and absent entirely on
        # rows written before the column existed.
        keys = row.keys()
        fingerprint = (
            json.loads(row["fingerprint"]) if "fingerprint" in keys and row["fingerprint"] else None
        )
        stored_check = None
        if "proxy_check" in keys and row["proxy_check"]:
            try:
                stored_check = ProxyCheckRecord.model_validate_json(row["proxy_check"])
            except ValidationError as error:
                # A cosmetic column must not be able to take down the list: this
                # runs for every row, so raising here 500s the whole screen over
                # one unreadable value. Losing the dot is the right cost.
                logger.warning(f"Profile {row['id']}: unreadable proxy check, ignoring ({error})")

        browser_exit = None
        if row["last_browser_exit"]:
            try:
                browser_exit = BrowserExitRecord.model_validate_json(row["last_browser_exit"])
            except ValidationError:
                logger.warning(f"Profile {row['id']}: unreadable browser exit measurement")

        return Profile(
            id=row["id"],
            name=row["name"],
            group=row["group_id"],
            tags=json.loads(row["tags"] or "[]"),
            status=ProfileStatus(row["status"]),
            browser_settings=browser_settings,
            proxy=proxy,
            extensions=extensions,
            storage_path=row["storage_path"],
            notes=row["notes"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
            last_used=datetime.fromisoformat(row["last_used"]) if row["last_used"] else None,
            fingerprint=fingerprint,
            proxy_check=stored_check,
            last_browser_exit=browser_exit,
            proxy_revision=row["proxy_revision"],
            row_version=row["row_version"],
            deleted_at=datetime.fromisoformat(row["deleted_at"]) if row["deleted_at"] else None,
        )

    async def close(self):
        """Close the database connection."""
        if self._connection:
            self._connection.close()
            self._connection: sqlite3.Connection = None  # type: ignore[assignment]
        logger.info("Database connection closed")


class StorageManager:
    """StorageManager backed by the SQLite database."""

    def __init__(self, db_path: str = "data/profiles.db"):
        self.db = DatabaseManager(db_path)
        logger.info(f"StorageManager initialized with database: {db_path}")

    async def initialize(self):
        """Initialize the database."""
        await self.db.initialize()

    # Profile methods
    async def insert_profile_if_absent(self, profile: Profile) -> bool:
        return await self.db.insert_profile_if_absent(profile)

    async def save_profile(self, profile: Profile, expected_row_version: int | None = None):
        await self.db.save_profile(profile, expected_row_version)

    async def get_profile(self, profile_id: str, include_deleted: bool = False) -> Profile | None:
        return await self.db.get_profile(profile_id, include_deleted)

    async def update_profile(self, profile: Profile, expected_row_version: int | None = None):
        await self.db.update_profile(profile, expected_row_version)

    async def durable_update_profile(self, profile: Profile, expected_row_version: int) -> None:
        await self.db.durable_update_profile(profile, expected_row_version)

    async def set_proxy_check(self, profile_id: str, record: ProxyCheckRecord | None) -> None:
        await self.db.set_proxy_check(profile_id, record)

    async def set_launch_pin(
        self, profile_id: str, fingerprint: dict | None, last_used: datetime
    ) -> None:
        await self.db.set_launch_pin(profile_id, fingerprint, last_used)

    async def set_last_browser_exit(self, profile_id: str, record: BrowserExitRecord) -> None:
        await self.db.set_last_browser_exit(profile_id, record)

    async def delete_profile(self, profile_id: str) -> bool:
        return await self.db.delete_profile(profile_id)

    async def list_profiles(
        self, filters: dict | None = None, limit: int | None = None, offset: int = 0
    ) -> list[Profile]:
        return await self.db.list_profiles(filters, limit, offset)

    async def set_profile_trashed(self, profile_id: str, trashed: bool) -> bool:
        return await self.db.set_profile_trashed(profile_id, trashed)

    async def profile_list_state(self, visible: set[str] | None) -> tuple:
        return await self.db.profile_list_state(visible)

    async def count_profiles(self, filters: dict | None = None) -> int:
        return await self.db.count_profiles(filters)

    # Group methods
    async def save_profile_group(self, group: ProfileGroup):
        await self.db.save_profile_group(group)

    async def list_profile_groups(self) -> list[ProfileGroup]:
        return await self.db.list_profile_groups()

    # Statistics methods
    async def log_usage(self, usage_stats: UsageStats):
        await self.db.log_usage(usage_stats)

    async def get_profile_usage_stats(self, profile_id: str) -> list[UsageStats]:
        return await self.db.get_profile_usage_stats(profile_id)

    async def delete_profile_group(self, group_id: str) -> bool:
        return await self.db.delete_profile_group(group_id)

    async def count_audit(self, **kwargs):
        return await self.db.count_audit(**kwargs)

    async def update_user_access(self, username, role=None, password_hash=None, actor=None):
        return await self.db.update_user_access(username, role, password_hash, actor)

    async def append_audit(self, actor, action, object_id=None, result="success"):
        return await self.db.append_audit(actor, action, object_id, result)

    async def list_audit(self, **kwargs):
        return await self.db.list_audit(**kwargs)

    async def set_profile_grant(self, username, profile_id, can_export=False, actor=None):
        return await self.db.set_profile_grant(username, profile_id, can_export, actor)

    async def delete_profile_grant(self, username, profile_id, actor=None):
        return await self.db.delete_profile_grant(username, profile_id, actor)

    async def list_profile_grants(self, username):
        return await self.db.list_profile_grants(username)

    # User and session methods
    async def create_user(
        self,
        user_id: str,
        username: str,
        password_hash: str,
        role: str = "administrator",
        actor=None,
    ) -> None:
        await self.db.create_user(user_id, username, password_hash, role, actor)

    async def get_user_by_username(self, username: str) -> dict | None:
        return await self.db.get_user_by_username(username)

    async def update_user_password(self, username: str, password_hash: str, actor=None) -> bool:
        return await self.db.update_user_password(username, password_hash, actor)

    async def delete_user(self, username: str, actor=None) -> bool:
        return await self.db.delete_user(username, actor)

    async def count_users(self) -> int:
        return await self.db.count_users()

    async def list_users(self) -> list[dict]:
        return await self.db.list_users()

    async def create_session(self, token_hash: str, user_id: str, expires_at: datetime) -> None:
        await self.db.create_session(token_hash, user_id, expires_at)

    async def get_session(self, token_hash: str) -> dict | None:
        return await self.db.get_session(token_hash)

    async def action_sync_administrator(
        self, token_hash: str, username: str, holder: str, profile_ids: tuple[str, ...]
    ) -> str | None:
        return await self.db.action_sync_administrator(token_hash, username, holder, profile_ids)

    async def delete_session(self, token_hash: str) -> bool:
        return await self.db.delete_session(token_hash)

    async def delete_expired_sessions(self) -> int:
        return await self.db.delete_expired_sessions()

    # Schedule methods
    async def save_schedule(self, schedule: Schedule):
        await self.db.save_schedule(schedule)

    async def get_schedule(self, schedule_id: str) -> Schedule | None:
        return await self.db.get_schedule(schedule_id)

    async def list_schedules(self, profile_id: str | None = None) -> list[Schedule]:
        return await self.db.list_schedules(profile_id)

    async def delete_schedule(self, schedule_id: str) -> bool:
        return await self.db.delete_schedule(schedule_id)

    async def log_schedule_run(self, run: ScheduleRun) -> ScheduleRun:
        return await self.db.log_schedule_run(run)

    async def list_schedule_runs(self, schedule_id: str, limit: int = 20) -> list[ScheduleRun]:
        return await self.db.list_schedule_runs(schedule_id, limit)

    # Lease methods
    async def acquire_lease(
        self, profile_id: str, holder: str, ttl_seconds: int, include_deleted: bool = False
    ) -> bool:
        return await self.db.acquire_lease(profile_id, holder, ttl_seconds, include_deleted)

    async def renew_lease(self, profile_ids: list[str], holder: str, ttl_seconds: int) -> int:
        return await self.db.renew_lease(profile_ids, holder, ttl_seconds)

    async def release_lease(self, profile_id: str, holder: str) -> bool:
        return await self.db.release_lease(profile_id, holder)

    async def force_release_lease(self, profile_id: str) -> str | None:
        return await self.db.force_release_lease(profile_id)

    async def get_lease(self, profile_id: str) -> tuple[str | None, str | None] | None:
        return await self.db.get_lease(profile_id)

    async def get_lease_holders(self) -> list[dict]:
        return await self.db.get_lease_holders()

    async def acquire_recovery_lock(self, holder: str, ttl_seconds: int) -> bool:
        return await self.db.acquire_recovery_lock(holder, ttl_seconds)

    async def release_recovery_lock(self, holder: str) -> None:
        await self.db.release_recovery_lock(holder)

    async def close(self):
        """Close the database."""
        await self.db.close()
