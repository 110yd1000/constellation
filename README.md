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
4. Turn on HTTPS for the login pages (see below). Do this before step 5 on an open Wi-Fi network,
   or passwords cross the air unencrypted.
5. Apply `/etc/portal/generated/mikrotik-hotspot.rsc` on the router, upload
   `/etc/portal/generated/hotspot-login.html` as `hotspot/login.html`, and add
   `/etc/portal/generated/Caddyfile-portal.snippet` to Caddy in LXC 101.
6. Test: one guest login, one sign-up and approval, one admin disconnect, then the offline test.
   Also check the two items under "Check on the real hardware".

## HTTPS for the login pages

The Wi-Fi is open, so the login and sign-up pages must use HTTPS with a certificate that phones
trust without installing anything. The portal uses a free Let's Encrypt certificate for
`portal.webmart.one`, proven through a DNS record at Cloudflare. Nothing has to be reachable from
the internet; LXC 103 needs only outbound HTTPS (over the LTE link) to Let's Encrypt and Cloudflare.

1. At Cloudflare, create an API token with **Zone > DNS > Edit** on the `webmart.one` zone only.
2. On LXC 103, as root:

        PUBLIC_URL=https://portal.webmart.one CF_API_TOKEN=<token> LE_EMAIL=<your email> \
            bash deploy/https-setup.sh

   It installs certbot, gets the certificate, sets up automatic renewal (`certbot.timer`, with a hook
   that copies the new certificate to Caddy and reloads it), and only then writes `PUBLIC_URL` to
   `portal.env`, so phones are never sent to an HTTPS address that cannot open yet. The token is
   stored in `/etc/letsencrypt/cloudflare-portal.ini` (readable by root only) and nowhere else.
3. Apply the regenerated router files (step 5 above). The router script adds a local DNS entry
   `portal.webmart.one -> PORTAL_ADDRESS`, and the redirect page now sends phones to
   `https://portal.webmart.one/`.
4. Optional: add the same A record at Cloudflare (DNS only, not proxied) so admins on Tailscale
   can use the name too. Check renewal with `certbot renew --dry-run`.

**Renewal needs internet.** Phones check the certificate offline, and the router answers the name
locally, so the login pages stay secure with the LTE link down. Renewal is the one online step:
certbot tries twice a day and renews with about 30 days left, so an outage longer than that can let
the certificate expire, and phones then show a security warning at login. The admin pages show a
banner when fewer than 21 days remain (`CERT_WARN_DAYS`), when the certificate has expired, or when
the portal cannot read it (`CERT_FILE`, default `/etc/caddy/certs/portal.crt`). Installs set up
before this banner existed: run `https-setup.sh` once more so the portal can read that folder.

How it fits together on LXC 103: Caddy listens on port 80 (the router's fallback, FreeRADIUS calls,
the CA download) and on 443 for `portal.webmart.one`; the app listens only on `127.0.0.1:8080`.
On plain HTTP the portal redirects the login, sign-up, welcome and admin pages to HTTPS. The
one-time login token is handed to the router (`http://10.20.1.1/login`, which only the router
can serve) as a link rather than a form, so phones show no "insecure form" warning; it is valid
once, for 60 seconds, and only for that phone's MAC address.

After login, members land on their dashboard (see "Member portal" below) and guests on
`https://portal.webmart.one/welcome`, which confirms they are online and explains how to install
the CA certificate from a real browser (the Wi-Fi sign-in window cannot install it).

## Check on the real hardware

- **Router login by link.** The handoff uses a GET request to the router's login page. If the router
  refuses it, set `HANDOFF_METHOD=post` in `portal.env` and restart the portal (phones then show a
  one-time "send anyway" warning).
- **Phones with private DNS.** The name `portal.webmart.one` is answered by the router. Check one
  Android phone with Private DNS set to a hostname and one iPhone; if either cannot open the page,
  add the Cloudflare A record from step 4.

## Single sign-on for the media apps (Authelia)

Members sign in once at `https://auth.webmart.one` with their LLDAP username and password, and
every app under `*.webmart.one` (watch, music, photos, books, audiobooks) then opens without
another login. Authelia runs on LXC 102 next to LLDAP; Caddy on LXC 101 asks it about every
request to an app site. Members of `media_members` and `media_admin` get in, with a password only
(no second factor); everyone else gets a short "This account cannot open the media apps" page.
Removing someone from both groups locks them out within 5 minutes, even if they are signed in.

This step sets up the sign-in service only; the app sites are added in the next steps.

1. **LLDAP account.** Follow `sso/lldap-authelia-account.md` (user `authelia`, in
   `lldap_strict_readonly` only).
