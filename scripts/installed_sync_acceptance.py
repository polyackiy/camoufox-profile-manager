#!/usr/bin/env python3
"""Native CI only: two installed desktop processes, real UI and encrypted handoff.

Never imports manager code into either process. Only the synthetic relay runs in
this harness. Trust provisioning modifies disposable installed copies, never dist.
No secret-bearing traces, screenshots, request bodies or desktop logs are uploaded.
"""

import argparse
import contextlib
import contextvars
import datetime
import hashlib
import http.server
import ipaddress
import json
import os
import platform
import re
import secrets
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import psutil
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi.exception_handlers import http_exception_handler
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import expect, sync_playwright
from pydantic import SecretStr
from scripts.installed_backup_preparation import prepare_profile_backup as _prepare_profile_backup
from starlette.exceptions import HTTPException as StarletteHTTPException

from camoufox_pm.core.operation_diagnostics import operation_diagnostic, validated_diagnostic
from camoufox_pm.sync import relay as relay_module
from camoufox_pm.sync.relay import create_relay_app

ROOT = Path(__file__).resolve().parents[1]
NAME = "Installed sync acceptance"
# Valid route identifier, deliberately absent in the disposable acceptance data.
DIAGNOSTIC_PROFILE_ID = "diag0000"
_PROCESSES: list[subprocess.Popen] = []


class InstalledAPIError(RuntimeError):
    def __init__(self, status, category="unclassified", diagnostic=None):
        self.status = status
        self.category = category
        self.diagnostic = validated_diagnostic(diagnostic, area="sync")
        super().__init__("Installed API rejected the operation")


class InstalledTransportError(RuntimeError):
    def __init__(self, error, *, read_only, process):
        # Match only the library-generated first line, never retained call logs,
        # request headers/URLs, arbitrary response bodies or the original error.
        first = error.message.split("\n", 1)[0]
        self.category = (
            "connection_reset"
            if first
            in {
                "APIRequestContext.fetch: socket hang up",
                "APIRequestContext.fetch: read ECONNRESET",
                "APIRequestContext.fetch: write ECONNRESET",
            }
            else "request_failed"
        )
        self.read_only = read_only
        self.manager_running = process.poll() is None
        super().__init__("Installed API transport failed")


def transport_diagnostic(error):
    if (
        type(error) is not InstalledTransportError
        or type(error.category) is not str
        or error.category not in {"connection_reset", "request_failed"}
        or type(error.read_only) is not bool
        or type(error.manager_running) is not bool
    ):
        return None
    return {
        "category": error.category,
        "read_only": error.read_only,
        "manager_running": error.manager_running,
    }


def installed_api_error(response):
    # Compare locally with fixed public API messages; never retain/export the
    # response body, arbitrary error text, profile identifiers or request data.
    categories = {
        "Another synchronization ceremony is in progress": "admission_busy",
        "Synchronization operation failed; inspect its state and retry": "runtime_failed",
        "Synchronization ceremony failed; check setup and unlock credentials": "ceremony_failed",
        "Synchronization runtime is unavailable": "runtime_unavailable",
    }
    category = "unclassified"
    diagnostic = None
    try:
        payload = response.json()
        detail = payload.get("detail")
        if isinstance(detail, str):
            category = categories.get(detail, category)
            if (
                category == "unclassified"
                and response.status == 409
                and re.fullmatch(
                    r"Profile [A-Za-z0-9_-]{1,64} is leased by another holder"
                    r"(?: \([A-Za-z0-9_.:-]{1,512}\))?",
                    detail,
                )
            ):
                category = "profile_busy"
        if category == "runtime_failed" and response.status == 409:
            details = payload.get("error", {}).get("details")
            if isinstance(details, list) and len(details) == 1 and isinstance(details[0], dict):
                diagnostic = details[0].get("diagnostic")
    except (ValueError, AttributeError, TypeError):
        pass
    return InstalledAPIError(response.status, category, diagnostic)


def record_relay_refusals(app, report):
    """Observe only fixed HTTP409 coordinates in the synthetic CI relay."""
    evidence = report.setdefault("relay_refusals", [])

    async def refusal(request, error):
        if error.status_code == 409:
            diagnostic = operation_diagnostic(error, area="sync", stage="execute")
            if diagnostic.site == "sync.relay":
                evidence.append(
                    {
                        "status": 409,
                        "diagnostic": diagnostic.model_dump(mode="json", exclude_none=True),
                    }
                )
                del evidence[:-8]
        # Preserve the original public status/body/headers; no new relay API.
        return await http_exception_handler(request, error)

    app.add_exception_handler(StarletteHTTPException, refusal)


