# Media LAN captive portal

FastAPI service for LXC 103 (10.20.0.31 in the design; set `PORTAL_ADDRESS`). It serves the login, guest and sign-up pages,
decides every Wi-Fi login for FreeRADIUS, records usage from the router, and gives the
administrator pages to approve sign-ups, manage users and disconnect sessions.
The router keeps no user data; the portal and LLDAP hold all of it. The member portal provides a service catalogue and per-device session controls.

## Install (inside LXC 103, as root)

    git clone https://github.com/110yd1000/constellation.git portal && cd portal
    bash deploy/install.sh

Then, in this order:

1. Set `LDAP_BIND_PASSWORD`, copy the CA file to `/etc/portal/ca.crt`, start the service, check `/healthz`.
2. Follow `deploy/lldap-portal-account.md`.
3. On LXC 102 run the `freeradius-switch.sh` command that `install.sh` printed, first with
   `SKIP_RESTART=1` in front (checks only), then again without it to apply.
4. Turn on HTTPS for the login pages (see below). Do this before step 5 on an open Wi-Fi network,
   or passwords cross the air unencrypted.
5. Apply `/etc/portal/generated/mikrotik-hotspot.rsc` on the router (upload it, then
   `/import file-name=mikrotik-hotspot.rsc`; see "Access tiers"), upload
   `/etc/portal/generated/hotspot-login.html` as `hotspot/login.html`, and add
   `/etc/portal/generated/Caddyfile-portal.snippet` to Caddy in LXC 101.
6. Test: one guest login, one sign-up and approval, one admin disconnect, then the offline test.
   Also check the items under "Check on the real hardware", and make the router settings under
   "Router settings the script does not make" below.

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

## Router settings the script does not make

`mikrotik-hotspot.rsc` creates things with placeholder values the first time it runs and then keeps
whatever you set, so set these once on the router right after the first import:

- **RADIUS secret.** It must equal the secret for the router's address in FreeRADIUS's `clients.conf`
  on LXC 102 (the same one your router used before, if you had one). On the router:
  `/radius set [find comment="media portal"] secret="<the secret>"`. Until then nobody can log in.
- **Router password for the portal.** The script creates the user `portal` with the password
  `CHANGE-ME`. Change it: `/user set portal password="<new>"`, and put the same value in `ROUTER_PASS`
  in `portal.env`. The user can only sign in from the portal's address.
- **Certificate for the router's REST address.** `ROUTER_URL` is an https address, and the router's
  `www-ssl` service needs a certificate, for example:
  `/certificate add name=portal-api common-name=router.lan days-valid=3650 key-usage=tls-server` then
  `/certificate sign portal-api` and `/ip service set www-ssl certificate=portal-api`. The script
  limits `www-ssl` to the portal's address.
- **Your admin laptop.** `ADMIN_NETS` opens the LAN to those addresses by address alone. Give the
  admin laptop a fixed address and a bypass binding by its MAC
  (`/ip hotspot ip-binding add mac-address=<mac> address=<ip> type=bypassed`), so another device
  cannot use that address.
- **Fasttrack.** The script accepts replies to Wi-Fi clients ahead of any fasttrack rule, so a kick,
  logout or suspension also stops a stream that is already running. Verify it (see below).
- Importing the script removes its old rules and then adds the new ones, which takes a moment. If it
  stops with an error part-way, import it again before leaving the router.

## Check on the real hardware

- **Streams stop on logout.** Play a video from Jellyfin on a phone, then suspend that person (or use
  Disconnect). The video must stop within a minute or so. If it keeps playing, a fasttrack rule is
  still taking the connection: `/ip firewall filter print where action=fasttrack-connection`, and
  limit it with `src-address=!<HOTSPOT_NET> dst-address=!<HOTSPOT_NET>`.
- **Before login.** From a phone that has not logged in, only the portal's pages open. Check that
  the portal machine's other ports are not reachable (for example SSH, `nc -vz <portal> 22` from a
  connected-but-not-logged-in laptop).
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

This step sets up the sign-in service only; the app sites follow below.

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

