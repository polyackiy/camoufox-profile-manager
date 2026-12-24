"""API models for profile endpoints."""

from dataclasses import asdict
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from camoufox_pm.core.models import (
    BrowserExitMeasurement,
    Profile,
    ProfileStatus,
    ProfileTags,
    ProxyCheckRecord,
)
from camoufox_pm.core.proxy_check import Level, ProxyCheckResult


class ProfileCreateRequest(BaseModel):
    """Request body for creating a profile."""

    name: str = Field(..., min_length=1, max_length=255, description="Profile name")
    group: str | None = Field(None, description="Profile group ID")
    browser_settings: dict[str, Any] | None = Field(
        None, description="Browser settings (os, screen, languages, etc.)"
    )
    proxy_config: dict[str, Any] | None = Field(None, description="Proxy configuration")
    notes: str | None = Field(None, max_length=1000, description="Notes")
    tags: ProfileTags = Field(default_factory=list)
    generate_fingerprint: bool = Field(True, description="Generate a fingerprint")
    fingerprint_preset: str | None = Field(
        None,
        description=(
            "Pin the profile to a captured real device, using an id from "
            "GET /api/v1/fingerprints/presets. Omit to generate a fingerprint instead."
        ),
    )

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "name": "Facebook Profile 1",
                "group": "social_media_group_id",
                "browser_settings": {
                    "os": "windows",
                    "screen": "1920x1080",
                    "languages": ["en-US", "en"],
                },
                "proxy_config": {
                    "type": "http",
                    "server": "proxy.example.com:8080",
                    "username": "user",
                    "password": "pass",
                },
                "notes": "Profile for Facebook",
                "generate_fingerprint": True,
            }
        }
    )


class ProfileUpdateRequest(BaseModel):
    """Request body for updating a profile."""

    name: str | None = Field(None, min_length=1, max_length=255)
    group: str | None = Field(None)
    status: ProfileStatus | None = Field(None)
    browser_settings: dict[str, Any] | None = Field(None)
    proxy_config: dict[str, Any] | None = Field(None)
    notes: str | None = Field(None, max_length=1000)
    tags: ProfileTags | None = None
    row_version: int | None = Field(
        None,
        description=(
            "The row_version this edit was based on, as returned when the profile "
            "was read. Sent back here, a save that another client landed in the "
            "meantime is refused with 409 instead of overwriting it. Omitted, the "
            "server guards only against two requests overlapping, which cannot "
            "catch an edit made against a form loaded minutes ago."
        ),
    )

    # The legacy flattened form of browser_settings. Kept for 0.1.x clients;
    # removed in 1.0. Send the same keys inside browser_settings instead.
    browser_os: str | None = Field(
        None, description="Operating system (windows, macos, linux)", deprecated=True
    )
    browser_screen: str | None = Field(
        None, description="Screen resolution (1920x1080)", deprecated=True
    )
    browser_user_agent: str | None = Field(None, description="User-Agent string", deprecated=True)
    browser_languages: list[str] | None = Field(
        None, description="Browser languages", deprecated=True
    )
    browser_timezone: str | None = Field(None, description="Timezone", deprecated=True)
    browser_locale: str | None = Field(None, description="Locale (en_US, ru_RU)", deprecated=True)
    browser_webrtc_mode: str | None = Field(
        None, description="WebRTC mode (forward, replace, real, none)", deprecated=True
    )
    browser_canvas_noise: bool | None = Field(None, description="Canvas noise", deprecated=True)
    browser_stable_canvas: bool | None = Field(
        None,
        description=(
            "Keep the canvas reproducible across launches. Costs cross-site "
            "unlinkability: the canvas becomes identical on every site."
        ),
        deprecated=True,
    )
    browser_webgl_noise: bool | None = Field(None, description="WebGL noise", deprecated=True)
    browser_audio_noise: bool | None = Field(None, description="Audio noise", deprecated=True)
    browser_hardware_concurrency: int | None = Field(
        None, ge=1, le=32, description="CPU cores", deprecated=True
    )
    browser_device_memory: int | None = Field(
        None, ge=1, le=128, description="Device memory (GB)", deprecated=True
    )
    browser_max_touch_points: int | None = Field(
        None, ge=0, le=10, description="Max touch points", deprecated=True
    )
    browser_window_width: int | None = Field(
        None, ge=800, le=3840, description="Browser window width", deprecated=True
    )
    browser_window_height: int | None = Field(
        None, ge=600, le=2160, description="Browser window height", deprecated=True
    )

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "status": "inactive",
                "notes": "Updated notes",
                "browser_settings": {
                    "os": "windows",
                    "screen": "1920x1080",
                    "webrtc_mode": "replace",
                    "canvas_noise": True,
                    "webgl_noise": True,
                },
            }
        }
    )


class BrowserExitResponse(BrowserExitMeasurement):
    previous_proxy: bool


