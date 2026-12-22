"""Payment-compatibility launch defaults applied to every headed profile."""

from camoufox.addons import DefaultAddons

from camoufox_pm.core.browser_defaults import (
    PAYMENT_COMPAT_FIREFOX_PREFS,
    apply_launch_defaults,
)


def test_launch_defaults_exclude_bundled_ublock_and_tracking_protection():
    options = {}

    result = apply_launch_defaults(options)

    assert result is options
    assert options["exclude_addons"].count(DefaultAddons.UBO) == 1
    prefs = options["firefox_user_prefs"]
    for key, value in PAYMENT_COMPAT_FIREFOX_PREFS.items():
        assert prefs[key] is value


def test_launch_defaults_preserve_caller_prefs_and_are_idempotent():
    options = {
        "exclude_addons": [DefaultAddons.UBO],
        "firefox_user_prefs": {
            "privacy.trackingprotection.enabled": True,
            "custom.pref": 1,
        },
    }

    apply_launch_defaults(options)
    apply_launch_defaults(options)

    assert options["exclude_addons"] == [DefaultAddons.UBO]
    prefs = options["firefox_user_prefs"]
    # An explicit caller value wins; missing tracking prefs are still disabled.
    assert prefs["privacy.trackingprotection.enabled"] is True
    assert prefs["privacy.trackingprotection.fingerprinting.enabled"] is False
    assert prefs["custom.pref"] == 1