## Media apps on LXC 104 (single sign-on, step 2)

Jellyfin, Navidrome, Kavita and Audiobookshelf run in Docker on LXC 104 (`APPS_ADDRESS`, default
10.20.0.41), one compose file, behind Caddy on LXC 101. Each app keeps working with its phone and TV
apps, so not every app uses the browser sign-in the same way:

| Site | App | How members sign in |
| --- | --- | --- |
| `https://music.webmart.one` | Navidrome | Already signed in through Authelia: the web player opens straight away. Music apps (Subsonic) use the media username and password, which the portal sets when it approves a member. |
| `https://books.webmart.one` | Kavita | Opens the Authelia sign-in by itself (OpenID Connect); the account is made on first sign-in. Authelia shows an "Accept" screen on each new sign-in to Kavita (about once a week per device), because Kavita asks to stay signed in. |
| `https://audiobooks.webmart.one` | Audiobookshelf | "Login with Authelia" (OpenID Connect), also in its phone app; the account is made on first sign-in. |
| `https://watch.webmart.one` | Jellyfin | Media username and password, checked in LLDAP by the LDAP plugin (works in every TV and phone app). `media_admin` members are Jellyfin admins. |

Only members of `media_members` and `media_admin` get in anywhere. Every app also has a local
`admin` account (password in `/etc/media-apps/secrets/admin_password`) that works without LLDAP or
Authelia; `apps-setup.sh` creates these as soon as each app starts, before Caddy sends anyone to it,
so no visitor can claim an app (keep LXC 104's own address closed to the Wi-Fi, as the router's
access tiers do).

1. **Proxmox:** LXC 104 needs **nesting** and **keyctl** (Options > Features) for Docker. For GPU
   transcoding, pass `/dev/dri` from the host into LXC 104 (see "GPU transcoding" below; the setup
   script uses it when present).
   The media files go in `MEDIA_DIR` (default `/srv/media`, subfolders `movies`, `tv`, `music`,
   `books`, `audiobooks`); the apps only read them.
2. **LXC 102:** run `sso/authelia-setup.sh` again (with the updated `sso.env`, which now has
   `APPS_ADDRESS`). It adds the Kavita and Audiobookshelf sign-in clients and keeps every existing
   secret. The client secrets are written to `/etc/authelia/secrets/oidc-clients.env`.
3. **LLDAP:** create the read-only `jellyfin` account (`apps/lldap-jellyfin-account.md`).
4. **LXC 104, as root:** copy `apps/apps.env.example` to `/etc/media-apps/apps.env` and check it.
   Copy the client secrets across from the Proxmox host:

        pct pull 102 /etc/authelia/secrets/oidc-clients.env /root/oidc-clients.env
        pct push 104 /root/oidc-clients.env /etc/media-apps/oidc-clients.env --perms 400
        rm /root/oidc-clients.env

   Then run `JELLYFIN_LDAP_PASSWORD=<password from step 3> bash apps/apps-setup.sh`. It installs
   Docker, pulls the pinned images (a wrong version stops it before anything changes), starts the
   apps, creates the `admin` accounts, installs and sets up the Jellyfin LDAP plugin, and switches on
   Kavita's and Audiobookshelf's sign-in. Running it again is safe; run it again after adding
   libraries in Kavita, so new members get them.
5. **LXC 101:** add `import /etc/caddy/sso/Caddyfile-apps.snippet` on the line below the sso import
   and run `sso/wildcard-cert.sh` again.
6. **Router:** apply `mikrotik-sso.rsc` again if you changed `APP_HOSTS`.
7. **Portal (LXC 103):** set `NAVIDROME_URL=https://music.webmart.one`,
   `NAVIDROME_API_URL=http://10.20.0.41:4533`, `NAVIDROME_ADMIN=admin` and `NAVIDROME_PASS` (the
   admin password above), plus `JELLYFIN_URL`, `KAVITA_URL` and `AUDIOBOOKSHELF_URL` for the member
   page, and restart the portal. Members approved from now on get a Navidrome password; members
   approved earlier have one made by Navidrome on their first web visit, and need an admin password
   reset in the portal before a music app can sign in (step 4 of the plan makes resets update Navidrome).