class ProfileResponse(BaseModel):
    """Profile data returned by the API."""

    id: str
    name: str
    permissions: dict[str, bool] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    group: str | None
    status: ProfileStatus
    browser_settings: dict[str, Any]
    proxy_config: dict[str, Any] | None
    storage_path: str | None
    notes: str | None
    created_at: datetime
    updated_at: datetime
    last_used: datetime | None
    deleted_at: datetime | None = None
    # A short description of the pinned machine, not the stored config itself:
    # that is ~40 properties and tens of kilobytes, which nothing here needs.
    fingerprint: dict[str, Any] | None = Field(
        None,
        description=(
            "Summary of the pinned machine, null until the first launch. Its values "
            "come from Camoufox and may gain keys as Camoufox changes; not frozen "
            "by the API contract."
        ),
    )
    proxy_check: ProxyCheckRecord | None = Field(
        None,
        description=(
            "The last answer this profile's proxy gave, or null if it has not been "
            "checked since the proxy was last changed. Only a check writes it."
        ),
    )
    last_browser_exit: BrowserExitResponse | None = Field(
        None,
        description="Exit IP measured during the last successful launch with an IP measurement.",
    )
    row_version: int = Field(
        0,
        description=(
            "Bumped by every save. Send it back in a later update to have a "
            "concurrent save refused rather than silently overwritten."
        ),
    )

    model_config = ConfigDict(from_attributes=True)

    @classmethod
    def from_profile(cls, profile: "Profile") -> "ProfileResponse":
        """Build the API view of a profile."""
        from camoufox_pm.api.access import is_admin, profile_permissions
        from camoufox_pm.core import fingerprint_store
        from camoufox_pm.core.browser_install import custom_browser_version

        browser_settings = profile.browser_settings.model_dump()
        selected_major: int | None | Literal["managed"] = "managed"
        path = profile.browser_settings.executable_path
        if not is_admin():
            browser_settings.pop("executable_path", None)
        if path is not None:
            try:
                version = custom_browser_version(path)
                browser_settings["executable_version"] = version
                selected_major = int(version.split(".", 1)[0])
            except ValueError:
                # The build may have moved. Keep the profile readable for repair.
                browser_settings["executable_version"] = None
                selected_major = None
        proxy_config = profile.proxy.model_dump() if profile.proxy else None
        if not is_admin() and proxy_config:
            proxy_config = {
                key: value
                for key, value in proxy_config.items()
                if key not in {"username", "password", "ip_change_url"}
            }
            # Legacy proxy servers can contain URL userinfo as well.
            if "@" in proxy_config.get("server", ""):
                proxy_config["server"] = proxy_config["server"].rsplit("@", 1)[1]
        measurement = profile.last_browser_exit
        last_browser_exit = (
            BrowserExitResponse(
                ip=measurement.ip,
                measured_at=measurement.measured_at,
                previous_proxy=measurement.proxy_revision != profile.proxy_revision,
            )
            if measurement
            else None
        )
        return cls(
            id=profile.id,
            name=profile.name,
            permissions=profile_permissions(profile.id),
            group=profile.group,
            tags=profile.tags,
            status=profile.status,
            browser_settings=browser_settings,
            proxy_config=proxy_config,
            storage_path=profile.storage_path if is_admin() else None,
            notes=profile.notes,
            created_at=profile.created_at,
            updated_at=profile.updated_at,
            last_used=profile.last_used,
            deleted_at=profile.deleted_at,
            fingerprint=fingerprint_store.summarize(
                profile.fingerprint,
                profile.browser_settings.os if profile.browser_settings else None,
                selected_major=selected_major,
            ),
            proxy_check=(
                profile.proxy_check
                if is_admin() or profile.proxy_check is None
                else profile.proxy_check.model_copy(
                    update={
                        "error": "The proxy check failed." if profile.proxy_check.error else None,
                        "findings": [],
                    }
                )
            ),
            last_browser_exit=last_browser_exit,
            row_version=profile.row_version,
        )


class ProfileListResponse(BaseModel):
    """Paginated list of profiles."""

    profiles: list[ProfileResponse]
    total: int
    page: int
    per_page: int
    has_next: bool
    has_prev: bool


class ProfileStatsResponse(BaseModel):
    """Usage statistics for a profile."""

    profile_id: str
    total_sessions: int
    total_duration_minutes: int
    last_session: datetime | None
    success_rate: float
    actions: list[dict[str, Any]] = Field(
        ..., description="Recent usage log entries; shape not covered by the API contract"
    )


class ProfileCloneRequest(BaseModel):
    """Request body for cloning a profile."""

    new_name: str = Field(..., min_length=1, max_length=255)
    regenerate_fingerprint: bool = Field(True, description="Generate a new fingerprint")

    model_config = ConfigDict(
        json_schema_extra={
            "example": {"new_name": "Facebook Profile 1 (copy)", "regenerate_fingerprint": True}
        }
    )


class ProfileLaunchRequest(BaseModel):
    """Request body for launching a browser with a profile."""

    headless: bool = Field(False, description="Launch in headless mode")
    window_size: str | None = Field(None, description="Window size (1920x1080)")
    additional_options: dict[str, Any] | None = Field(
        None, description="Additional Camoufox options"
    )

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "headless": False,
                "window_size": "1920x1080",
                "additional_options": {"geoip": True, "humanize": True},
            }
        }
    )