def record_ambiguous_browser_checks(report, *, native_control=None):
    """Post-refusal CI observation only; no PID/command/path exports or signals."""
    from camoufox_pm.sync import quiescence

    evidence = report.setdefault("browser_process_checks", [])
    try:
        known_engines = {}
        if native_control is not None:
            known_engines["native_control"] = os.path.normcase(os.path.realpath(native_control))
            if os.environ.get("ProgramFiles"):
                known_engines["system_browser"] = os.path.normcase(
                    os.path.realpath(
                        Path(os.environ["ProgramFiles"]) / "Mozilla Firefox" / "firefox.exe"
                    )
                )
            try:
                from camoufox.multiversion import get_active_path
                from camoufox.pkgman import launch_path

                active = get_active_path()
                if active is not None:
                    known_engines["paired_browser"] = os.path.normcase(
                        os.path.realpath(launch_path(active))
                    )
            except Exception:
                pass
        managers = []
        for owned in _PROCESSES:
            if owned.poll() is None:
                try:
                    managers.append(psutil.Process(owned.pid))
                except psutil.NoSuchProcess:
                    continue
        incomplete = False
        for process in psutil.process_iter():
            if len(evidence) >= 8:
                break
            try:
                if process.name().lower() not in quiescence._BROWSER_NAMES:
                    continue
                try:
                    quiescence._process_profile(process)
                    continue
                except quiescence.QuiescenceError:
                    pass
            except psutil.NoSuchProcess:
                continue
            except Exception:
                incomplete = True
                continue

            # Commit the observation before any more process reads can race exit.
            candidate = {"result": "ambiguous"}
            evidence.append(candidate)
            try:
                if native_control is not None:
                    try:
                        executable = os.path.normcase(os.path.realpath(process.exe()))
                        candidate["engine"] = next(
                            (
                                name
                                for name, expected in known_engines.items()
                                if executable == expected
                            ),
                            "other",
                        )
                    except Exception:
                        candidate["engine"] = "inspection_unavailable"
                command = process.cmdline()
                parents = process.parents()
                candidate.update(
                    {
                        "ancestry": "managed"
                        if any(p in managers for p in parents)
                        else "outside_current_ancestry",
                        "content_child": "-contentproc" in command,
                        "background_task": any(
                            arg.lower() in {"-backgroundtask", "--backgroundtask"}
                            for arg in command
                        ),
                        "browser_parent": bool(
                            parents and parents[0].name().lower() in quiescence._BROWSER_NAMES
                        ),
                        "state": "zombie" if process.status() == psutil.STATUS_ZOMBIE else "other",
                    }
                )
            except psutil.NoSuchProcess:
                candidate["details"] = "process_exited"
            except Exception:
                candidate["details"] = "inspection_unavailable"
        if incomplete and len(evidence) < 8:
            evidence.append({"result": "inspection_unavailable"})
        if not evidence:
            evidence.append({"result": "not_observed"})
    except Exception:
        # Private inspection errors must not replace the original API failure.
        if len(evidence) < 8:
            evidence.append({"result": "inspection_unavailable"})


@contextlib.contextmanager
def observe_relay_storage(report):
    """Bounded observations of this harness's disposable relay; never authority."""
    evidence = report.setdefault("relay_storage_checks", [])
    events = report.setdefault("relay_storage_events", [])
    opened_length = relay_module._opened_length
    restart = relay_module._restart_lost_prefix
    private_stream = relay_module._private_stream
    recovering = contextvars.ContextVar("relay_storage_recovering", default=False)
    history = {}
    previous_event_path = None

    def record(code):
        evidence.append(code)
        del evidence[:-8]

    def readable_prefix(path, expected):
        # Read only on an observed anomaly. No repair, seek fallback or new ACK.
        # The original helper retains private-path/ACL/regular/single-link checks.
        if expected > 32 * 1024 * 1024:
            return "incomplete"
        deadline = time.monotonic() + 2
        try:
            with private_stream(path, "rb") as source:
                received = 0
                while received < expected:
                    if time.monotonic() >= deadline:
                        return "incomplete"
                    part = source.read(min(1024 * 1024, expected - received))
                    if not part:
                        return "short"
                    received += len(part)
            return "preserved"
        except Exception:
            return "unavailable"

    def transition(path, before, after, phase, access):
        nonlocal previous_event_path
        if before is None or len(events) >= 16:
            return
        if after is None:
            change = "missing"
        elif (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            change = "replaced"
        elif after.st_size < before.st_size:
            change = "shorter"
        else:
            return
        events.append(
            {
                "phase": phase,
                "access": access,
                "change": change,
                "readable_prefix": readable_prefix(path, before.st_size),
                "same_pending": previous_event_path == path,
            }
        )
        previous_event_path = path

    @contextlib.contextmanager
    def stream(path, mode):
        if not path.name.startswith(".pending-"):
            with private_stream(path, mode) as current:
                yield current
            return
        access = "restart" if recovering.get() else ("write" if mode == "r+b" else "read")
        before = None
        try:
            with private_stream(path, mode) as current:
                try:
                    before = os.fstat(current.fileno())
                except OSError:
                    pass
                transition(path, history.get(path), before, "open", access)
                yield current
        finally:
            try:
                after = path.lstat()
            except OSError:
                after = None
            transition(path, before, after, "close", access)
            if len(history) >= 64 and path not in history:
                history.pop(next(iter(history)))
            history[path] = after

    def length(current):
        actual = opened_length(current)
        metadata = os.fstat(current.fileno()).st_size
        if metadata < actual:
            record("metadata_shorter_than_eof")
        elif metadata > actual:
            record("metadata_longer_than_eof")
        return actual

    def recover(path, confirmed):
        token = recovering.set(True)
        try:
            changed = restart(path, confirmed)
        finally:
            recovering.reset(token)
        if changed:
            record("uncommitted_prefix_restarted")
        return changed

    relay_module._opened_length = length
    relay_module._restart_lost_prefix = recover
    relay_module._private_stream = stream
    try:
        yield
    finally:
        relay_module._opened_length = opened_length
        relay_module._restart_lost_prefix = restart
        relay_module._private_stream = private_stream


def tls_fixture(directory):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Ephemeral native CI relay")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    certificate, private = directory / "relay.pem", directory / "relay.key"
    certificate.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    private.chmod(0o600)
    return certificate, private


def desktop_package():
    """Identify the exact output from this job, without exporting a local path."""
    machine = platform.machine()
    arch = {"AMD64": "x86_64", "aarch64": "arm64"}.get(machine, machine)
    if arch not in {"x86_64", "arm64"}:
        raise RuntimeError("Unsupported package architecture")
    filename = {
        "darwin": f"camoufox-pm-macos-{arch}.dmg",
        "win32": f"camoufox-pm-windows-{arch}-setup.exe",
        "linux": f"camoufox-pm-linux-{arch}.tar.gz",
    }[sys.platform]
    artifact = ROOT / "dist" / filename
    checksum = artifact.with_name(filename + ".sha256")
    if any(path.is_symlink() or not path.is_file() for path in (artifact, checksum)):
        raise RuntimeError("Missing or linked desktop package or checksum")
    with artifact.open("rb") as source:
        size = os.fstat(source.fileno()).st_size
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    if not size or checksum.read_text(encoding="ascii") != f"{digest}  {filename}\n":
        raise RuntimeError("Desktop package checksum mismatch")
    return artifact, {"architecture": arch, "sha256": digest, "bytes": size}


def install_copy(destination, *, expected_package=None):
    artifact, identity = desktop_package()
    if expected_package is not None and identity != expected_package:
        raise RuntimeError("Desktop package changed during acceptance")
    destination.mkdir()
    if sys.platform == "darwin":
        mount = destination / "mount"
        subprocess.run(
            ["hdiutil", "attach", str(artifact), "-nobrowse", "-mountpoint", str(mount)],
            check=True,
            capture_output=True,
        )
        try:
            subprocess.run(
                [
                    "ditto",
                    str(mount / "Camoufox Profile Manager.app"),
                    str(destination / "Manager.app"),
                ],
                check=True,
            )
        finally:
            subprocess.run(["hdiutil", "detach", str(mount)], check=True, capture_output=True)
        return destination / "Manager.app" / "Contents" / "MacOS" / "camoufox-pm"
    if sys.platform == "win32":
        subprocess.run([str(artifact), "/S", f"/D={destination}"], check=True, timeout=180)
        return destination / "camoufox-pm.exe"
    # This is the artifact built in this job, not user-supplied profile input.
    with tarfile.open(artifact) as package:
        package.extractall(destination, filter="data")
    return destination / "camoufox-pm" / "camoufox-pm"


def provision_test_trust(installation, certificate):
    stores = {
        path.resolve() for path in installation.rglob("cacert.pem") if path.parent.name == "certifi"
    }
    if not stores or any(not path.is_relative_to(installation.resolve()) for path in stores):
        raise RuntimeError("Installed TLS trust store could not be safely located")
    for path in stores:
        with path.open("ab") as stream:
            stream.write(b"\n" + certificate.read_bytes())
    if sys.platform == "darwin":
        subprocess.run(
            ["codesign", "--force", "--deep", "--sign", "-", str(installation / "Manager.app")],
            check=True,
            capture_output=True,
        )


def terminate_tree(process):
    if process.poll() is not None:
        return
    with contextlib.suppress(psutil.NoSuchProcess):
        parent = psutil.Process(process.pid)
        children = parent.children(recursive=True)
        for item in [*reversed(children), parent]:
            with contextlib.suppress(psutil.NoSuchProcess):
                item.terminate()
        _, alive = psutil.wait_procs([*children, parent], timeout=10)
        for item in alive:
            with contextlib.suppress(psutil.NoSuchProcess):
                item.kill()


def wait_for(check, seconds=90):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.2)
    raise RuntimeError("Installed acceptance condition timed out")