8. **Test:** on a phone, open each site as a member, then as an account in neither group (refused).

Navidrome believes the signed-in name only when it comes from Caddy's address (`PROXY_ADDRESS`), and
Caddy removes any such name a client sends, including on the music-app path. The apps run with host
networking so they see real addresses. Optionally, let only LXC 101 and LXC 103 reach ports 8096,
4533, 5000 and 13378 on LXC 104 (Proxmox firewall); nothing breaks without it, members just should not
use the plain addresses.

Tested with LLDAP 0.6.3, Authelia 4.39.28, Caddy 2.6.4, Navidrome 0.65.0, Kavita 0.9.1.4 and
Audiobookshelf 2.38.0 (sign-in through Authelia in a phone browser, refused for accounts in neither
group, a fresh install twice in a row). Jellyfin 12.4 could not be run here: its LDAP settings were
checked against LLDAP and its setup steps against a stand-in, so check one member sign-in and one
admin sign-in in Jellyfin first. Check on the real hardware: the Docker image tags in `apps.env`
(`jellyfin/jellyfin:12.4` especially) and that GPU transcoding shows in Jellyfin's dashboard.


### Guest access in Jellyfin

`apps-setup.sh` also makes a **Guest** library (the `guest` folder in `MEDIA_DIR`, which it creates) and a `guest`
account in Jellyfin that can only watch that library: it cannot download, delete, convert, manage anything or
see the other libraries, and is hidden from the sign-in page. Put what guests may watch in `/srv/media/guest`
(copy or hard-link files; the apps see media read-only). The account's password is public on purpose: the portal
shows it to guests on their welcome page. Set it in `apps.env` (`GUEST_JELLYFIN_USER`, `GUEST_JELLYFIN_PASSWORD`;
an empty password means no guest account) and put the same two values in `portal.env` on LXC 103. Running the
script again fixes the password and rights if someone changed them. Do not create an LLDAP user called `guest`:
Jellyfin would then have two accounts with that name. Members and admins see the Guest library too.

### GPU transcoding

`apps-setup.sh` adds `docker-compose.gpu.yml` when `/dev/dri/renderD128` exists in LXC 104, and
says at the end whether it found it. To give LXC 104 the host's Intel or AMD GPU, on the Proxmox host add to
`/etc/pve/lxc/104.conf` (check the numbers with `ls -l /dev/dri` on the host):

    lxc.cgroup2.devices.allow: c 226:* rwm
    lxc.mount.entry: /dev/dri dev/dri none bind,optional,create=dir

Restart LXC 104 and run `apps-setup.sh` again. Then, in Jellyfin, Dashboard > Playback >
Transcoding: choose "Video Acceleration API (VAAPI)" (or Intel QuickSync) with device
`/dev/dri/renderD128`. A film played at a lower quality should then show low CPU use in `top`.
Without a GPU everything works; transcoding just uses the CPU.

## Photos on LXC 105 (single sign-on, step 3)

Immich (photos and videos) runs in Docker on its own LXC 105 (`IMMICH_ADDRESS`, default 10.20.0.51),
behind Caddy on LXC 101 at `https://photos.webmart.one`. Members sign in with "Sign in with
Authelia" on the web page and in Immich's phone app (enter the server address
`https://photos.webmart.one`, then use the same button). Only members of `media_members` and
`media_admin` get in; Authelia refuses everyone else. An Immich account is made on a member's first
sign-in, and holds that member's own photos only. The local administrator (`ADMIN_EMAIL`, password in
`/etc/immich/secrets/admin_password`) works without Authelia and signs in at
`https://photos.webmart.one/auth/login?autoLaunch=0`. Its address deliberately ends in `.invalid`:
Immich links a single-sign-on login to the account with the same address, so no real person may
share it. `media_admin` members are ordinary Immich users; give them admin rights inside Immich if you want.

