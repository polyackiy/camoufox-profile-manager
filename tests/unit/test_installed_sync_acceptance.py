"""Validate acceptance trust provisioning without launching/building browsers."""

import os
import ssl
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography import x509
from scripts import installed_sync_acceptance as harness


def diagnostic():
    return {
        "version": 1,
        "area": "sync",
        "stage": "execute",
        "category": "invalid_state",
        "site": "core.profile_operations",
        "line": 64,
    }


@pytest.mark.parametrize("invalid", [False, True])
def test_installed_error_retains_only_validated_operation_evidence(invalid):
    evidence = diagnostic()
    if invalid:
        evidence["password"] = "private-credential"
    payload = {
        "detail": "Synchronization operation failed; inspect its state and retry",
        "error": {"details": [{"diagnostic": evidence}]},
        "request": "private-profile-path-and-url",
    }
    error = harness.installed_api_error(SimpleNamespace(status=409, json=lambda: payload))
    assert error.category == "runtime_failed"
    assert error.diagnostic == (None if invalid else diagnostic())
    assert "private-" not in str(error.__dict__)


def test_installed_missing_profile_probe_does_not_replay_or_change_profiles():
    calls = []
    pages = []

    def call(path):
        calls.append(("GET", path))
        return {"profiles": []}

    def post(url, **kwargs):
        calls.append(("POST", url))
        assert url == f"http://local/api/v1/sync/profiles/{harness.DIAGNOSTIC_PROFILE_ID}/acquire"
        assert kwargs["data"] == {} and kwargs["headers"] == {"Origin": "http://local"}
        return SimpleNamespace(
            status=409,
            headers={"cache-control": "no-store"},
            json=lambda: {
                "detail": "Synchronization operation failed; inspect its state and retry",
                "error": {"details": [{"diagnostic": diagnostic()}]},
            },
        )

    device = object.__new__(harness.Device)
    device.vault_kind = "native"
    device.origin = "http://local"
    device.call = call
    device.page = SimpleNamespace(goto=pages.append)
    device.context = SimpleNamespace(request=SimpleNamespace(post=post))
    assert device.check_runtime_diagnostic() == diagnostic()
    assert [verb for verb, _path in calls] == ["GET", "GET", "POST", "GET"]
    assert pages == ["about:blank", "http://local/"]


@pytest.mark.parametrize(
    ("detail", "category"),
    [
        ("Another synchronization ceremony is in progress", "admission_busy"),
        ("Synchronization operation failed; inspect its state and retry", "runtime_failed"),
        (
            "Synchronization ceremony failed; check setup and unlock credentials",
            "ceremony_failed",
        ),
        ("Synchronization runtime is unavailable", "runtime_unavailable"),
        ("private synthetic profile value must never escape", "unclassified"),
        ({"private": "synthetic secret"}, "unclassified"),
    ],
)
def test_installed_api_failure_exports_only_allowlisted_category(detail, category):
    from types import SimpleNamespace

    response = SimpleNamespace(status=409, json=lambda: {"detail": detail})
    error = harness.installed_api_error(response)
    assert error.status == 409
    assert error.category == category
    assert "synthetic" not in str(error)
    assert "synthetic" not in repr(error.__dict__)


def test_installed_api_failure_does_not_export_invalid_response_body():
    from types import SimpleNamespace

    def invalid_json():
        raise ValueError("synthetic private response")

    error = harness.installed_api_error(SimpleNamespace(status=503, json=invalid_json))
    assert error.category == "unclassified"
    assert "synthetic" not in repr(error.__dict__)


@pytest.mark.parametrize("accepted", [False, True])
def test_profile_ui_operation_observes_response_without_replaying_mutation(accepted, capsys):
    from contextlib import contextmanager, nullcontext
    from types import SimpleNamespace

    mutations = []
    reply = SimpleNamespace(
        ok=accepted,
        status=200 if accepted else 409,
        json=lambda: {"detail": "Synchronization operation failed; inspect its state and retry"},
    )

    @contextmanager
    def response(predicate, *, timeout):
        assert timeout == 180000
        for method, expected in (("GET", False), ("POST", True)):
            assert (
                predicate(
                    SimpleNamespace(
                        request=SimpleNamespace(method=method),
                        url="http://127.0.0.1/api/v1/sync/profiles/synthetic/trash",
                    )
                )
                is expected
            )
        yield SimpleNamespace(value=reply)

    device = object.__new__(harness.Device)
    device.page = SimpleNamespace(expect_response=response)
    with nullcontext() if accepted else pytest.raises(harness.InstalledAPIError):
        with device.checked_profile_operation():
            mutations.append("one native confirmation")
    assert mutations == ["one native confirmation"]
    output = capsys.readouterr().out
    assert f"HTTP {reply.status}" in output and "synthetic" not in output