2. **Settings.** Copy `sso/sso.env.example` to `/etc/authelia/sso.env` on LXC 102 and to
   `/etc/caddy/sso.env` on LXC 101, and check the addresses. The file holds no secrets.
3. **LXC 102, as root:** `SSO_LDAP_PASSWORD=<password from step 1> bash sso/authelia-setup.sh`.
   It installs Authelia 4.39.28 (checksum checked), creates its secrets once in
   `/etc/authelia/secrets/` (readable by root and the `authelia` user only, never replaced on a
   re-run), checks the settings, starts the service and waits for it to answer.
4. **LXC 101, as root:** `CF_API_TOKEN=<token> LE_EMAIL=<your email> bash sso/wildcard-cert.sh`.
   The token is the same kind as for the portal (**Zone > DNS > Edit** on `webmart.one` only); it is
   stored in `/etc/letsencrypt/cloudflare-sso.ini`, readable by root only. Add the line it prints
   (`import /etc/caddy/sso/Caddyfile-sso.snippet`) to the top of `/etc/caddy/Caddyfile` and run it
   once more; it then checks and reloads Caddy. Renewal works like the portal's (about 30 days
   ahead, needs internet).
5. **Router:** apply `/etc/authelia/generated/mikrotik-sso.rsc` (copy it from LXC 102). It points
   each app name at Caddy on LXC 101.
6. **Test:** open `https://auth.webmart.one` on a phone on the Wi-Fi and sign in as a member.

Offline, sign-in keeps working: Authelia, LLDAP and Caddy are all on the LAN, the router answers the
names, and phones check the certificate without internet. Only certificate renewal needs the LTE
link.

How the next steps use it: each app site in Caddy gets `import sso_tls` and, inside a `route`,
`import sso` before `reverse_proxy`. Paths that apps use with their own logins (the Subsonic API
for music players, for example) go in an earlier `route` with `import sso_strip`, which removes any
identity headers a client might send. See the comments in `sso/Caddyfile-sso.snippet`.

Tested with LLDAP 0.6.3, Authelia 4.39.28 and Caddy 2.6.4, 2.7.6 and 2.10.2.

Check on the real hardware: Authelia's systemd sandboxing may need **nesting** enabled on the
LXC 102 container in Proxmox (Options > Features). If the service will not start, look at
`journalctl -u authelia` first. `IPAddressAllow` in the drop-in may be ignored inside an LXC; the
LXC 102 firewall should then allow port 9091 from LXC 101 only.

## Upgrading an existing install

Run `bash deploy/install.sh` again. It stops the portal, installs Caddy, moves the app to
`127.0.0.1:8080`, writes `/etc/caddy/Caddyfile` (the package's sample is kept as
`Caddyfile.orig`), and clears the old `LANDING_MEMBER`/`LANDING_GUEST` values
(`https://test.media.lan`, `https://guest.media.lan`) and the default `MEMBER_PORTAL_URL`, so
guests land on the welcome page and members on the dashboard at the HTTPS name. Then run `https-setup.sh`.

## What is in the package

| Path | Purpose |
| --- | --- |
| `app/main.py` | All routes: login, guest, sign-up, RADIUS callbacks, admin pages |
| `app/directory.py` | LLDAP access (LDAP bind, GraphQL) and the optional Navidrome call |
| `app/services.py` | Staged approval of sign-ups, hourly clean-up |
| `app/routeros.py` | Optional router REST call to disconnect a session |
| `app/db.py`, `security.py`, `config.py` | SQLite schema, validation and limits, settings |
| `app/templates/` | Login, admin and member pages (no external files, so they work before login) |
| `deploy/install.sh` | Installs the app and Caddy, creates the settings file with new secrets, runs `caddy-apply.sh` |
| `deploy/https-setup.sh` | Gets the Let's Encrypt certificate through Cloudflare DNS and switches the portal to HTTPS |
| `deploy/caddy-apply.sh` | Writes `/etc/caddy/Caddyfile` on LXC 103 from `portal.env` and reloads Caddy |
| `deploy/render.sh` | Fills the router and Caddy templates from `portal.env` into `/etc/portal/generated/` |
| `deploy/portal.env.example` | Every setting, with the values from the design. The only place to set addresses |
| `deploy/portal.service` | systemd unit (listens on `127.0.0.1:8080`, behind Caddy) |
| `deploy/freeradius-switch.sh` | Switches FreeRADIUS from test users to the portal |
| `deploy/freeradius-rest`, `freeradius-site-media` | FreeRADIUS module and site used by that script |
| `deploy/Caddyfile-lxc103` | Template: Caddy on the portal machine (port 80, and HTTPS once there is a certificate) |
| `deploy/Caddyfile-portal.snippet` | Template: HTTPS for the admin pages in Caddy on LXC 101 |
| `deploy/mikrotik-hotspot.rsc`, `hotspot-login.html` | Templates: router Hotspot settings (PAP login, user profiles, walled garden) and the redirect page |
| `deploy/lldap-portal-account.md` | Rights the portal account needs in LLDAP |
| `sso/authelia-setup.sh` | Installs Authelia (pinned version, checksum checked) on LXC 102 with its secrets and settings |
| `sso/wildcard-cert.sh` | Gets the `*.webmart.one` certificate through Cloudflare DNS on LXC 101 and installs the Caddy snippet |
| `sso/render.sh`, `sso/sso.env.example` | SSO settings (no secrets) and the script that fills the SSO templates from them |
| `sso/authelia-configuration.yml`, `authelia.override.conf` | Templates: Authelia settings and its systemd drop-in |
| `sso/Caddyfile-sso.snippet`, `mikrotik-sso.rsc` | Templates: Caddy sign-in check for the app sites, and router DNS names for them |
| `sso/lldap-authelia-account.md` | The read-only LLDAP account Authelia needs |
| `tests/` | 111 tests, no network needed |