def wait_for_external_firefox(native_control):
    """Wait for the hosted Windows image's unrelated Firefox task, before any click."""

    def idle():
        sample = {}
        record_ambiguous_browser_checks(sample, native_control=native_control)
        return not any(
            row.get("result") == "ambiguous"
            and row.get("engine") == "system_browser"
            and row.get("background_task") is True
            and row.get("ancestry") == "outside_current_ancestry"
            for row in sample["browser_process_checks"]
        )

    if not idle():
        print("Installed acceptance: waiting for system Firefox background task", flush=True)
        wait_for(idle, seconds=30)


def cleanup_native_slots(work):
    """Delete only UUID slots recorded by these disposable installations."""
    from camoufox_pm.sync.control import ControlStore

    if sys.platform == "darwin" and os.environ.get("CPM_CI_ISOLATED_KEYCHAIN") == "1":
        # The parent owns this dedicated keychain and deletes it as a whole after
        # every installed process has exited. No cross-executable secret access.
        return
    slots = set()
    for name in ("owner", "recipient"):
        directory = work / name / "data" / "sync-control"
        if not directory.is_dir():
            continue
        control = ControlStore(directory)
        record = control.get("installation")
        if record and record.payload.get("vault_kind") == "native":
            state = record.payload
            owner_id = state["root"]["owner_id"]
            slots.add((owner_id, state["device_id"]))
            if state.get("authority", True):
                slots.add((owner_id, owner_id))
        draft = control.get("ceremony/pairing")
        if draft and draft.payload.get("vault_kind") == "native":
            state = draft.payload
            slots.add((state["root"]["owner_id"], state["request"]["device"]["device_id"]))
    with contextlib.ExitStack() as cleanup:
        for owner_id, slot in slots:
            cleanup.callback(delete_native_slot, owner_id, slot)
    print("Installed acceptance: disposable native credential slots removed", flush=True)


def delete_native_slot(owner_id, slot):
    from camoufox_pm.sync.vault import OSVault

    OSVault(owner_id).delete(slot)


def verified_build_pair(device):
    """Compare the installed runtime with the build inputs, never emit raw API fields."""
    from camoufox.browser_pin import load_pin

    from camoufox_pm import __version__

    pin = load_pin()
    if pin is None:
        raise RuntimeError("Missing paired browser build")
    manager = device.call("/system/info")["data"]
    browser = device.call("/system/browser")["data"]
    if (
        manager["version"] != __version__
        or browser["version"] != pin.spec
        or browser["state"] != "ready"
        or browser["installed"] is not True
        or browser.get("executable_path") is not None
    ):
        raise RuntimeError("Installed manager or browser does not match the acceptance build")
    return {"manager_version": __version__, "browser_version": pin.spec}


