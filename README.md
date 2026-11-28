# Media LAN captive portal

FastAPI service for LXC 103 (10.20.0.31 in the design; set `PORTAL_ADDRESS`). It serves the login, guest and sign-up pages,
decides every Wi-Fi login for FreeRADIUS, records usage from the router, and gives the
administrator pages to approve sign-ups, manage users and disconnect sessions.
The router keeps no user data; the portal and LLDAP hold all of it. The member portal provides a service catalogue and per-device session controls.

## Install (inside LXC 103, as root)

    tar xzf media-portal-phase4-v3.tgz && cd portal
    bash deploy/install.sh

Then, in this order:

1. Set `LDAP_BIND_PASSWORD`, copy the CA file to `/etc/portal/ca.crt`, start the service, check `/healthz`.
2. Follow `deploy/lldap-portal-account.md`.
3. On LXC 102 run the `freeradius-switch.sh` command that `install.sh` printed, first with
   `SKIP_RESTART=1` in front (checks only), then again without it to apply.
4. Apply `/etc/portal/generated/mikrotik-hotspot.rsc` on the router, upload
   `/etc/portal/generated/hotspot-login.html` as `hotspot/login.html`, and add
   `/etc/portal/generated/Caddyfile-portal.snippet` to Caddy.
5. Test: one guest login, one sign-up and approval, one admin disconnect, then the offline test.

## What is in the package

| Path | Purpose |
| --- | --- |
| `app/main.py` | All routes: login, guest, sign-up, RADIUS callbacks, admin pages |
| `app/directory.py` | LLDAP access (LDAP bind, GraphQL) and the optional Navidrome call |
| `app/services.py` | Staged approval of sign-ups, hourly clean-up |
| `app/routeros.py` | Optional router REST call to disconnect a session |
| `app/db.py`, `security.py`, `config.py` | SQLite schema, validation and limits, settings |
| `app/templates/` | Login, admin and member pages (no external files) |
| `deploy/install.sh` | Installs the app, creates the settings file with new secrets, runs `render.sh` |
| `deploy/render.sh` | Fills the router and Caddy templates from `portal.env` into `/etc/portal/generated/` |
| `deploy/portal.env.example` | Every setting, with the values from the design. The only place to set addresses |
| `deploy/portal.service` | systemd unit (listens on port 80) |
| `deploy/freeradius-switch.sh` | Switches FreeRADIUS from test users to the portal |
| `deploy/freeradius-rest`, `freeradius-site-media` | FreeRADIUS module and site used by that script |
| `deploy/Caddyfile-portal.snippet` | Template: HTTPS for the admin pages in Caddy |
| `deploy/mikrotik-hotspot.rsc`, `hotspot-login.html` | Templates: router Hotspot settings (PAP login, user profiles, walled garden) and the redirect page |
| `deploy/lldap-portal-account.md` | Rights the portal account needs in LLDAP |
| `tests/` | 44 tests, no network needed |

## Addresses

Every address is set once, in `/etc/portal/portal.env`. `RADIUS_CLIENT_IP`, `ADMIN_NETS` and
`TRUSTED_PROXIES` have no built-in defaults: the portal refuses to start without them, so it
never trusts a machine by accident on a different network. The router redirect page, the router
script and the Caddy snippet are templates; `install.sh` (or `bash deploy/render.sh` after a change)
writes copies with your addresses to `/etc/portal/generated/`.

The router sends phones to the portal by IP address on purpose: before login, a phone may use
its own encrypted DNS and fail to resolve local names, while an IP always works and is easy to
allow in the walled garden.

## Admin access

Admin pages open only at **https://portal.media.lan/admin** (through Caddy). Requests sent
straight to the portal address (`http://<PORTAL_ADDRESS>/admin`) are refused, and the admin session cookie is sent
only over HTTPS (`ADMIN_VIA_PROXY=1`, `COOKIE_SECURE=1` in `portal.env`).

Deleting a user or changing their internet access disconnects their live Wi-Fi sessions
once `ROUTER_URL` and `ROUTER_PASS` are set; until then the change applies at their next login.

## Run the tests

    python3 -m venv venv && venv/bin/pip install -r requirements-dev.txt
    PORTAL_TESTING=1 venv/bin/python -m pytest -q


## Member portal (Phase 5)

After a successful member Wi-Fi login, the Hotspot handoff sends the browser to the HTTPS member portal using a short-lived, single-use ticket. The portal exchanges that ticket for its own Secure/HttpOnly session; it does not reuse the RADIUS password or Hotspot token. Current LLDAP groups are checked again on member-page requests. Guests continue to use the separate guest landing page.

Set `MEMBER_PORTAL_URL=https://portal.media.lan` in `/etc/portal/portal.env`. Optional `JELLYFIN_URL`, `IMMICH_URL`, `NAVIDROME_URL`, `NEXTCLOUD_URL` and `KAVITA_URL` values publish those links on the member page; blank values stay hidden. Add the generated Caddy snippet to Caddy and reload it. Each media application retains its own authentication and authorization; the catalogue does not create SSO or provision accounts.

The dashboard lists live RADIUS-accounted sessions and can request a disconnect for a member's own device through the existing RouterOS integration. This requires `ROUTER_URL` and `ROUTER_PASS` to be configured. Session counters and disconnect state depend on timely RADIUS accounting from the router.