def test_ephemeral_certificate_is_short_lived_and_loopback_only(tmp_path):
    certificate, key = harness.tls_fixture(tmp_path)
    parsed = x509.load_pem_x509_certificate(certificate.read_bytes())
    names = parsed.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert [str(address) for address in names.get_values_for_type(x509.IPAddress)] == ["127.0.0.1"]
    assert not names.get_values_for_type(x509.DNSName)
    assert (parsed.not_valid_after_utc - parsed.not_valid_before_utc).total_seconds() <= 86700
    context = ssl.create_default_context(cafile=str(certificate))
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    context.load_cert_chain(certificate, key)


def test_trust_provisioning_changes_only_disposable_copy(tmp_path, monkeypatch):
    monkeypatch.setattr(harness.sys, "platform", "linux")
    source = tmp_path / "release.pem"
    source.write_bytes(b"release CA store")
    installation = tmp_path / "installed"
    store = installation / "_internal" / "certifi" / "cacert.pem"
    store.parent.mkdir(parents=True)
    store.write_bytes(source.read_bytes())
    certificate, _ = harness.tls_fixture(tmp_path)
    harness.provision_test_trust(installation, certificate)
    assert store.read_bytes() == source.read_bytes() + b"\n" + certificate.read_bytes()
    assert source.read_bytes() == b"release CA store"


@pytest.mark.skipif(os.name == "nt", reason="Symlink privilege differs on Windows")
def test_trust_provisioning_refuses_external_store(tmp_path, monkeypatch):
    monkeypatch.setattr(harness.sys, "platform", "linux")
    outside = tmp_path / "outside.pem"
    outside.write_bytes(b"untouched")
    installation = tmp_path / "installed"
    directory = installation / "certifi"
    directory.mkdir(parents=True)
    (directory / "cacert.pem").symlink_to(outside)
    with pytest.raises(RuntimeError):
        harness.provision_test_trust(installation, Path("unused"))
    assert outside.read_bytes() == b"untouched"


def test_native_mode_never_sends_a_file_vault_password():
    device = object.__new__(harness.Device)
    device.password = "synthetic-account-password"
    device.vault_kind = "native"
    assert device.unlock_body == {}
    device.vault_kind = "encrypted_file"
    assert device.unlock_body == {"password": device.password}


def test_ci_keyring_session_isolates_credentials_but_preserves_browser_cache(tmp_path, monkeypatch):
    from scripts.run_with_ci_keyring import isolated_environment

    monkeypatch.setenv("XDG_CACHE_HOME", "/synthetic/browser-cache")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "synthetic-existing-session")
    monkeypatch.setenv("GNOME_KEYRING_CONTROL", "/synthetic/existing-keyring")
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "synthetic.fallback")
    environment = isolated_environment(tmp_path)
    assert environment["XDG_CACHE_HOME"] == "/synthetic/browser-cache"
    for key in ("DBUS_SESSION_BUS_ADDRESS", "GNOME_KEYRING_CONTROL", "PYTHON_KEYRING_BACKEND"):
        assert key not in environment
    for key in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR"):
        directory = Path(environment[key])
        assert directory.parent == tmp_path and directory.is_dir()
        if os.name != "nt":
            assert directory.stat().st_mode & 0o777 == 0o700
    assert os.environ["DBUS_SESSION_BUS_ADDRESS"] == "synthetic-existing-session"


def test_native_cleanup_targets_only_disposable_recorded_slots(tmp_path, monkeypatch):
    from camoufox_pm.sync.control import ControlStore

    owner = "11111111-1111-4111-8111-111111111111"
    first = "22222222-2222-4222-8222-222222222222"
    second = "33333333-3333-4333-8333-333333333333"
    for name, device, authority in (("owner", first, True), ("recipient", second, False)):
        directory = tmp_path / name / "data" / "sync-control"
        directory.parent.mkdir(parents=True)
        control = ControlStore(directory)
        control.create(
            "installation",
            {
                "vault_kind": "native",
                "root": {"owner_id": owner},
                "device_id": device,
                "authority": authority,
            },
        )
    # A pairing journal can repeat the installed slot: remove it only once.
    control.create(
        "ceremony/pairing",
        {
            "vault_kind": "native",
            "root": {"owner_id": owner},
            "request": {"device": {"device_id": second}},
        },
    )
    removed = []

    monkeypatch.setattr(
        harness, "delete_native_slot", lambda namespace, slot: removed.append((namespace, slot))
    )
    harness.cleanup_native_slots(tmp_path)
    assert set(removed) == {(owner, owner), (owner, first), (owner, second)}
    assert len(removed) == 3


