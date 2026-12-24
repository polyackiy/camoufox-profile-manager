import sqlite3
from contextlib import closing

import pytest
from pydantic import ValidationError

from camoufox_pm.core.models import BrowserSettings
from camoufox_pm.core.stripe_checkout import prepare_firefox_permissions


@pytest.mark.parametrize(
    "value",
    [
        "*.example.org",
        "https://pay.example.org",
        "pay.example.org/path",
        "pay.example.org,bad.org",
        "127.0.0.1",
        "com",
        "pay.example.org:443",
    ],
)
def test_checkout_domain_rejects_non_host_names(value):
    with pytest.raises(ValidationError, match="checkout hostname"):
        BrowserSettings(stripe_checkout_domain=value)


def test_checkout_domain_is_opt_in_and_normalized():
    assert BrowserSettings().stripe_checkout_domain is None
    assert (
        BrowserSettings(stripe_checkout_domain=" Pay.Example.org ").stripe_checkout_domain
        == "pay.example.org"
    )


def test_checkout_permission_replacement_preserves_native_permissions(tmp_path):
    prepare_firefox_permissions(tmp_path, None)
    database = tmp_path / "permissions.sqlite"
    assert not database.exists()
    prepare_firefox_permissions(tmp_path, "pay.example.com")

    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "INSERT INTO moz_perms (origin, type, permission, expireType, expireTime, modificationTime) "
            "VALUES ('https://manual.example.org', 'trackingprotection', 1, 0, 0, 12345)"
        )

    prepare_firefox_permissions(tmp_path, "checkout.example.com")
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT origin FROM moz_perms ORDER BY origin").fetchall() == [
            ("https://checkout.example.com",),
            ("https://manual.example.org",),
        ]

    prepare_firefox_permissions(tmp_path, None)
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT origin FROM moz_perms").fetchall() == [
            ("https://manual.example.org",),
        ]
