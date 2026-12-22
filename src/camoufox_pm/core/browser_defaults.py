"""Launch defaults that keep payment and device-check endpoints reachable.

Camoufox bundles uBlock Origin as a default add-on. Its bundled EasyPrivacy list
blocks Stripe's fraud beacon (``r.stripe.com/b``), and Firefox's URL-classifier
fingerprinting/tracking protection blocks ``m.stripe.network`` (Stripe's
device-check iframe). Both are needed by Stripe.js and Stripe Radar during card
payments.
"""

from __future__ import annotations

from typing import Any

# Keep Stripe.js / Stripe Radar telemetry reachable. These are network-blocking
# preferences only; canvas randomization and other fingerprint settings are
# left to Camoufox / the profile's own settings.
PAYMENT_COMPAT_FIREFOX_PREFS: dict[str, Any] = {
    "privacy.trackingprotection.enabled": False,
    "privacy.trackingprotection.pbmode.enabled": False,
    "privacy.trackingprotection.fingerprinting.enabled": False,
    "privacy.trackingprotection.cryptomining.enabled": False,
    "privacy.trackingprotection.socialtracking.enabled": False,
    "privacy.trackingprotection.emailtracking.enabled": False,
    "privacy.trackingprotection.emailtracking.pbmode.enabled": False,
}


def apply_launch_defaults(options: dict[str, Any]) -> dict[str, Any]:
    """Apply defaults shared by every headed profile launch."""
    try:
        from camoufox.addons import DefaultAddons

        excluded = list(options.get("exclude_addons") or [])
        if DefaultAddons.UBO not in excluded:
            excluded.append(DefaultAddons.UBO)
        options["exclude_addons"] = excluded
    except ImportError:
        # Keep options usable in minimal unit environments without camoufox.
        pass

    prefs = dict(options.get("firefox_user_prefs") or {})
    for key, value in PAYMENT_COMPAT_FIREFOX_PREFS.items():
        prefs.setdefault(key, value)
    options["firefox_user_prefs"] = prefs
    return options