@pytest.mark.parametrize("mutating", [False, True])
def test_installed_api_retries_only_read_only_explicit_busy_response(mutating, monkeypatch):
    from types import SimpleNamespace

    replies = [
        SimpleNamespace(
            ok=False,
            status=409,
            json=lambda: {"detail": "Another synchronization ceremony is in progress"},
        ),
        SimpleNamespace(ok=True, status=200, json=lambda: {"phase": "ready"}),
    ]
    calls = []

    def fetch(*args, **kwargs):
        calls.append(kwargs)
        return replies.pop(0)

    device = object.__new__(harness.Device)
    device.context = SimpleNamespace(request=SimpleNamespace(fetch=fetch))
    device.origin = "http://127.0.0.1:12345"
    monkeypatch.setattr(harness.time, "sleep", lambda _: None)
    if mutating:
        with pytest.raises(harness.InstalledAPIError) as error:
            device.call("/sync/enrollment", {})
        assert error.value.status == 409 and len(calls) == 1
    else:
        assert device.call("/sync/status") == {"phase": "ready"}
        assert len(calls) == 2


def test_installed_api_does_not_retry_key_failure(monkeypatch):
    from types import SimpleNamespace

    reply = SimpleNamespace(
        ok=False,
        status=409,
        json=lambda: {
            "detail": "Synchronization ceremony failed; check setup and unlock credentials"
        },
    )
    device = object.__new__(harness.Device)
    device.context = SimpleNamespace(request=SimpleNamespace(fetch=lambda *a, **k: reply))
    device.origin = "http://127.0.0.1:12345"
    monkeypatch.setattr(harness.time, "sleep", lambda _: pytest.fail("Key failure must not retry"))
    with pytest.raises(harness.InstalledAPIError):
        device.call("/sync/pairing/owner-code")


def test_macos_keychain_settings_restored_after_child_failure(monkeypatch):
    from scripts import run_with_ci_keychain as wrapper

    operations = []

    def security(*arguments):
        operations.append(arguments)
        if arguments == ("list-keychains", "-d", "user"):
            return '"/synthetic/login.keychain-db" "/synthetic/other.keychain-db"'
        if arguments == ("default-keychain", "-d", "user"):
            return '"/synthetic/login.keychain-db"'
        return ""

    def fail(*args, **kwargs):
        assert kwargs["env"]["CPM_CI_ISOLATED_KEYCHAIN"] == "1"
        raise RuntimeError("synthetic child failure")

    monkeypatch.setattr(wrapper.sys, "platform", "darwin")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(wrapper.sys, "argv", ["wrapper", "--", "synthetic-command"])
    monkeypatch.setattr(wrapper, "security", security)
    monkeypatch.setattr(wrapper.subprocess, "run", fail)
    with pytest.raises(RuntimeError, match="synthetic child failure"):
        wrapper.main()
    assert operations[-3] == (
        "list-keychains",
        "-d",
        "user",
        "-s",
        "/synthetic/login.keychain-db",
        "/synthetic/other.keychain-db",
    )
    assert operations[-2] == (
        "default-keychain",
        "-d",
        "user",
        "-s",
        "/synthetic/login.keychain-db",
    )
    assert operations[-1][0] == "delete-keychain"
    assert operations[-1][1] == next(
        item[-1] for item in operations if item[0] == "create-keychain"
    )


def test_keychain_command_timeout_never_exposes_password(monkeypatch):
    from scripts import run_with_ci_keychain as wrapper

    def timeout(command, **kwargs):
        raise wrapper.subprocess.TimeoutExpired(command, 30)

    monkeypatch.setattr(wrapper.subprocess, "run", timeout)
    with pytest.raises(RuntimeError) as error:
        wrapper.security("unlock-keychain", "-p", "synthetic-secret")
    assert "synthetic-secret" not in str(error.value)
    assert error.value.__suppress_context__


@pytest.fixture
def owned_tree(monkeypatch):
    manager = SimpleNamespace(pid=51234, poll=lambda: None)
    browser = SimpleNamespace(name=lambda: "camoufox.exe", is_running=lambda: True)
    driver = SimpleNamespace(parents=lambda: [manager], children=lambda *, recursive: [browser])
    processes = {manager.pid: manager, 4242: driver}
    monkeypatch.setattr(harness.psutil, "Process", processes.__getitem__)
    return manager, driver, browser


@pytest.mark.parametrize("busy", [False, True])
def test_sync_observation_finishes_backup_before_one_shot_launch(monkeypatch, busy, owned_tree):
    manager, _, browser = owned_tree
    calls = []

    def call(path, body):
        calls.append(path)
        if path == "/system/backups":
            return {"data": {"backups": [{"profile_id": "target"}]}}
        if path.endswith("/launch"):
            if busy:
                raise harness.InstalledAPIError(409, "profile_busy")
            return {"process_id": 4242}
        browser.is_running = lambda: False
        return {}

    monkeypatch.setattr(harness, "wait_for", lambda check, **kwargs: check())
    monkeypatch.setattr(
        harness.Probe, "reports", {"first": {"httpOnly": True, "authenticated": True}}
    )
    report = {}
    device = SimpleNamespace(call=call, process=manager)
    if busy:
        with pytest.raises(harness.InstalledAPIError):
            harness.observe(device, "target", "http://local", "first", report)
    else:
        harness.observe(device, "target", "http://local", "first", report)
    assert calls[:2] == ["/system/backups", "/profiles/target/launch"]
    assert calls.count("/profiles/target/launch") == 1
    assert report["backup_checks"]["first"]["backup_preparation"]["prepared"] is True
    assert ("/browsers/close-all" in calls) is (not busy)