class Device:
    def __init__(
        self,
        work,
        browser,
        certificate,
        vault_kind="encrypted_file",
        *,
        native_control=None,
        startup_dir=None,
        expected_package=None,
    ):
        self.work = work
        self.startup_dir = startup_dir if startup_dir is not None else work
        self.browser = browser
        self.native_control = native_control
        self.vault_kind = vault_kind
        self.password = secrets.token_urlsafe(24)
        work.mkdir(mode=0o700)
        install = work / "installed"
        executable = install_copy(install, expected_package=expected_package)
        provision_test_trust(install, certificate)
        data = work / "data"
        data.mkdir(mode=0o700)
        environment = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("CPM_") and k not in {"PYTHONPATH", "PYTHONHOME"}
        }
        environment.update(CPM_DB_PATH=str(data / "profiles.db"), PYTHONIOENCODING="utf-8")
        self.executable = executable
        self.environment = environment
        self.start()
        self.call(
            "/access/users",
            {"username": "ci-admin", "password": self.password, "role": "administrator"},
        )
        self.login()

    def start(self):
        self.process = subprocess.Popen(
            [str(self.executable)],
            cwd=self.startup_dir,
            env=self.environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        _PROCESSES.append(self.process)
        self.context = self.browser.new_context()
        self.page = self.context.new_page()
        self.page.set_default_timeout(120000)

        def address():
            if self.process.poll() is not None:
                raise RuntimeError("Installed desktop exited before startup")
            if sys.platform == "darwin":
                # uvicorn omits the URL log when desktop supplies its socket.
                # lsof can inspect this same-user process without root on macOS.
                output = subprocess.run(
                    [
                        "lsof",
                        "-nP",
                        "-a",
                        "-p",
                        str(self.process.pid),
                        "-iTCP",
                        "-sTCP:LISTEN",
                        "-Fn",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=5,
                ).stdout
                ports = re.findall(r"^n127\.0\.0\.1:(\d+)$", output, re.MULTILINE)
            else:
                ports = [
                    str(item.laddr.port)
                    for item in psutil.Process(self.process.pid).net_connections(kind="tcp")
                    if item.status == psutil.CONN_LISTEN and item.laddr.ip == "127.0.0.1"
                ]
            for port in ports:
                candidate = "http://127.0.0.1:" + port
                try:
                    response = self.context.request.get(
                        candidate + "/api/v1/auth/session", timeout=1000
                    )
                    if response.ok and "user_auth_enabled" in response.json():
                        return candidate
                except Exception:
                    pass
            return None

        self.origin = wait_for(address)

    def login(self):
        self.call("/auth/login", {"username": "ci-admin", "password": self.password})
        self.page.goto(self.origin + "/")

    def restart(self):
        before = self.call("/sync/status")
        self.close()
        self.start()
        self.login()
        verified_build_pair(self)
        after = self.call("/sync/status")
        assert after == before, "Enrollment changed across installed-manager restart"

    def check_unavailable_linux_vault(self):
        if self.vault_kind != "native" or sys.platform != "linux":
            return
        print("Installed acceptance: unavailable Secret Service blocks key access", flush=True)
        original = self.environment
        self.environment = {
            **original,
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=" + str(self.work / "missing-bus"),
        }
        try:
            self.restart()
            # Stop bundled-UI refreshes before probing the deliberate failure.
            self.page.goto("about:blank")
            self.call("/sync/status")
            response = self.context.request.post(
                self.origin + "/api/v1/sync/recovery-package",
                data={},
                headers={"Origin": self.origin},
                timeout=20000,
            )
            assert response.status == 409
            message = "Synchronization ceremony failed; check setup and unlock credentials"
            assert response.json() == {
                "detail": message,
                "error": {"code": "conflict", "message": message, "details": None},
            }
            assert response.headers.get("cache-control") == "no-store"
            assert self.call("/sync/status")["vault_kind"] == "native"
            assert not list((self.work / "data").rglob("keys-*"))
        finally:
            self.environment = original
            self.restart()

    def check_runtime_diagnostic(self):
        """A missing-profile lookup proves diagnostics without changing profiles."""
        # Stop this observer page's refreshes, then settle existing read-only
        # ceremony admission. The invalid POST is issued exactly once.
        self.page.goto("about:blank")
        self.call("/sync/devices")
        before = self.call("/sync/profiles")
        response = self.context.request.post(
            self.origin + f"/api/v1/sync/profiles/{DIAGNOSTIC_PROFILE_ID}/acquire",
            data=self.unlock_body,
            headers={"Origin": self.origin},
            timeout=180000,
        )
        error = installed_api_error(response)
        assert error.status == 409 and error.category == "runtime_failed"
        assert response.headers.get("cache-control") == "no-store"
        assert error.diagnostic is not None
        assert error.diagnostic["stage"] == "execute"
        assert error.diagnostic["category"] == "invalid_state"
        assert error.diagnostic["site"] == "core.profile_operations"
        assert self.call("/sync/profiles") == before
        self.page.goto(self.origin + "/")
        return error.diagnostic

    @property
    def unlock_body(self):
        return {"password": self.password} if self.vault_kind == "encrypted_file" else {}

    def unlock(self, dialog):
        field = dialog.get_by_label("Unlock password", exact=True)
        if self.vault_kind == "encrypted_file":
            field.fill(self.password)
        else:
            expect(field).to_have_count(0)

    def assert_password_cleared(self, dialog):
        field = dialog.get_by_label("Unlock password", exact=True)
        if self.vault_kind == "encrypted_file":
            expect(field).to_have_value("")
        else:
            expect(field).to_have_count(0)

    def complete_close_upload(self, profile_id):
        if self.vault_kind == "encrypted_file":
            self.action("Resume pending transfer", "Ready for another device")
            return
        # Native keys permit the ordinary background queue to finish without a
        # password or manual retry. Read public state, never invoke handoff here.
        wait_for(
            lambda: any(
                item["local_id"] == profile_id and item["phase"] == "released"
                for item in self.call("/sync/profiles")["profiles"]
            ),
            seconds=180,
        )
        expect(self.panel().get_by_text("Ready for another device", exact=True)).to_be_visible()

    def call(self, path, body=None):
        deadline = time.monotonic() + 10
        while True:
            try:
                response = self.context.request.fetch(
                    self.origin + "/api/v1" + path,
                    method="GET" if body is None else "POST",
                    data=body,
                    headers={"Origin": self.origin},
                    timeout=180000,
                    # Public Playwright transport retry: only ECONNRESET, only
                    # read-only GET, at most two retries. Mutations remain one-shot.
                    max_retries=2 if body is None else 0,
                )
            except PlaywrightError as error:
                raise InstalledTransportError(
                    error, read_only=body is None, process=self.process
                ) from None
            # A bundled-UI status refresh may briefly hold ceremony admission.
            # Retry only this explicit busy response for read-only requests.
            # Never replay mutations or hide a credential/verification failure.
            if (
                body is None
                and response.status == 409
                and time.monotonic() < deadline
                and response.json().get("detail")
                == "Another synchronization ceremony is in progress"
            ):
                time.sleep(0.2)
                continue
            if not response.ok:
                raise installed_api_error(response)
            return response.json()

    def panel(self):
        self.page.goto(self.origin + "/")
        self.page.get_by_role("button", name="Actions for " + NAME, exact=True).click()
        self.page.get_by_role("menuitem", name="Device synchronization", exact=True).click()
        return self.page.get_by_role("dialog", name="Synchronize " + NAME, exact=True)

    @contextlib.contextmanager
    def checked_profile_operation(self):
        if sys.platform == "win32" and getattr(self, "native_control", None):
            wait_for_external_firefox(self.native_control)
        with self.page.expect_response(
            lambda response: (
                response.request.method == "POST" and "/api/v1/sync/profiles/" in response.url
            ),
            timeout=180000,
        ) as operation:
            yield
        response = operation.value
        print(f"Installed acceptance: profile operation HTTP {response.status}", flush=True)
        if not response.ok:
            raise installed_api_error(response)

    def action(self, label, expected, *, enable=False):
        dialog = self.panel()
        self.unlock(dialog)
        if enable:
            dialog.get_by_label("Allow my trusted devices to receive", exact=False).check()
        if label == "Resume pending transfer":
            expect(dialog.get_by_text("Handoff in progress", exact=True)).to_be_visible()
        with self.checked_profile_operation():
            dialog.get_by_role("button", name=label, exact=True).click()
            if label == "Send to another device":
                self.page.get_by_role("dialog").filter(
                    has_text="Send this profile to another device?"
                ).get_by_role("button", name="Send profile", exact=True).click()
        expect(dialog.get_by_text(expected, exact=True)).to_be_visible()

    def close(self):
        with contextlib.suppress(Exception):
            self.call("/browsers/close-all", {})
        self.context.close()
        terminate_tree(self.process)


class Probe(http.server.BaseHTTPRequestHandler):
    reports: dict[str, dict] = {}

    def log_message(self, *_args):
        pass

    def do_GET(self):
        stage = parse_qs(urlsplit(self.path).query).get("stage", [""])[0]
        if stage not in {"first", "second", "return", "restored"}:
            self.send_error(404)
            return
        authenticated = "installed-auth=synthetic" in self.headers.get("Cookie", "")
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        if stage == "first":
            self.send_header(
                "Set-Cookie",
                "installed-auth=synthetic; Path=/; HttpOnly; SameSite=Lax; Max-Age=86400",
            )
        self.end_headers()
        page = """<!doctype html><script>
(async()=>{
const stage=STAGE;
if(stage==='first')localStorage.setItem('continuity','first');
const state=localStorage.getItem('continuity');
if(stage==='second')localStorage.setItem('continuity','second');
const c=document.createElement('canvas');c.width=240;c.height=60;
const x=c.getContext('2d');x.textBaseline='top';x.font='16px Arial';
x.fillStyle='#f60';x.fillRect(0,0,120,25);x.fillStyle='#069';x.fillText('canvas probe',2,18);
const png=c.toDataURL();const hash=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(png)))).map(x=>x.toString(16).padStart(2,'0')).join('');
const gl=document.createElement('canvas').getContext('webgl');const ext=gl.getExtension('WEBGL_debug_renderer_info');
await fetch('/report?stage='+stage,{method:'POST',body:JSON.stringify({state,canvas:hash,identity:{ua:navigator.userAgent,platform:navigator.platform,cores:navigator.hardwareConcurrency,screen:screen.width+'x'+screen.height,gpu:ext?gl.getParameter(ext.UNMASKED_RENDERER_WEBGL):null},httpOnly:!document.cookie.includes('installed-auth'),authenticated:AUTH})});
})().catch(()=>fetch('/report?stage='+STAGE,{method:'POST',body:JSON.stringify({error:true})}));
</script>""".replace("STAGE", json.dumps(stage)).replace(
            "AUTH", json.dumps(authenticated or stage == "first")
        )
        self.wfile.write(page.encode())

    def do_POST(self):
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size < 16384:
            self.send_error(400)
            return
        stage = parse_qs(urlsplit(self.path).query).get("stage", [""])[0]
        value = json.loads(self.rfile.read(size))
        value["authenticated"] = "installed-auth=synthetic" in self.headers.get("Cookie", "")
        self.reports[stage] = value
        self.send_response(204)
        self.end_headers()


def prepare_profile_backup(device, profile_id, report=None):
    return _prepare_profile_backup(
        device, profile_id, report, wait=wait_for, api_error=InstalledAPIError
    )


_MAX_DESCENDANTS = 128


def pin_owned_descendants(manager, driver_pid, evidence):
    """Keep psutil birth identities private across loss of driver ancestry."""
    from camoufox_pm.sync import quiescence

    try:
        driver = psutil.Process(driver_pid)
        if manager.poll() is not None or psutil.Process(manager.pid) not in driver.parents():
            evidence["snapshot"] = "ownership_unconfirmed"
            return []
        children = driver.children(recursive=True)
        if len(children) > _MAX_DESCENDANTS:
            evidence["snapshot"] = "limit_exceeded"
            return []
        browsers = 0
        for child in children:
            try:
                if child.name().lower() in quiescence._BROWSER_NAMES and child.is_running():
                    browsers += 1
            except psutil.NoSuchProcess:
                continue
        evidence.update(
            snapshot="observed" if browsers else "no_browser",
            descendants=len(children),
            browsers=browsers,
        )
        return children
    except Exception:
        evidence["snapshot"] = "inspection_unavailable"
        return []


def check_owned_exit(children, evidence):
    # No grace period or second walk: sample the same identities immediately
    # after Close, even if they have been orphaned or their PIDs were reused.
    if not children:
        evidence["after_close"] = "unverified"
        return
    running = zombies = unavailable = 0
    for child in children:
        try:
            if child.is_running():
                if child.status() == psutil.STATUS_ZOMBIE:
                    zombies += 1
                elif child.is_running():
                    running += 1
        except psutil.ZombieProcess:
            zombies += 1
        except psutil.NoSuchProcess:
            continue
        except Exception:
            unavailable += 1
    evidence.update(
        after_close="unverified" if unavailable else "running" if running else "exited",
        running=running,
        zombies=zombies,
        unavailable=unavailable,
    )


def observe(device, profile_id, site, stage, report=None):
    # Keep the ordinary automatic scheduler enabled. An accepted additive backup
    # finishes and releases admission before a one-shot browser launch; fresh or
    # newly imported profiles would otherwise race the next minute's due scan.
    preparation = {}
    if report is not None:
        report.setdefault("backup_checks", {})[stage] = preparation
    prepare_profile_backup(device, profile_id, preparation)
    launched = device.call(
        f"/profiles/{profile_id}/launch",
        {
            "headless": True,
            "additional_options": {
                "geoip": "8.8.8.8",
                "args": ["-new-tab", site + "/account?stage=" + stage],
            },
        },
    )
    evidence = {}
    children = []
    try:
        # Prove real packaged SDK wiring, not merely stand-in resolver shapes.
        # This identity stays private; successful acceptance implies resolution.
        assert type(launched.get("process_id")) is int and launched["process_id"] > 0
        result = wait_for(lambda: Probe.reports.get(stage), seconds=120)
        assert not result.get("error") and result["httpOnly"] and result["authenticated"]
        if report is not None:
            report.setdefault("owned_process_checks", {})[stage] = evidence
            children = pin_owned_descendants(device.process, launched["process_id"], evidence)
    finally:
        try:
            device.call("/browsers/close-all", {})
        finally:
            if evidence:
                check_owned_exit(children, evidence)
        if report is not None and getattr(device, "native_control", None) is not None:
            observed = {}
            record_ambiguous_browser_checks(observed, native_control=device.native_control)
            report.setdefault("close_process_checks", {})[stage] = observed[
                "browser_process_checks"
            ]
    if report is not None and (
        evidence["snapshot"] != "observed" or evidence["after_close"] != "exited"
    ):
        raise RuntimeError("Owned browser exit could not be confirmed")
    return result


def exercise(owner, recipient, relay_url, registration, site, report):
    print("Installed acceptance: owner recovery and relay registration", flush=True)
    password = owner.unlock_body
    owner.call(
        "/sync/enrollment",
        {
            "relay_url": relay_url,
            "device_label": "Installed owner",
            "vault_kind": owner.vault_kind,
            **password,
        },
    )
    package = owner.call("/sync/recovery-package", password)
    owner.call("/sync/confirm-recovery", {**package, **password})
    owner.call("/sync/relay/connect", {"registration_token": registration, **password})
    assert owner.call("/sync/status")["vault_kind"] == owner.vault_kind
    print("Installed acceptance: owner restart and persistent key access", flush=True)
    owner.restart()
    owner.check_unavailable_linux_vault()
    print("Installed acceptance: secret-free runtime diagnostic", flush=True)
    report["diagnostic_check"] = owner.check_runtime_diagnostic()
    # The subsequent profile opt-in and pairing approval must load persisted keys.
    original = owner.call(
        "/profiles",
        {"name": NAME, "generate_fingerprint": False, "browser_settings": {"stable_canvas": True}},
    )
    local_id = original["id"]
    print("Installed acceptance: first native Camoufox launch", flush=True)
    before = observe(owner, local_id, site, "first", report)
    pinned = owner.call(f"/profiles/{local_id}")
    assert pinned["fingerprint"] and pinned["browser_settings"]["stable_canvas"]
    print("Installed acceptance: UI profile opt-in", flush=True)
    owner.action("Enable synchronization for this profile", "Ready on this device", enable=True)
    print("Installed acceptance: device pairing", flush=True)
    root = owner.call("/sync/pairing/owner-code")
    prepared = recipient.call(
        "/sync/pairing/prepare",
        {
            "root": root,
            "device_label": "Installed recipient",
            "vault_kind": recipient.vault_kind,
            **recipient.unlock_body,
        },
    )
    approval = owner.call(
        "/sync/pairing/approve",
        {
            "request": prepared["request"],
            "confirmed_fingerprint": prepared["fingerprint"],
            **password,
        },
    )
    recipient.call(
        "/sync/pairing/accept",
        {
            "approval": approval,
            "confirmed_fingerprint": prepared["fingerprint"],
            **recipient.unlock_body,
        },
    )
    assert recipient.call("/sync/status")["vault_kind"] == recipient.vault_kind
    print("Installed acceptance: recipient restart and persistent key access", flush=True)
    recipient.restart()
    print("Installed acceptance: owner UI handoff", flush=True)
    owner.action("Send to another device", "Ready for another device")
    recipient.page.goto(recipient.origin + "/")
    recipient.page.get_by_role("button", name="Profiles from trusted devices", exact=True).click()
    dialog = recipient.page.get_by_role("dialog", name="Profiles from trusted devices", exact=True)
    recipient.unlock(dialog)
    dialog.get_by_role("button", name="Add trusted profile to this device").click()
    expect(dialog.get_by_text("Sync status needs verification", exact=True)).to_be_visible()
    recipient.assert_password_cleared(dialog)
    recipient.unlock(dialog)
    if sys.platform == "win32" and recipient.native_control:
        wait_for_external_firefox(recipient.native_control)
    dialog.get_by_role("button", name="Get latest profile", exact=True).click()
    expect(dialog.get_by_text("Ready on this device", exact=True)).to_be_visible()
    imported = recipient.call("/sync/profiles")["profiles"][0]["local_id"]
    assert imported != local_id
    transferred = recipient.call(f"/profiles/{imported}")
    assert transferred["fingerprint"] == pinned["fingerprint"]
    assert transferred["browser_settings"] == pinned["browser_settings"]
    assert transferred["storage_path"] != pinned["storage_path"]
    print("Installed acceptance: recipient native Camoufox reopen", flush=True)
    after = observe(recipient, imported, site, "second", report)
    assert before == after, "Installed profile session or identity changed during transfer"
    print("Installed acceptance: recipient UI handoff", flush=True)
    recipient.complete_close_upload(imported)
    owner.action("Get latest profile", "Ready on this device")
    print("Installed acceptance: owner native Camoufox return", flush=True)
    final = observe(owner, local_id, site, "return", report)
    assert final.pop("state") == "second"
    before.pop("state")
    assert final == before, "Installed profile identity changed on return"
    restored = owner.call(f"/profiles/{local_id}")
    assert restored["fingerprint"] == pinned["fingerprint"]
    assert restored["browser_settings"] == pinned["browser_settings"]

    print("Installed acceptance: synchronized Trash and restore UI", flush=True)
    owner.complete_close_upload(local_id)
    owner.action("Get latest profile", "Ready on this device")
    dialog = owner.panel()
    owner.unlock(dialog)
    with owner.checked_profile_operation():
        dialog.get_by_role("button", name="Move synchronized profile to Trash", exact=True).click()
        owner.page.get_by_role(
            "dialog", name="Move synchronized profile to Trash?", exact=True
        ).get_by_role("button", name="Publish deletion", exact=True).click()
    expect(dialog.get_by_text("Synchronized profile is in Trash", exact=True)).to_be_visible()
    owner.assert_password_cleared(dialog)
    owner.page.goto(owner.origin + "/trash/")
    row = owner.page.get_by_role("row").filter(has_text=NAME)
    expect(row.get_by_role("button", name="Restore", exact=True)).to_be_disabled()
    expect(
        row.get_by_role("button", name="Permanently delete " + NAME, exact=True)
    ).to_be_disabled()
    row.get_by_role("button", name="Device synchronization", exact=True).click()
    dialog = owner.page.get_by_role("dialog", name="Synchronize " + NAME, exact=True)
    owner.unlock(dialog)
    with owner.checked_profile_operation():
        dialog.get_by_role("button", name="Restore synchronized profile", exact=True).click()
        owner.page.get_by_role(
            "dialog", name="Restore synchronized profile?", exact=True
        ).get_by_role("button", name="Restore and publish", exact=True).click()
    expect(dialog.get_by_text("Ready on this device", exact=True)).to_be_visible()
    owner.assert_password_cleared(dialog)

    print("Installed acceptance: historical cleanup schedule and cancellation UI", flush=True)
    dialog = owner.panel()
    dialog.get_by_text("Historical storage cleanup", exact=True).click()
    owner.unlock(dialog)
    dialog.get_by_role("button", name="Load verified historical versions", exact=True).click()
    versions = dialog.get_by_role("group", name="Old encrypted versions", exact=True)
    expect(versions).to_be_visible()
    owner.assert_password_cleared(dialog)
    versions.get_by_role("checkbox").first.check()
    owner.unlock(dialog)
    dialog.get_by_role("button", name="Schedule selected cleanup", exact=True).click()
    owner.page.get_by_role(
        "dialog", name="Schedule permanent historical cleanup?", exact=True
    ).get_by_role("button", name="Sign cleanup decision", exact=True).click()
    expect(dialog.get_by_text("Cleanup scheduled", exact=True)).to_be_visible()
    owner.assert_password_cleared(dialog)
    owner.unlock(dialog)
    dialog.get_by_role("button", name="Cancel historical cleanup", exact=True).click()
    expect(dialog.get_by_text("Cleanup cancelled", exact=True)).to_be_visible()
    owner.assert_password_cleared(dialog)
    print("Installed acceptance: restored native Camoufox fourth launch", flush=True)
    recovered = observe(owner, local_id, site, "restored", report)
    assert recovered.pop("state") == "second"
    assert recovered == before, "Installed profile session or identity changed after Trash restore"
    restored = owner.call(f"/profiles/{local_id}")
    assert restored["fingerprint"] == pinned["fingerprint"]
    assert restored["browser_settings"] == pinned["browser_settings"]
    if owner.vault_kind == "native":
        owner.complete_close_upload(local_id)
        for device in (owner, recipient):
            assert not list((device.work / "data").rglob("keys-*")), (
                "Unexpected file-vault fallback"
            )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path("installed-sync-results.json"))
    parser.add_argument("--vault", choices=("native", "encrypted_file"), default="encrypted_file")
    arguments = parser.parse_args()
    if os.environ.get("GITHUB_ACTIONS") != "true":
        parser.error(
            "This installer acceptance harness runs only on disposable GitHub Actions workers"
        )
    if (
        arguments.vault == "native"
        and sys.platform == "darwin"
        and os.environ.get("CPM_CI_ISOLATED_KEYCHAIN") != "1"
    ):
        parser.error("Use run_with_ci_keychain.py for disposable macOS native acceptance")
    phase = "setup"
    revision = os.environ.get("GITHUB_SHA", "")
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision):
        revision = "unknown"
    result = {
        "revision": revision,
        "platform": sys.platform,
        "passed": False,
        "manager": "two-installed-desktop-processes",
        "ui": "bundled-web-via-chromium",
        "browser": "upstream-paired-camoufox",
        "vault": arguments.vault,
        "restart": "both-installed-processes-with-existing-data-and-keys",
        "close_upload": "automatic" if arguments.vault == "native" else "explicit-password-resume",
        "same_host": True,
        "same_os_account": True,
        "unavailable_vault": "tested"
        if arguments.vault == "native" and sys.platform == "linux"
        else "not-tested",
        "onboarding": "real-administrator-cookie-API",
        "handoff": "real-bundled-UI",
        "lifecycle": "UI-trash-restore-fourth-browser-launch",
        "retention": "UI-schedule-and-cancel-no-collection",
    }
    try:
        with (
            tempfile.TemporaryDirectory(prefix="installed-sync-") as temporary,
            observe_relay_storage(result),
        ):
            work = Path(temporary).resolve()
            certificate, private = tls_fixture(work)
            registration = secrets.token_urlsafe(32)
            listener = socket.socket()
            listener.bind(("127.0.0.1", 0))
            relay_url = f"https://127.0.0.1:{listener.getsockname()[1]}"
            app = create_relay_app(
                work / "relay",
                relay_url=relay_url,
                registration_token=SecretStr(registration),
            )
            record_relay_refusals(app, result)
            relay = uvicorn.Server(
                uvicorn.Config(
                    app,
                    ssl_certfile=str(certificate),
                    ssl_keyfile=str(private),
                    log_level="error",
                    access_log=False,
                )
            )
            thread = threading.Thread(target=relay.run, kwargs={"sockets": [listener]}, daemon=True)
            thread.start()
            wait_for(lambda: relay.started)
            site = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Probe)
            website = threading.Thread(target=site.serve_forever, daemon=True)
            website.start()
            devices = []
            try:
                with sync_playwright() as playwright:
                    # Native KDF + profile capture/upload routinely exceeds the
                    # five-second assertion default used by mocked UI tests.
                    expect.set_options(timeout=120000)
                    browser = playwright.chromium.launch()
                    try:
                        phase = "installed-startup"
                        _, result["manager_package"] = desktop_package()
                        for name in ("owner", "recipient"):
                            devices.append(
                                Device(
                                    work / name,
                                    browser,
                                    certificate,
                                    arguments.vault,
                                    native_control=playwright.firefox.executable_path,
                                    expected_package=result["manager_package"],
                                )
                            )
                            result.update(verified_build_pair(devices[-1]))
                        phase = "UI-encrypted-roundtrip"
                        exercise(
                            *devices,
                            relay_url,
                            registration,
                            f"http://127.0.0.1:{site.server_port}",
                            result,
                        )
                        result["passed"] = True
                    except InstalledAPIError as error:
                        if (error.diagnostic or {}).get("category") == "profile_not_quiescent":
                            record_ambiguous_browser_checks(
                                result, native_control=playwright.firefox.executable_path
                            )
                        raise
                    finally:
                        # Execute every cleanup even when another one fails.
                        with contextlib.ExitStack() as cleanup:
                            if arguments.vault == "native":
                                cleanup.callback(cleanup_native_slots, work)
                            cleanup.callback(browser.close)
                            for process in _PROCESSES:
                                cleanup.callback(terminate_tree, process)
                            for device in devices:
                                cleanup.callback(device.close)
            finally:
                site.shutdown()
                site.server_close()
                relay.should_exit = True
                thread.join(timeout=10)
                listener.close()
    except BaseException as exc:
        frames = []
        traceback = exc.__traceback__
        while traceback is not None:
            code = traceback.tb_frame.f_code
            # Coordinates only: never capture exception messages, locals,
            # request bodies, page contents or private desktop logs.
            frames.append(
                {
                    "file": Path(code.co_filename).name,
                    "function": code.co_name,
                    "line": traceback.tb_lineno,
                }
            )
            traceback = traceback.tb_next
        result.update(passed=False, phase=phase, error_type=type(exc).__name__, frames=frames[-12:])
        if isinstance(exc, InstalledAPIError):
            result["http_status"] = exc.status
            result["api_error_category"] = exc.category
            if exc.diagnostic is not None:
                result["operation_diagnostic"] = exc.diagnostic
        raise RuntimeError(
            f"Installed synchronization acceptance failed at {phase} ({type(exc).__name__}); private diagnostics not exported"
        ) from None
    finally:
        for process in reversed(_PROCESSES):
            terminate_tree(process)
        arguments.output.write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