1. **Proxmox:** create LXC 105 (Debian, **nesting** and **keyctl** on, about 4 GB RAM and 2 cores; more for big
   libraries) with its own disk space for photos. The database must be on local disk.
2. **Settings:** add `IMMICH_ADDRESS=10.20.0.51` to `sso.env` on LXC 101 and LXC 102 (`photos` is already
   in `APP_HOSTS`). On LXC 102 run `sso/authelia-setup.sh` again: it adds the Immich sign-in client and keeps
   every secret.
3. **LXC 105, as root:** copy `immich/immich.env.example` to `/etc/immich/immich.env` and check it. Copy the
   sign-in secrets across from the Proxmox host:

        pct pull 102 /etc/authelia/secrets/oidc-clients.env /root/oidc-clients.env
        pct push 105 /root/oidc-clients.env /etc/immich/oidc-clients.env --perms 400
        rm /root/oidc-clients.env

   Then run `bash immich/immich-setup.sh`. It installs Docker, pulls the pinned images (a wrong version
   stops it before anything changes), starts Immich, creates the administrator and switches on the sign-in.
   LXC 105 must use the router as its DNS server: Immich reads `https://auth.webmart.one` itself, and the
   script stops with a hint if it cannot. Running it again is safe.
4. **LXC 101:** apply the updated `Caddyfile-apps.snippet` (`sso/wildcard-cert.sh` again, then reload Caddy).
5. **Portal (LXC 103):** set `IMMICH_URL=https://photos.webmart.one` for the member page and restart it.
6. **Test:** on a phone, open the site as a member, then as an account in neither group (refused), then
   sign in from the Immich app.

Immich downloads its face and search models from the internet the first time it needs them (with the
first uploads), so make those while the LTE link is up; after that it runs offline. The update check and the world map (which loads tiles from the internet) are switched off.
Photos are stored in `UPLOAD_LOCATION`: back it up, and `DB_DATA_LOCATION` with it. Optionally let only LXC 101
reach port 2283 on LXC 105 (Proxmox firewall); the router's access tiers already keep it from Wi-Fi guests.

Not tested here: Immich itself (its images could not be run in this environment). The setup was
checked against a stand-in for its API, the compose file with `docker compose config`, and the Authelia
settings with `authelia validate-config`. Check on the real hardware: one member sign-in on the web, one in
the phone app, the pinned versions in `immich.env`, and that the first photo upload shows up.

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
| `apps/apps-setup.sh`, `configure_apps.py` | LXC 104: installs Docker and the four apps, creates their admin accounts and sign-in settings |
| `apps/docker-compose.yml`, `docker-compose.gpu.yml`, `apps.env.example` | The app stack (pinned versions), GPU addition, and its settings |
| `apps/lldap-jellyfin-account.md` | The read-only LLDAP account Jellyfin needs |
| `sso/Caddyfile-apps.snippet` | Template: the five app sites (including photos) in Caddy on LXC 101 |
| `immich/immich-setup.sh`, `configure_immich.py` | LXC 105: installs Docker and Immich, creates its admin account and sign-in settings |
| `immich/docker-compose.yml`, `immich.env.example` | The Immich stack (pinned versions) and its settings |
| `tests/` | 199 tests, no network needed |

## Addresses

Every address is set once, in `/etc/portal/portal.env`. `RADIUS_CLIENT_IP`, `ADMIN_NETS` and
`TRUSTED_PROXIES` have no built-in defaults: the portal refuses to start without them, so it
never trusts a machine by accident on a different network. The router redirect page, the router
script and the Caddy snippet are templates; `install.sh` (or `bash deploy/render.sh` after a change)
writes copies with your addresses to `/etc/portal/generated/`.

Until HTTPS is set up, the router sends phones to the portal by IP address. Once `PUBLIC_URL` is set,
it sends them to that name instead, which the router itself resolves to `PORTAL_ADDRESS`; the
walled garden allows the portal's IP, so HTTPS works before login.

## Access tiers

The portal decides each Wi-Fi login's tier from the person's LLDAP groups (and suspensions) and sends
it to the router with the login, together with its time limit and, for the internet tier, its speed
limit. The router script (`mikrotik-hotspot.rsc`) only turns the tier into network access:

| Tier | Who | Reaches from the Wi-Fi |
| --- | --- | --- |
| guest | guest logins | the portal and the app sites (HTTP and HTTPS); the apps refuse guests except the guest Jellyfin account |
| member | `media_members` | the portal and the app sites |
| internet | `media_internet` | the same, plus the internet (not the LAN machines) |
| admin | `media_admin`, and the `ADMIN_NETS` devices | everything |

"The app sites" means `PORTAL_ADDRESS` and the `TRUSTED_PROXIES` (Caddy on LXC 101), ports 80 and
443. Everything else from `HOTSPOT_NET` (default `10.20.1.0/24`) is dropped, so the app containers'
own ports on LXC 104 are closed to the Wi-Fi. Each hotspot user profile adds the device's address to
an address list (`media-guest`, `media-member`, `media-internet`, `media-admin`) while it is logged
in; the rules sit in their own firewall chain, `media-tiers`, entered from the top of the forward
chain. A device that is not logged in (or was disconnected) has no tier, and the router drops its traffic even on connections that were already open. Changing someone's group takes effect at their next login, or at once when the portal
disconnects them (needs `ROUTER_URL` and `ROUTER_PASS`).

Suspending a member also locks their Navidrome password; unsuspending restores it. For members approved before this was tracked, the portal cannot know their old music-app password, so after unsuspending, reset their password in the portal.

Apply it with `/import file-name=mikrotik-hotspot.rsc` (pasting it line by line loses its
variables). Importing it again after changing `portal.env` and running `deploy/render.sh` is safe: it
replaces its own rules and lists and keeps the RADIUS secret and the `portal` user's password.
Check on the router:

    /ip firewall filter print where comment~"media tiers"
    /ip firewall address-list print where list~"media-"

Then, from a phone: as a member, an app site opens but `https://example.com` does not; as an
internet-tier member, both open.

## Admin access

Admin access is checked against LLDAP on every admin page, so removing someone from `media_admin` (or suspending them) ends their admin session at once. Admin pages open only over HTTPS: **https://portal.webmart.one/admin** once HTTPS is set up, or **https://portal.media.lan/admin** through Caddy in LXC 101. Requests sent
straight to the portal address (`http://<PORTAL_ADDRESS>/admin`) are refused, and the admin session cookie is sent
only over HTTPS (`ADMIN_VIA_PROXY=1`, `COOKIE_SECURE=1` in `portal.env`).

Deleting a user or changing their internet access disconnects their live Wi-Fi sessions
once `ROUTER_URL` and `ROUTER_PASS` are set; until then the change applies at their next login.

The Users page protects the accounts the system itself relies on: `admin`, the portal's bind user and
anything in an `lldap_*` group (such as the `authelia` and `jellyfin` service accounts) show
"Service account" and cannot be deleted, suspended or reset there; change them in LLDAP. A suspended
person cannot be given internet access until they are restored, and cannot sign in even if the group
is added to them by hand. A password reset that reaches LLDAP but not Navidrome says so and is
recorded in the audit log. Sign-up requests left pending for 30 days are rejected like an admin would
reject them, which also removes the half-made LLDAP and Navidrome accounts; if that cleanup fails the
request stays pending and is tried again at the next daily run.

### Sign-up emails and the order of an approval

Immich and Kavita link a single-sign-on login to the existing app account with the same email. So
sign-up refuses addresses that can never be a real mailbox (`.invalid`, `.local`, `.lan`, `.localhost`,
`.test`, `.example`, `.internal`, `.home`, `.arpa`), which includes the Immich admin's default
`admin@immich.invalid`. For an admin address that looks real, list it in `PROTECTED_EMAILS`: the
approval page then warns "Do not approve unless you know this person". LLDAP itself allows each
address once, so two members cannot share one.

Approving a request runs: LLDAP user, password, Navidrome account, and only then the groups that open
every app. If a step fails, the request stays pending and the person is still locked out (their sign-in
says their request is waiting); press Approve again to continue from where it stopped.