@pytest.mark.parametrize("outcome", ["reused", "running", "denied", "refused", "zombie"])
def test_owned_browser_exit_survives_lost_ancestry(monkeypatch, owned_tree, outcome):
    manager, driver, browser = owned_tree
    calls = []

    def status():
        if outcome == "denied":
            raise PermissionError("private command /secret 51234")
        return harness.psutil.STATUS_ZOMBIE if outcome == "zombie" else "running"

    def call(path, body):
        calls.append(path)
        if path.endswith("/launch"):
            return {"process_id": 4242}
        # Only the pre-close handles can distinguish a surviving orphan
        # from a recycled identity. No re-discovery or numeric PID probe.
        driver.children = lambda **kwargs: []
        browser.is_running = lambda: outcome != "reused"
        browser.status = status
        if outcome == "refused":
            raise harness.InstalledAPIError(409)
        return {}

    monkeypatch.setattr(harness, "prepare_profile_backup", lambda *args: None)
    monkeypatch.setattr(
        harness.Probe, "reports", {"first": {"httpOnly": True, "authenticated": True}}
    )
    report = {}
    device = SimpleNamespace(call=call, process=manager)
    if outcome == "refused":
        with pytest.raises(harness.InstalledAPIError):
            harness.observe(device, "target", "http://local", "first", report)
    elif outcome in {"running", "denied"}:
        with pytest.raises(RuntimeError, match="Owned browser exit"):
            harness.observe(device, "target", "http://local", "first", report)
    else:
        harness.observe(device, "target", "http://local", "first", report)
    assert calls == ["/profiles/target/launch", "/browsers/close-all"]
    running = outcome in {"running", "refused"}
    assert report["owned_process_checks"]["first"] == {
        "snapshot": "observed",
        "descendants": 1,
        "browsers": 1,
        "after_close": "running" if running else "unverified" if outcome == "denied" else "exited",
        "running": int(running),
        "zombies": int(outcome == "zombie"),
        "unavailable": int(outcome == "denied"),
    }


@pytest.mark.parametrize(
    "reason", ["ownership_unconfirmed", "limit_exceeded", "inspection_unavailable", "no_browser"]
)
def test_owned_snapshot_cannot_certify_missing_or_unknown_browser(owned_tree, reason):
    manager, driver, browser = owned_tree
    if reason == "ownership_unconfirmed":
        driver.parents = lambda: []
    elif reason == "limit_exceeded":
        driver.children = lambda **kwargs: [browser] * (harness._MAX_DESCENDANTS + 1)
    elif reason == "inspection_unavailable":

        def denied():
            raise PermissionError("private path /secret 51234")

        driver.parents = denied
    else:
        driver.children = lambda **kwargs: []
    evidence = {}
    children = harness.pin_owned_descendants(manager, 4242, evidence)
    harness.check_owned_exit(children, evidence)
    assert evidence["snapshot"] == reason
    assert evidence["after_close"] == "unverified"
    assert "secret" not in repr(evidence) and "51234" not in repr(evidence)


@pytest.mark.parametrize("status,category", [(409, "profile_busy"), (404, "unclassified")])
def test_profile_busy_classification_exports_no_profile_or_holder(status, category):
    response = SimpleNamespace(
        status=status,
        json=lambda: {
            "detail": "Profile SecretID is leased by another holder (private-host:123:slot)"
        },
    )
    error = harness.installed_api_error(response)
    assert error.category == category
    assert "SecretID" not in repr(error.__dict__)
    assert "private-host" not in repr(error.__dict__)


def test_acceptance_module_entrypoint_starts_without_pythonpath():
    import subprocess
    import sys

    environment = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    result = subprocess.run(
        [sys.executable, "-m", "scripts.installed_sync_acceptance", "--help"],
        cwd=harness.ROOT,
        env=environment,
        capture_output=True,
        timeout=20,
    )
    assert result.returncode == 0
    assert b"--vault" in result.stdout and b"--output" in result.stdout


def test_relay_diagnostic_drops_unknown_frames_and_private_http_detail():
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient

    app = FastAPI()
    report = {}
    harness.record_relay_refusals(app, report)

    @app.get("/private-test-route")
    async def private_handler():
        raise HTTPException(409, "private-credential-url", headers={"Cache-Control": "no-store"})

    with TestClient(app) as client:
        response = client.get("/private-test-route")
    assert response.status_code == 409
    assert response.headers["cache-control"] == "no-store"
    assert report == {"relay_refusals": []}


