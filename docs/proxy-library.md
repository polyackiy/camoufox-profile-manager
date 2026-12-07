# Proxy library

Open **Proxies** to save a named proxy once, check its connection and assign it
to several closed profiles. The library belongs to this manager instance.

![Proxy library with saved entries and a completed check](screenshots/proxy-library.png)

Screenshots use fictional hosts and accounts.

## Save and check

1. Choose **Add proxy**, name it and select its protocol.
2. Enter `host:port` (or `[IPv6]:port`). Enter credentials in their separate fields.
3. Save, then run **Check**. The result includes reachability, exit IP, location
   and latency when available. Checks run only when requested.

The protocol describes the connection **to the proxy**, not the websites you
want to visit. An **HTTP** proxy normally opens HTTPS websites through CONNECT;
choose **HTTPS** only if the provider supports TLS to the proxy itself. Selecting
HTTPS for a plain HTTP port can time out before authentication. Ask the provider
for the correct protocol and port; the manager does not downgrade automatically.

In the profile and library forms, enter only `proxy.example:8080` in **Server**.
Put the username and password in their separate fields. A complete URL such as
`socks5://user:password@proxy.example:1080` belongs in **Import a list**, not in
the Server field.

Passwords are write-only: reopening an entry never retrieves its password.
Leaving the password unchanged preserves it; explicitly clearing it removes it.
Saving passwords requires the manager's encryption key. Desktop setup creates
the key automatically; server installations configure `CPM_SECRET_KEY`.
Keep the original key when moving or restoring the database.

## Import a list

Paste one proxy per line, up to 100 nonempty lines and 64,000 characters:

```text
proxy.example:8080
https://user:password@proxy.example:443
socks5://user:password@proxy.example:1080
socks5://[2001:db8::1]:1080
```

A bare server uses HTTP. Percent-encode special characters in credentials:
`p%40ss%3Aword` represents `p@ss:word`. Paths, query strings and fragments are
not accepted. Validation checks the complete list before saving anything and
identifies invalid lines without repeating credentials. Exact duplicates are
skipped; the result reports created entries and skipped line numbers.

## Assign to profiles

![Selecting closed profiles and confirming proxy replacement](screenshots/proxy-assignment.png)

Choose a saved proxy, select closed profiles and confirm replacement of their
proxy settings. Up to 100 profiles can be assigned in one operation. Running,
leased, deleted or concurrently edited profiles are skipped with a reason.
Reload before retrying stale entries.

Assignment copies the proxy configuration into each profile. Editing or deleting
a library entry does not change profiles that already received it. Assign again
when you want to apply a changed configuration. Existing profile exports and
backups therefore keep their proxy configuration independently of the library.

Library health describes the connection itself. Run a profile's proxy check
after assignment to check its timezone and other geography settings too.

## Assign a proxy list in order

Choose **Assign proxy list** to select up to 100 profiles and the same number of
saved proxies. Selection order defines each pair. Review the exact mapping and
confirm replacement of existing settings before applying it. Each saved entry
is used once; the existing single-proxy assignment remains the explicit way to
share an entry across several profiles. Different saved entries do not guarantee
different exit IPs. See [sequential assignment and recovery](proxy-sequence.md).

## Storage and recovery

Library passwords are encrypted in the instance database. List and edit responses
contain only `has_password`, never the password. Users with manager access can
assign or use these proxies; this library does not introduce per-user ownership.

Profile backups cover the assigned copies, **not the proxy library**. Preserve
the instance database and its encryption key to recover unassigned entries.
Imported lists contain credentials: do not commit them or include them in bug
reports. Reports should use fictional hosts and passwords.

## SOCKS5 for manual browsing

Select **SOCKS5** and enter the provider's username and password. Each must
contain 1–255 UTF-8 bytes. Under **SOCKS5 authentication**, choose how this
profile connects to an authenticated upstream proxy.

- **Local relay (default)** starts a listener on `127.0.0.1` for the duration
  of the browser session. The manager authenticates to the upstream proxy.
  The browser receives the loopback address. Other local processes can reach
  this listener while it is active.
- **Native browser authentication** connects the persistent browser directly
  to the upstream proxy. For Camoufox 159.0-beta.44 the manager checks the
  browser's credential handler, then passes credentials to Juggler before
  exposing the browser context. Unknown builds, Action Sync capture sessions
  and Playwright wire-debug sessions use the local relay.

Both modes send destination hostnames to the upstream proxy for remote DNS.
If the upstream refuses authentication, the connection fails. These settings
cover TCP browser traffic. The profile's WebRTC settings still apply.
[Proxy protocol support and acceptance](proxy-support.md)

In the unreleased 0.7.0 work, all normal proxy launches resolve the exit IP through the original
upstream proxy before normal GeoIP setup, then pass the literal IP to Camoufox.
This avoids local DNS resolution of the IP-check service and cached results tied
to a reused loopback port. A failed lookup stops that launch with an actionable
error. Profiles with explicit coordinates retain their existing geography logic.
