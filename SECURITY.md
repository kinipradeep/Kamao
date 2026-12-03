# Security

Report vulnerabilities privately to the owner (not in public issues).

## Review: 2026-12-01
Scope: `invplat/` (public site, agents) and `research_private/` (Kite, research). Method: bandit, pip-audit, then a manual review of auth, sessions, input handling, outbound fetching and file parsing.

| # | Finding | Severity | Status |
|---|---|---|---|
| 1 | Admin area protected by password only | High | Fixed: TOTP MFA is mandatory for admins, re-verified every 12 h, and admins are forced to enrol on first sign-in |
| 2 | SSRF: the digest agent fetched any `pdf_url` from untrusted filing data, which could reach `db:5432` or the cloud metadata endpoint | High | Fixed: attachments only from allow-listed exchange hosts over https. Every fetch refuses private, loopback and link-local IPs and checks each redirect hop. Size cap 20 MB |
| 3 | Hard-coded dev `SECRET_KEY` could ship to prod, letting anyone forge session cookies | High | Fixed: the app refuses to start in prod without a 32+ char key, `MFA_KEY` and secure cookies |
| 4 | Stored XSS vector: scraped `pdf_url` and news `url` rendered as `href` (`javascript:`) | Medium | Fixed: only http(s) links render (CSP already blocked execution) |
| 5 | XML entity expansion in the XBRL parser (`xml.etree`) | Medium | Fixed: `defusedxml` |
| 6 | Throttling was per-process and in memory, and keyed on the proxy IP behind Caddy (one bucket for everyone) | Medium | Fixed: DB-backed throttle shared by workers, real client IP via `--proxy-headers --forwarded-allow-ips` |
| 7 | Sessions couldn't be revoked; a stolen cookie stayed valid for 14 days | Medium | Fixed: per-user session epoch, "Sign out on all devices", bumped on MFA enrolment, admin grant and MFA reset |
| 8 | Login CSRF on the private Kite callback (an attacker's request_token could be bound to your session) | Medium | Fixed: one-time `state` via Kite `redirect_params` |
| 9 | Passwords over 72 bytes caused a 500 (bcrypt 5) | Low | Fixed: validated with a clear message |
| 10 | Login timing revealed whether an account exists | Low | Fixed: constant bcrypt work on unknown users |
| 11 | Account deletion needed only a typed email (a stolen session could erase the account) | Low | Fixed: password required |
| 12 | CSRF token compared with `!=` | Low | Fixed: constant-time compare |
| 13 | Missing headers when run without Caddy | Low | Fixed: app sets CSP, XFO, nosniff, Referrer-Policy, no-store on auth pages |
| 14 | `autobahn` 19.11.2 (pinned by `kiteconnect`): PYSEC-2020-25, PYSEC-2026-4027 | Low | Accepted: both affect WebSocket servers; we only run the client to Zerodha. Ignored in CI with this justification |

## Access model (Dec 2026)
- Members' site is **invitation-only**: a gate in front of every route except login, invitation acceptance and the privacy notice; no sign-up; `noindex` + `robots.txt` disallow.
- Invitations: 256-bit random token, only its SHA-256 stored, single use, expiry 1 to 30 days, one live invitation per email (a new one revokes the old), per-IP throttling.
- Admin console actions are POST + CSRF + fresh admin MFA, and are all written to an audit log. Admins can't switch off, demote or delete themselves. Switched-off accounts get the same generic sign-in error as a wrong password.

## Open items (not yet fixed)
- **Email verification** before any alert email is sent (DPDP: confirm the email owner consented). Signup also reveals whether an email is registered; fix both together.
- **Prompt injection** in filing text sent to the digest model. Output is escaped, flags are allow-listed and advice words are stripped, but a hostile PDF could still produce a misleading summary. Keep "check the original filing" visible, and consider human review for flagged digests.
- **Private app is internet-facing** (owner decision, Dec 2026: only port 443 is open and Tailscale isn't wanted). Controls: its own hostname/origin, HTTPS + HSTS via Caddy, password + mandatory TOTP, per-user and per-IP sign-in throttling, CSRF tokens on every POST, `SameSite=Lax` + `Secure` + `HttpOnly` session cookie, preview → confirm for every order, per-account limits and emergency stop, checksum-verified postbacks, and an optional `PRIVATE_ALLOWED_NETS` allowlist. Still open: throttling is in memory (resets on restart), and there's no alert on new-device sign-in. Consider setting `PRIVATE_ALLOWED_NETS` if your networks are stable.
- **Dependency pinning:** requirements use ranges. Generate a lock file with hashes (`pip-compile --generate-hashes`) before production.

## Controls in CI
pytest (including the security regression tests), bandit (medium+), pip-audit, and a check that no secrets or runtime data are committed.