def test_relay_storage_observer_is_bounded_private_and_restored(monkeypatch, tmp_path):
    import os

    from scripts.installed_sync_acceptance import observe_relay_storage

    from camoufox_pm.sync import relay

    path = tmp_path / "private-unexported-name"
    path.write_bytes(b"private bytes")
    original_length = relay._opened_length
    original_restart = relay._restart_lost_prefix
    original_stat = os.fstat

    def stale(descriptor):
        values = list(original_stat(descriptor))
        values[6] = 0
        return os.stat_result(values)

    monkeypatch.setattr(os, "fstat", stale)
    report = {}
    with pytest.raises(RuntimeError), observe_relay_storage(report), path.open("rb") as stream:
        for _ in range(12):
            assert relay._opened_length(stream) == len(b"private bytes")
        raise RuntimeError("private error")
    assert relay._opened_length is original_length
    assert relay._restart_lost_prefix is original_restart
    assert report == {
        "relay_storage_checks": ["metadata_shorter_than_eof"] * 8,
        "relay_storage_events": [],
    }


@pytest.mark.parametrize("body", [None, {}])
def test_real_request_context_retries_resets_only_for_reads(body):
    """Real bundled Node transport, loopback RSTs; no browser executable needed."""
    import http.server
    import socket
    import struct
    import sys
    import threading

    from playwright.sync_api import Error, sync_playwright

    attempts = []

    class ResetServer(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            attempts.append(self.command)
            if len(attempts) <= 2:
                linger = struct.pack("hh" if sys.platform == "win32" else "ii", 1, 0)
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
                self.close_connection = True
                return
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        do_POST = do_GET

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ResetServer)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as playwright:
            request = playwright.request.new_context()
            try:
                device = object.__new__(harness.Device)
                device.origin = f"http://127.0.0.1:{server.server_port}"
                device.context = SimpleNamespace(request=request)
                device.process = SimpleNamespace(poll=lambda: None)
                # Before enabling bounded GET retries, the same actual reset fails.
                with pytest.raises(Error) as baseline:
                    request.fetch(device.origin + "/probe", max_retries=0, timeout=10000)
                assert attempts == ["GET"]
                assert (
                    harness.InstalledTransportError(
                        baseline.value, read_only=True, process=device.process
                    ).category
                    == "connection_reset"
                )
                attempts.clear()
                if body is None:
                    assert device.call("/poll") == {}
                    assert attempts == ["GET"] * 3
                else:
                    with pytest.raises(harness.InstalledTransportError) as captured:
                        device.call("/mutate", body)
                    assert attempts == ["POST"]
                    assert harness.transport_diagnostic(captured.value) == {
                        "category": "connection_reset",
                        "read_only": False,
                        "manager_running": True,
                    }
            finally:
                request.dispose()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert not thread.is_alive()


@pytest.mark.parametrize("running", [False, True])
def test_transport_evidence_discards_message_logs_and_private_values(running):
    from playwright.sync_api import Error

    error = harness.InstalledTransportError(
        Error("private URL, credential and API response\nCall log: private profile"),
        read_only=True,
        process=SimpleNamespace(poll=lambda: None if running else 1),
    )
    assert harness.transport_diagnostic(error) == {
        "category": "request_failed",
        "read_only": True,
        "manager_running": running,
    }
    assert "private" not in str(error.__dict__) + str(error)
    assert harness.transport_diagnostic(RuntimeError("private")) is None


def test_transport_evidence_rejects_mutated_private_fields():
    from playwright.sync_api import Error

    error = harness.InstalledTransportError(
        Error("private message"), read_only=True, process=SimpleNamespace(poll=lambda: None)
    )
    error.category = "private arbitrary field"
    assert harness.transport_diagnostic(error) is None
    error.category = "request_failed"
    error.read_only = 1
    assert harness.transport_diagnostic(error) is None


@pytest.mark.parametrize("inside", [False, True])
def test_storage_observer_locates_shortening_without_repair_or_private_data(tmp_path, inside):
    from camoufox_pm.core.update_permissions import create_private_file
    from camoufox_pm.sync import relay

    path = tmp_path / ".pending-private-owner-private-revision"
    with os.fdopen(create_private_file(path), "wb") as output:
        output.write(b"private-content" * 100)
    original = relay._private_stream
    report = {}
    with harness.observe_relay_storage(report):
        with relay._private_stream(path, "rb") as source:
            assert source.read(1) == b"p"
        if inside:
            with relay._private_stream(path, "r+b") as output:
                output.truncate(10)
        else:
            with path.open("r+b") as output:
                output.truncate(10)
            with relay._private_stream(path, "rb") as source:
                assert len(source.read()) == 10
    assert relay._private_stream is original
    assert path.read_bytes() == (b"private-content" * 100)[:10]
    assert report["relay_storage_events"] == [
        {
            "phase": "close" if inside else "open",
            "access": "write" if inside else "read",
            "change": "shorter",
            "readable_prefix": "short",
            "same_pending": False,
        }
    ]
    assert "private" not in str(report)