### Suspending also ends open app sessions

LLDAP groups only stop *new* sign-ins; the apps keep their own sessions. So **Suspend** also asks
each app, through its admin API, to end them, and **Restore access** undoes what needs undoing:

| App | Suspend | Restore |
| --- | --- | --- |
| Jellyfin | logs out every device of that user | nothing (the LDAP filter lets them in again) |
| Kavita | removes the `Login` role, which Kavita checks on every request and which resets the session key | gives the `Login` role back |
| Audiobookshelf | sets the account inactive (checked on every request) | sets it active |
| Navidrome | locks the password (as before) | puts the saved password back |
| Immich | **cannot be done**: it has no admin call to end another person's sessions, and removing the account would delete their photos. An open Immich session lasts until it expires or they sign out; new sign-ins are already refused. | |

The page says which apps were signed out. If one could not be reached, the person is still suspended;
press Suspend again once it is back. If one cannot be re-enabled on Restore, they stay suspended
(sign-in refused) and Restore access can be pressed again. The portal uses the admin account that
`apps-setup.sh` made (`APPS_ADMIN`, `APPS_ADMIN_PASS`, or blank to use `NAVIDROME_ADMIN` and
`NAVIDROME_PASS`), at `JELLYFIN_URL`, `KAVITA_URL` and `AUDIOBOOKSHELF_URL` (or the `*_API_URL`
container addresses); an app with no address or no password is skipped. Kavita's `Login` role is
always given back on Restore, so an account an admin had deliberately kept without it gets it back.

## Run the tests

    python3 -m venv venv && venv/bin/pip install -r requirements-dev.txt
    PORTAL_TESTING=1 venv/bin/python -m pytest -q


## Member portal (Phase 5)

After a successful member Wi-Fi login, the Hotspot handoff sends the browser to the HTTPS member portal using a short-lived, single-use ticket. The portal exchanges that ticket for its own Secure/HttpOnly session; it does not reuse the RADIUS password or Hotspot token. Current LLDAP groups are checked again on member-page requests. Guests land on the portal's own welcome page (`/welcome`).

`MEMBER_PORTAL_URL` can stay empty: the dashboard then uses `PUBLIC_URL` once HTTPS is set up (a publicly trusted certificate, so no warning on a phone without the media CA), and `https://portal.media.lan` through Caddy in LXC 101 before that. Optional `JELLYFIN_URL`, `NAVIDROME_URL`, `AUDIOBOOKSHELF_URL`, `KAVITA_URL`, `IMMICH_URL` and `NEXTCLOUD_URL` values publish those apps on the member page, in that order; blank values stay hidden. Navidrome accounts are created on approval through `NAVIDROME_API_URL` (or `NAVIDROME_URL` when that is empty; the portal trusts the media CA in `CA_FILE` for that call). `APP_DOMAIN=webmart.one` fills every blank app link (watch., music., audiobooks., books., photos.) in one go; a URL set by hand wins. `GUEST_JELLYFIN_URL` adds an "Open Jellyfin" button to the guests' welcome page, with the guest user name and password when `GUEST_JELLYFIN_PASSWORD` is set (see "Guest access in Jellyfin"). Add the generated Caddy snippet to Caddy and reload it. How members sign in to each app (single sign-on through Authelia, or LDAP for Jellyfin) is described under "Single sign-on for the media apps" and "Media apps on LXC 104".

Members who are already online (so the router no longer shows them the Wi-Fi login page) sign in at `/member/login` with their LLDAP username and password; the same lockout as the Wi-Fi login applies. Signing out of the member page does not affect the Wi-Fi connection, and the member and admin pages keep separate sign-ins in the same browser.

The dashboard lists live RADIUS-accounted sessions and can request a disconnect for a member's own device through the existing RouterOS integration. The device making the request is marked "(this device)", and disconnecting it asks for confirmation first, because it ends that device's Wi-Fi access. This requires `ROUTER_URL` and `ROUTER_PASS` to be configured. Session counters and disconnect state depend on timely RADIUS accounting from the router.