class ProfileLaunchResponse(BaseModel):
    """Response returned when a browser is launched."""

    profile_id: str
    browser_session_id: str = Field(
        ...,
        description=(
            "A random value that never identified anything; no endpoint accepts it. "
            "Use profile_id to address the running browser."
        ),
        deprecated=True,
    )
    status: str = Field(..., description="launched or already_running")
    message: str
    process_id: int | None = Field(None, description="SDK driver/browser OS process id, if known")
    camoufox_options: dict[str, Any] = Field(
        ...,
        description="Launch internals passed to Camoufox; shape not covered by the API contract",
    )


class BrowserCloseResponse(BaseModel):
    """Response returned when a browser is asked to close."""

    status: str = Field(..., description="closed or not_running")
    profile_id: str
    message: str


class ActiveBrowserInfo(BaseModel):
    """One running browser."""

    profile_id: str
    process_id: int | None
    started_at: datetime


class ActiveBrowsersResponse(BaseModel):
    """The browsers currently running."""

    active_browsers: list[ActiveBrowserInfo]
    count: int


class BrowsersCloseAllResponse(BaseModel):
    """Response returned when every browser is asked to close."""

    status: str
    closed_count: int
    errors: list[str]
    message: str


class ProxyCheckRequest(BaseModel):
    """Request body for checking a proxy that is not saved yet."""

    proxy_config: dict[str, Any] | None = Field(
        None, description="Proxy to check. Omit to check the direct connection."
    )
    browser_settings: dict[str, Any] | None = Field(
        None, description="Settings to compare against the exit address"
    )

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "proxy_config": {"type": "http", "server": "proxy.example.com:8080"},
                "browser_settings": {"timezone": "Europe/Berlin"},
            }
        }
    )


class ReconcileOsRequest(BaseModel):
    """Which of the two things a profile says about its OS should win."""

    keep_machine: bool = Field(
        ...,
        description=(
            "True: put the OS setting back to what the pinned machine reports, changing "
            "no fingerprint. False: pin a new machine for the OS setting instead — new "
            "screen, GPU, cores, fonts and noise seeds."
        ),
    )

    model_config = ConfigDict(json_schema_extra={"example": {"keep_machine": True}})


class ClearGeographyRequest(BaseModel):
    """Profiles whose stored timezone and coordinates should follow the proxy again."""

    # min_length on the items too: a client building ids from empty form state
    # otherwise gets a cheerful 200 reporting "" as not_found.
    profile_ids: list[Annotated[str, StringConstraints(min_length=1)]] = Field(
        ..., min_length=1, description="Profile IDs to clear"
    )

    model_config = ConfigDict(json_schema_extra={"example": {"profile_ids": ["a1b2c3d4"]}})


class ClearGeographyResponse(BaseModel):
    """What the request did to each profile it named."""

    cleared: list[str] = Field(..., description="Had a timezone or coordinates; both are now unset")
    unchanged: list[str] = Field(..., description="Already followed the proxy")
    not_found: list[str] = Field(..., description="No such profile")


class ProxyLocationResponse(BaseModel):
    """Where a proxy actually comes out."""

    ip: str
    country: str | None = None
    timezone: str | None = None
    latitude: float | None = None
    longitude: float | None = None


class ProxyFindingResponse(BaseModel):
    """One thing worth telling the user about this proxy and this profile."""

    level: Level = Field(..., description="error, warning or info")
    field: str = Field(..., description="The setting the finding is about")
    message: str


class ProxyCheckResponse(BaseModel):
    """The result of reaching the internet through a proxy and comparing it."""

    reachable: bool
    error: str | None = None
    latency_ms: int | None = None
    location: ProxyLocationResponse | None = None
    findings: list[ProxyFindingResponse] = Field(default_factory=list)
    checked_at: datetime | None = Field(
        None,
        description=(
            "When this answer was recorded on the profile. Null for a check of a "
            "proxy that is not saved yet, which is recorded nowhere."
        ),
    )

    @classmethod
    def from_result(
        cls, result: ProxyCheckResult, checked_at: datetime | None = None
    ) -> "ProxyCheckResponse":
        return cls(
            checked_at=checked_at,
            reachable=result.reachable,
            error=result.error,
            latency_ms=result.latency_ms,
            location=(
                ProxyLocationResponse(**asdict(result.location)) if result.location else None
            ),
            findings=[ProxyFindingResponse(**asdict(f)) for f in result.findings],
        )


class TagTarget(BaseModel):
    id: str = Field(min_length=1, max_length=255)
    row_version: int = Field(ge=0)


class BulkTagsRequest(BaseModel):
    profiles: list[TagTarget] = Field(min_length=1, max_length=1000)
    add: ProfileTags = Field(default_factory=list)
    remove: ProfileTags = Field(default_factory=list)


class TagSkipped(BaseModel):
    id: str
    reason: str


class BulkTagsResponse(BaseModel):
    updated: list[ProfileResponse]
    skipped: list[TagSkipped]