def test_storage_observer_labels_explicit_restart_and_keeps_original_failure(tmp_path):
    from camoufox_pm.core.update_permissions import create_private_file
    from camoufox_pm.sync import relay

    path = tmp_path / ".pending-private"
    with os.fdopen(create_private_file(path), "wb") as output:
        output.write(b"x" * 20)
    report = {}
    with pytest.raises(RuntimeError, match="original"), harness.observe_relay_storage(report):
        assert relay._restart_lost_prefix(path, 40)
        raise RuntimeError("original")
    assert path.read_bytes() == b""
    assert report["relay_storage_checks"] == ["uncommitted_prefix_restarted"]
    assert report["relay_storage_events"] == [
        {
            "phase": "close",
            "access": "restart",
            "change": "shorter",
            "readable_prefix": "short",
            "same_pending": False,
        }
    ]


def test_storage_observer_bounds_first_anomalies(tmp_path):
    from camoufox_pm.core.update_permissions import create_private_file
    from camoufox_pm.sync import relay

    path = tmp_path / ".pending-private"
    with os.fdopen(create_private_file(path), "wb") as output:
        output.write(b"x" * 32)
    report = {}
    with harness.observe_relay_storage(report):
        for length in range(31, 0, -1):
            with relay._private_stream(path, "r+b") as output:
                output.truncate(length)
    assert len(report["relay_storage_events"]) == 16
    assert report["relay_storage_events"][0]["same_pending"] is False
    assert all(e["same_pending"] is True for e in report["relay_storage_events"][1:])
    assert path.stat().st_size == 1


def test_storage_observer_distinguishes_stale_metadata_from_readable_bytes(tmp_path, monkeypatch):
    from camoufox_pm.core.update_permissions import create_private_file
    from camoufox_pm.sync import relay

    path = tmp_path / ".pending-secret-path"
    with os.fdopen(create_private_file(path), "wb") as output:
        output.write(b"secret binary data")
    report = {}
    original = os.fstat
    with harness.observe_relay_storage(report):
        with relay._private_stream(path, "rb"):
            pass

        def stale(descriptor):
            values = list(original(descriptor))
            values[6] = 0
            return os.stat_result(values)

        monkeypatch.setattr(os, "fstat", stale)
        with relay._private_stream(path, "rb") as current:
            assert current.read() == b"secret binary data"
    assert report["relay_storage_events"][0]["readable_prefix"] == "preserved"
    assert "secret" not in str(report)


def test_storage_probe_failure_does_not_replace_original_error(tmp_path, monkeypatch):
    from camoufox_pm.core.update_permissions import create_private_file
    from camoufox_pm.sync import relay

    path = tmp_path / ".pending-secret"
    with os.fdopen(create_private_file(path), "wb") as output:
        output.write(b"x" * 100)
    original = relay._private_stream
    denied = False

    @harness.contextlib.contextmanager
    def private_stream(selected, mode):
        if denied and mode == "rb":
            raise PermissionError("private credentials and path")
        with original(selected, mode) as current:
            yield current

    monkeypatch.setattr(relay, "_private_stream", private_stream)
    report = {}
    with pytest.raises(ValueError, match="original"), harness.observe_relay_storage(report):
        with relay._private_stream(path, "r+b") as output:
            output.truncate(0)
            denied = True
            raise ValueError("original")
    assert relay._private_stream is private_stream
    assert report["relay_storage_events"][0]["readable_prefix"] == "unavailable"
    assert "private" not in str(report)


@pytest.mark.parametrize("managed", [True, False])
def test_ambiguous_browser_observer_exports_only_closed_categories(monkeypatch, managed):
    root = SimpleNamespace(name=lambda: "private-manager-name")
    process = SimpleNamespace(
        name=lambda: "firefox.exe",
        cmdline=lambda: ["private executable path", "private URL and credentials"],
        parents=lambda: [root] if managed else [],
        status=lambda: "private status value",
    )
    monkeypatch.setattr(harness, "_PROCESSES", [SimpleNamespace(pid=4242, poll=lambda: None)])
    monkeypatch.setattr(harness.psutil, "Process", lambda _: root)
    monkeypatch.setattr(harness.psutil, "process_iter", lambda: iter([process]))
    report = {}
    harness.record_ambiguous_browser_checks(report)
    assert report == {
        "browser_process_checks": [
            {
                "result": "ambiguous",
                "ancestry": "managed" if managed else "outside_current_ancestry",
                "content_child": False,
                "background_task": False,
                "browser_parent": False,
                "state": "other",
            }
        ]
    }
    assert "private" not in str(report) and "4242" not in str(report)