## Addresses

Every address is set once, in `/etc/portal/portal.env`. `RADIUS_CLIENT_IP`, `ADMIN_NETS` and
`TRUSTED_PROXIES` have no built-in defaults: the portal refuses to start without them, so it
never trusts a machine by accident on a different network. The router redirect page, the router
script and the Caddy snippet are templates; `install.sh` (or `bash deploy/render.sh` after a change)
writes copies with your addresses to `/etc/portal/generated/`.

Until HTTPS is set up, the router sends phones to the portal by IP address. Once `PUBLIC_URL` is set,
it sends them to that name instead, which the router itself resolves to `PORTAL_ADDRESS`; the
walled garden allows the portal's IP, so HTTPS works before login.

## Admin access

Admin access is checked against LLDAP on every admin page, so removing someone from `media_admin` (or suspending them) ends their admin session at once. Admin pages open only over HTTPS: **https://portal.webmart.one/admin** once HTTPS is set up, or **https://portal.media.lan/admin** through Caddy in LXC 101. Requests sent
straight to the portal address (`http://<PORTAL_ADDRESS>/admin`) are refused, and the admin session cookie is sent
only over HTTPS (`ADMIN_VIA_PROXY=1`, `COOKIE_SECURE=1` in `portal.env`).

Deleting a user or changing their internet access disconnects their live Wi-Fi sessions
once `ROUTER_URL` and `ROUTER_PASS` are set; until then the change applies at their next login.

## Run the tests

    python3 -m venv venv && venv/bin/pip install -r requirements-dev.txt
    PORTAL_TESTING=1 venv/bin/python -m pytest -q


## Member portal (Phase 5)

After a successful member Wi-Fi login, the Hotspot handoff sends the browser to the HTTPS member portal using a short-lived, single-use ticket. The portal exchanges that ticket for its own Secure/HttpOnly session; it does not reuse the RADIUS password or Hotspot token. Current LLDAP groups are checked again on member-page requests. Guests land on the portal's own welcome page (`/welcome`).

`MEMBER_PORTAL_URL` can stay empty: the dashboard then uses `PUBLIC_URL` once HTTPS is set up (a publicly trusted certificate, so no warning on a phone without the media CA), and `https://portal.media.lan` through Caddy in LXC 101 before that. Optional `JELLYFIN_URL`, `NAVIDROME_URL`, `AUDIOBOOKSHELF_URL`, `KAVITA_URL`, `IMMICH_URL` and `NEXTCLOUD_URL` values publish those apps on the member page, in that order; blank values stay hidden. `NAVIDROME_URL` is also the address used to create Navidrome accounts on approval, so it can be the `https://….media.lan` address members open (the portal trusts the media CA in `CA_FILE` for that call). `GUEST_JELLYFIN_URL` adds an "Open Jellyfin" button to the guests' welcome page; the guest library and how guests sign in to it are set up in Jellyfin. Add the generated Caddy snippet to Caddy and reload it. Each media application retains its own authentication and authorization; the catalogue does not create SSO or provision accounts.

Members who are already online (so the router no longer shows them the Wi-Fi login page) sign in at `/member/login` with their LLDAP username and password; the same lockout as the Wi-Fi login applies. Signing out of the member page does not affect the Wi-Fi connection, and the member and admin pages keep separate sign-ins in the same browser.

The dashboard lists live RADIUS-accounted sessions and can request a disconnect for a member's own device through the existing RouterOS integration. The device making the request is marked "(this device)", and disconnecting it asks for confirmation first, because it ends that device's Wi-Fi access. This requires `ROUTER_URL` and `ROUTER_PASS` to be configured. Session counters and disconnect state depend on timely RADIUS accounting from the router.