@pytest.mark.parametrize("vanished", [True, False])
def test_ambiguous_browser_observer_retains_racing_candidate(monkeypatch, vanished):
    from camoufox import multiversion

    monkeypatch.setattr(multiversion, "get_active_path", lambda: None)

    def interrupted():
        if vanished:
            raise harness.psutil.NoSuchProcess(4242)
        raise harness.psutil.AccessDenied(4242)

    process = SimpleNamespace(
        name=lambda: "firefox.exe",
        cmdline=lambda: ["private executable"],
        parents=interrupted,
        exe=lambda: "/private/native/firefox.exe",
    )
    monkeypatch.setattr(harness, "_PROCESSES", [])
    monkeypatch.setattr(harness.psutil, "process_iter", lambda: iter([process]))
    report = {}
    harness.record_ambiguous_browser_checks(report, native_control="/private/native/firefox.exe")
    assert report["browser_process_checks"] == [
        {
            "result": "ambiguous",
            "engine": "native_control",
            "details": "process_exited" if vanished else "inspection_unavailable",
        }
    ]


def test_browser_observer_continues_past_denied_candidates(monkeypatch):
    def denied():
        raise harness.psutil.AccessDenied(4242)

    blocked = SimpleNamespace(name=denied)
    process = SimpleNamespace(
        name=lambda: "firefox.exe",
        cmdline=lambda: ["private executable"],
        parents=lambda: [],
        status=lambda: "private status",
    )
    monkeypatch.setattr(harness, "_PROCESSES", [])
    monkeypatch.setattr(harness.psutil, "process_iter", lambda: iter([blocked] * 10 + [process]))
    report = {}
    harness.record_ambiguous_browser_checks(report)
    assert [item["result"] for item in report["browser_process_checks"]] == [
        "ambiguous",
        "inspection_unavailable",
    ]
    assert "private" not in str(report) and "4242" not in str(report)


def test_ambiguous_browser_observer_caps_candidates_and_does_not_signal(monkeypatch):
    process = SimpleNamespace(
        name=lambda: "camoufox",
        cmdline=lambda: ["private executable"],
        parents=lambda: [],
        status=lambda: harness.psutil.STATUS_ZOMBIE,
    )
    monkeypatch.setattr(harness, "_PROCESSES", [])
    monkeypatch.setattr(harness.psutil, "process_iter", lambda: iter([process] * 20))
    report = {}
    harness.record_ambiguous_browser_checks(report)
    assert len(report["browser_process_checks"]) == 8
    assert all(item["state"] == "zombie" for item in report["browser_process_checks"])
    assert "private" not in str(report)


@pytest.mark.parametrize(
    "engine",
    ["native_control", "paired_browser", "system_browser", "other", "inspection_unavailable"],
)
def test_browser_engine_probe_exports_only_fixed_labels(monkeypatch, engine):
    from camoufox import multiversion, pkgman

    native = "/private/native/firefox.exe"
    paired = "/private/paired/firefox.exe"

    def executable():
        if engine == "inspection_unavailable":
            raise PermissionError("private process data")
        return {
            "native_control": native,
            "paired_browser": paired,
            "system_browser": "/private/system/Mozilla Firefox/firefox.exe",
        }.get(engine, "/private/other")

    process = SimpleNamespace(
        name=lambda: "firefox.exe",
        cmdline=lambda: ["private URL and credentials"],
        parents=lambda: [],
        status=lambda: "private status",
        exe=executable,
    )
    monkeypatch.setattr(multiversion, "get_active_path", lambda: Path("/private/paired"))
    monkeypatch.setenv("ProgramFiles", "/private/system")
    monkeypatch.setattr(pkgman, "launch_path", lambda _: paired)
    monkeypatch.setattr(harness, "_PROCESSES", [])
    monkeypatch.setattr(harness.psutil, "process_iter", lambda: iter([process]))
    report = {}
    harness.record_ambiguous_browser_checks(report, native_control=native)
    assert report["browser_process_checks"][0]["engine"] == engine
    assert "private" not in str(report)


@pytest.mark.parametrize("denied", [False, True])
def test_ambiguous_browser_observer_keeps_absence_and_denied_inspection_distinct(
    monkeypatch, denied
):
    def inspect():
        if denied:
            raise PermissionError("private process diagnostic")
        return iter(())

    monkeypatch.setattr(harness, "_PROCESSES", [])
    monkeypatch.setattr(harness.psutil, "process_iter", inspect)
    report = {}
    harness.record_ambiguous_browser_checks(report)
    assert report == {
        "browser_process_checks": [
            {"result": "inspection_unavailable" if denied else "not_observed"}
        ]
    }
    assert "private" not in str(report)


@pytest.mark.parametrize("identity", [None, 0, True])
def test_installed_observation_rejects_missing_driver_identity_without_replay(
    monkeypatch, identity
):
    calls = []

    def call(path, body):
        calls.append(path)
        return {"process_id": identity}

    monkeypatch.setattr(harness, "prepare_profile_backup", lambda *args: None)
    with pytest.raises(AssertionError):
        harness.observe(SimpleNamespace(call=call), "target", "http://local", "first")
    assert calls == ["/profiles/target/launch", "/browsers/close-all"]


@pytest.mark.parametrize(
    "changed", [None, "manager", "version", "state", "installed", "executable_path"]
)
def test_installed_sync_checks_the_paired_build_without_reporting_paths(changed, monkeypatch):
    from camoufox import browser_pin

    from camoufox_pm import __version__

    monkeypatch.setattr(browser_pin, "load_pin", lambda: SimpleNamespace(spec="159.0-beta.44"))
    manager = {"version": __version__}
    browser = {"version": "159.0-beta.44", "installed": True, "state": "ready"}
    responses = {"/system/info": manager, "/system/browser": browser}
    device = SimpleNamespace(call=lambda path: {"data": responses[path]})
    if changed:
        if changed == "manager":
            manager["version"] = "different"
        else:
            browser[changed] = "private-path"
        with pytest.raises(RuntimeError, match="acceptance build") as error:
            harness.verified_build_pair(device)
        assert "private-path" not in str(error.value)
    else:
        assert harness.verified_build_pair(device) == {
            "manager_version": __version__,
            "browser_version": "159.0-beta.44",
        }


def test_external_background_task_must_finish_before_mutation(monkeypatch):
    task = {
        "result": "ambiguous",
        "engine": "system_browser",
        "background_task": True,
        "ancestry": "outside_current_ancestry",
    }
    samples = [[task, task], [task], [{"result": "not_observed"}]]

    def observe(report, **kwargs):
        report["browser_process_checks"] = samples.pop(0)

    monkeypatch.setattr(harness, "record_ambiguous_browser_checks", observe)
    monkeypatch.setattr(harness.time, "sleep", lambda delay: None)
    harness.wait_for_external_firefox("native")
    assert not samples


def test_persistent_background_task_times_out_before_click(monkeypatch):
    def observe(report, **kwargs):
        report["browser_process_checks"] = [
            {
                "result": "ambiguous",
                "engine": "system_browser",
                "background_task": True,
                "ancestry": "outside_current_ancestry",
            }
        ]

    clock = iter([0, 1, 100])
    monkeypatch.setattr(harness, "record_ambiguous_browser_checks", observe)
    monkeypatch.setattr(harness.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(harness.time, "sleep", lambda delay: None)
    with pytest.raises(RuntimeError, match="timed out"):
        harness.wait_for_external_firefox("native")


@pytest.mark.parametrize(
    "host,machine,filename,architecture",
    [
        ("linux", "x86_64", "camoufox-pm-linux-x86_64.tar.gz", "x86_64"),
        ("win32", "AMD64", "camoufox-pm-windows-x86_64-setup.exe", "x86_64"),
        ("darwin", "arm64", "camoufox-pm-macos-arm64.dmg", "arm64"),
        ("darwin", "x86_64", "camoufox-pm-macos-x86_64.dmg", "x86_64"),
    ],
)
def test_desktop_package_matches_build_checksum_and_host(
    monkeypatch, tmp_path, host, machine, filename, architecture
):
    import hashlib

    monkeypatch.setattr(harness, "ROOT", tmp_path)
    monkeypatch.setattr(harness, "sys", SimpleNamespace(platform=host))
    monkeypatch.setattr(harness.platform, "machine", lambda: machine)
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / ("other-" + filename)).write_bytes(b"stale artifact")
    package = dist / filename
    package.write_bytes(b"installer")
    digest = hashlib.sha256(b"installer").hexdigest()
    checksum = dist / (filename + ".sha256")
    checksum.write_text(f"{digest}  {filename}\n")
    assert harness.desktop_package() == (
        package,
        {"architecture": architecture, "sha256": digest, "bytes": 9},
    )
    checksum.write_text(f"{digest}  other-{filename}\n")
    with pytest.raises(RuntimeError, match="checksum"):
        harness.desktop_package()


def test_second_install_refuses_changed_package_even_with_updated_checksum(monkeypatch, tmp_path):
    import hashlib

    monkeypatch.setattr(harness, "ROOT", tmp_path)
    monkeypatch.setattr(harness, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(harness.platform, "machine", lambda: "x86_64")
    dist = tmp_path / "dist"
    dist.mkdir()
    package = dist / "camoufox-pm-linux-x86_64.tar.gz"
    checksum = dist / (package.name + ".sha256")

    def build(content):
        package.write_bytes(content)
        checksum.write_text(f"{hashlib.sha256(content).hexdigest()}  {package.name}\n")

    build(b"first")
    _, expected = harness.desktop_package()
    package.write_bytes(b"other")
    with pytest.raises(RuntimeError, match="checksum"):
        harness.desktop_package()
    build(b"other")
    with pytest.raises(RuntimeError, match="changed"):
        harness.install_copy(tmp_path / "second", expected_package=expected)
    assert not (tmp_path / "second").exists()
