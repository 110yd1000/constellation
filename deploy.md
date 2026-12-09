# Deployment procedure: Webmart media LAN

## Overview

The system is five LXC containers on one Proxmox host, in this order: identity (102), Caddy (101), portal (103), router, then the apps (104) and photos (105). Each phase below ends with a check, and the next phase starts only when that check passes. Everything is installed from the `110yd1000/constellation` repo (`main`), and no secret is ever committed.

**What each part does**

- **LXC 102** holds LLDAP (users and groups), FreeRADIUS (Wi-Fi logins, calling the portal) and Authelia (single sign-on).
- **LXC 101** runs Caddy with the `*.webmart.one` certificate and sends each app name to its container after Authelia approves.
- **LXC 103** runs the captive portal: sign-up, approval, login decisions, tiers, admin pages.
- **The MikroTik router** runs the hotspot, answers the app names locally and enforces the access tiers.
- **LXC 104** runs Jellyfin, Navidrome, Kavita and Audiobookshelf in Docker; **LXC 105** runs Immich in Docker.

**Rules that hold through every phase**

- Work as root inside each container, and from the Proxmox host shell only for `pct` commands.
- Secrets are created once by the scripts and never replaced. Re-running a script is safe.
- The Cloudflare token is typed on the command line only for the run, and the scripts store it in a root-only file.
- Turn on HTTPS (Phase 4) before the router sends Wi-Fi phones to the portal (Phase 5). The Wi-Fi is open, so passwords would otherwise cross the air in clear text.
- Internet (the LTE link) is needed at install time, by Docker, Let's Encrypt and the Immich models. After that, only certificate renewal needs it.

## LXC allocation

The host is the HP EliteDesk 800 G4 Mini with 16 GB RAM, a 256 GB NVMe (Proxmox and container disks) and a 500 GB HDD (media). The sizes below use 12 GB of RAM and leave about 4 GB for Proxmox and its cache. They are starting values from the design, not measured; raise 104 first if transcoding is slow.

| CT | Name | Address | Cores | RAM | Root disk | Extra storage | Features | Runs |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 101 | proxy | 10.20.0.11 | 1 | 512 MB | 4 GB | none | none | Caddy, wildcard certificate |
| 102 | identity | 10.20.0.21 | 2 | 1 GB | 8 GB | none | nesting | LLDAP (3890, 17170), FreeRADIUS, Authelia (9091) |
| 103 | portal | 10.20.0.31 | 1 | 512 MB | 4 GB | none | none | Portal (127.0.0.1:8080) behind Caddy on 80 and 443 |
| 104 | apps | 10.20.0.41 | 4 | 6 GB | 16 GB | `/srv/media` on the HDD (bind mount, read only) and `/srv/apps` on the NVMe | nesting, keyctl, `/dev/dri` | Jellyfin 8096, Navidrome 4533, Kavita 5000, Audiobookshelf 13378 |
| 105 | photos | 10.20.0.51 | 2 | 4 GB | 8 GB | 60 GB or more for `/srv/immich` on the NVMe | nesting, keyctl | Immich 2283, Valkey, PostgreSQL |

Other values used throughout:

| Item | Value |
| --- | --- |
| Router, LAN side | 10.20.0.1 (static DNS for every app name) |
| Hotspot gateway and Wi-Fi network | 10.20.1.1, 10.20.1.0/24 |
| Admin laptop | 10.20.1.2, fixed, with a bypass binding (`ADMIN_NETS`) |
| Domain | `webmart.one`, DNS at Cloudflare |
| App names | `auth`, `portal`, `watch`, `music`, `photos`, `books`, `audiobooks` |
| LDAP base | `dc=media,dc=lan` |

Containers use Debian 12 and static addresses, with the router as their DNS server. LXC 105 must use the router for DNS, because Immich reads `https://auth.webmart.one` itself.

## Before you start

Gather these first; every phase uses them.

- [ ] Proxmox VE installed on the EliteDesk, with bridge `vmbr0` on the 10.20.0.0/24 LAN and the HDD formatted and mounted on the host (for example `/mnt/media`).
- [ ] A Debian 12 container template downloaded (`pveam update`, then `pveam download local debian-12-standard_12.7-1_amd64.tar.zst`; use the name `pveam available` shows).
- [ ] Router reachable at 10.20.0.1 with admin access, and a backup of its current config (`/export file=before-media`).
- [ ] Cloudflare token with **Zone > DNS > Edit** on `webmart.one` only. One token can serve the portal certificate and the wildcard certificate; keep it out of shell history by pasting it only into the command.
- [ ] An email address for Let's Encrypt (`LE_EMAIL`).
- [ ] LLDAP and FreeRADIUS already running on LXC 102 from the earlier phases, with the LLDAP admin password to hand. The repo does not install them.
- [ ] A RADIUS shared secret chosen for the router (it must match `clients.conf` on LXC 102) and a new router password for the `portal` user.
- [ ] A fixed address and MAC for the admin laptop.
- [ ] Media copied into `/mnt/media` as `movies`, `tv`, `music`, `books`, `audiobooks` and `guest`.
- [ ] The LTE link up for the whole install.

## Phase 1: Proxmox host and containers

Create all five containers now, so addresses and DNS exist before any service needs them. Run on the Proxmox host. Replace `local-lvm` and `local` with your storage names and set a root password when prompted (or add `--ssh-public-keys`).

1. Create the containers (unprivileged, started at boot, static address, the router as DNS):

```bash
T=local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst
mk() { # id name ip cores ram disk features
  pct create $1 $T --hostname $2 --unprivileged 1 --onboot 1 \
    --cores $4 --memory $5 --swap 256 --rootfs local-lvm:$6 \
    --net0 name=eth0,bridge=vmbr0,ip=$3/24,gw=10.20.0.1 \
    --nameserver 10.20.0.1 --features $7
}
mk 101 proxy    10.20.0.11 1 512  4  nesting=0
mk 102 identity 10.20.0.21 2 1024 8  nesting=1
mk 103 portal   10.20.0.31 1 512  4  nesting=0
mk 104 apps     10.20.0.41 4 6144 16 nesting=1,keyctl=1
mk 105 photos   10.20.0.51 2 4096 8  nesting=1,keyctl=1
```

2. Give 104 its storage: the media folder read only from the HDD, and an app-data disk on the NVMe.

```bash
chmod -R o+rX /mnt/media          # unprivileged containers read it as "other"
pct set 104 -mp0 /mnt/media,mp=/srv/media,ro=1
pct set 104 -mp1 local-lvm:20,mp=/srv/apps
```

3. Give 105 its photo and database disk, on local disk (the database cannot live on a network share):

```bash
pct set 105 -mp0 local-lvm:60,mp=/srv/immich
```

4. Optional GPU transcoding for 104. Check `ls -l /dev/dri` on the host, then add to `/etc/pve/lxc/104.conf`:

```
lxc.cgroup2.devices.allow: c 226:* rwm
lxc.mount.entry: /dev/dri dev/dri none bind,optional,create=dir
```

Without a GPU everything still works; transcoding then uses the CPU.

5. Start all five (`for i in 101 102 103 104 105; do pct start $i; done`), then in each container run `apt update && apt full-upgrade -y && apt install -y curl git ca-certificates`.
6. Proxmox firewall (optional now, recommended after Phase 6): let only LXC 101 and 103 reach ports 8096, 4533, 5000 and 13378 on 104; only 101 reach 2283 on 105; only 101 reach 9091 on 102.

**Check:** `pct list` shows five running containers; `pct exec 104 -- ping -c1 deb.debian.org` and `pct exec 104 -- getent hosts deb.debian.org` both work (the LTE link and the router's DNS are up).

## Phase 2: LXC 102 identity

LLDAP and FreeRADIUS are assumed to be running from the earlier phases. This phase prepares the accounts they hold and installs Authelia. The FreeRADIUS switch to the portal waits until the portal exists (Phase 4).

1. Enter the container (`pct enter 102`) and fetch the repo: `git clone https://github.com/110yd1000/constellation.git /root/constellation && cd /root/constellation`.
2. In the LLDAP web page (`http://10.20.0.21:17170`, as the LLDAP admin) create the groups `media_members`, `media_internet` and `media_admin`. The portal looks them up by name.
3. Create three service accounts, and give each a long random password you save in your password manager:

| User | Group | Used by | Guide |
| --- | --- | --- | --- |
| `portal` | `lldap_admin` | Portal: creates users, sets passwords, changes groups | `deploy/lldap-portal-account.md` |
| `authelia` | `lldap_strict_readonly` only | Authelia sign-in | `sso/lldap-authelia-account.md` |
| `jellyfin` | `lldap_strict_readonly` only | Jellyfin LDAP plugin | `apps/lldap-jellyfin-account.md` |

4. Create your own admin user and put it in `media_admin` (and `media_members`, so the apps open for you). Do not create an LLDAP user named `guest`.
5. Copy the settings and check the addresses (`DOMAIN`, `PROXY_ADDRESS=10.20.0.11`, `AUTH_ADDRESS=10.20.0.21`, `APPS_ADDRESS=10.20.0.41`, `IMMICH_ADDRESS=10.20.0.51`, `PORTAL_URL`):

```bash
mkdir -p /etc/authelia && cp sso/sso.env.example /etc/authelia/sso.env
nano /etc/authelia/sso.env
```

6. Install Authelia 4.39.28. It creates its secrets once in `/etc/authelia/secrets/` and never replaces them:

```bash
SSO_LDAP_PASSWORD='<authelia account password>' bash sso/authelia-setup.sh
```

7. If the service will not start, check `journalctl -u authelia`; sandboxing needs **nesting**, which Phase 1 already turned on.

**Check:** `curl -s -X POST http://127.0.0.1:17170/auth/simple/login -H 'Content-Type: application/json' -d '{"username":"authelia","password":"..."}'` returns a `token`; `systemctl is-active authelia` says `active`; `/etc/authelia/generated/mikrotik-sso.rsc` exists (used in Phase 5). Do not run the Authelia script again until Phase 6 is about to add the Kavita, Audiobookshelf and Immich clients: that second run is expected and keeps every secret.

## Phase 3: LXC 101 Caddy and the wildcard certificate

Caddy gets one certificate for `*.webmart.one`, proven through a DNS record at Cloudflare, so nothing has to be reachable from the internet. Every app site asks Authelia before it proxies.

1. Enter the container (`pct enter 101`), install Caddy if it is not there (`apt install -y caddy`; the scripts were tested with Caddy 2.6.4, 2.7.6 and 2.10.2), and fetch the repo: `git clone https://github.com/110yd1000/constellation.git /root/constellation && cd /root/constellation`.
2. Put the same `sso.env` as on LXC 102 at `/etc/caddy/sso.env` (copy it from the Proxmox host: `pct pull 102 /etc/authelia/sso.env /root/sso.env`, then `pct push 101 /root/sso.env /etc/caddy/sso.env`, then delete the copy in `/root`).
3. Get the certificate and install the snippets:

```bash
CF_API_TOKEN='<token>' LE_EMAIL='you@example.com' bash sso/wildcard-cert.sh
```

The token is stored in `/etc/letsencrypt/cloudflare-sso.ini`, readable by root only. The script prints one line to add.

4. Add that line to the top of `/etc/caddy/Caddyfile`, then run the script again; it checks the config and reloads Caddy:

```
import /etc/caddy/sso/Caddyfile-sso.snippet
```

5. The apps snippet and the portal snippet are added later (Phases 4 and 6). Add nothing else yet, so Caddy never points at a container that is not ready.

**Check:** `systemctl is-active caddy` says `active`; `certbot certificates` lists the wildcard certificate with about 90 days left; `curl -sk --resolve auth.webmart.one:443:10.20.0.11 https://auth.webmart.one/` returns the Authelia sign-in page. Renewal needs internet about 30 days ahead, so keep the LTE link up at least once a month.

## Phase 4: LXC 103 portal and HTTPS

The portal is installed first with plain HTTP, switched on for FreeRADIUS, and given HTTPS before any phone can be sent to it.

1. Enter the container (`pct enter 103`) and install:

```bash
git clone https://github.com/110yd1000/constellation.git portal && cd portal
bash deploy/install.sh
```

The script installs the app, Caddy and the service. It creates the secrets in `/etc/portal/portal.env` once (`SESSION_SECRET`, `FERNET_KEY`, `RADIUS_PASS`), writes the generated router and Caddy files to `/etc/portal/generated/`, and prints the `freeradius-switch.sh` command for LXC 102. Copy that command.

2. Edit `/etc/portal/portal.env`. Set `LDAP_BIND_PASSWORD` (the `portal` account from Phase 2). Check `PORTAL_ADDRESS=10.20.0.31`, `LDAP_URL=ldap://10.20.0.21:3890`, `LLDAP_HTTP=http://10.20.0.21:17170`, `RADIUS_CLIENT_IP=10.20.0.21`, `ADMIN_NETS` (your admin laptop, for example `10.20.1.2/32`) and `TRUSTED_PROXIES=10.20.0.11`. The portal refuses to start if the last two are empty. Set `PROTECTED_EMAILS` to the admin addresses so no sign-up can claim them. Copy the CA certificate guests install to `/etc/portal/ca.crt`.
3. Confirm the `portal` account is in `lldap_admin` (`deploy/lldap-portal-account.md`), then start the service: `systemctl enable --now portal`.
4. **Check:** `curl -s http://127.0.0.1:8080/healthz` answers, and `journalctl -u portal -n 30` shows no errors.
5. On LXC 102, run the command `install.sh` printed, first as a dry run, then for real:

```bash
SKIP_RESTART=1 bash /root/constellation/deploy/freeradius-switch.sh <arguments printed by install.sh>
bash /root/constellation/deploy/freeradius-switch.sh <arguments printed by install.sh>
```

6. Turn on HTTPS on LXC 103 (the token is the Cloudflare one; it is stored in `/etc/letsencrypt/cloudflare-portal.ini` and nowhere else):

```bash
PUBLIC_URL=https://portal.webmart.one CF_API_TOKEN='<token>' LE_EMAIL='you@example.com' \
  bash deploy/https-setup.sh
```

The script writes `PUBLIC_URL` to `portal.env` only after the certificate works. Check renewal with `certbot renew --dry-run`.

7. On LXC 101, append the contents of `/etc/portal/generated/Caddyfile-portal.snippet` to `/etc/caddy/Caddyfile` (copy it with `pct pull 103` and `pct push 101` from the host). Then run `caddy validate --config /etc/caddy/Caddyfile` and `systemctl reload caddy`.
8. Leave the router for Phase 5, but copy `/etc/portal/generated/mikrotik-hotspot.rsc` and `hotspot-login.html` off the container now.

**Check:** from the admin laptop, `curl -s https://portal.webmart.one/healthz --resolve portal.webmart.one:443:10.20.0.31` answers over a valid certificate, and `/admin` opens only from the `ADMIN_NETS` address.

## Phase 5: MikroTik router

Before this phase, HTTPS must work (Phase 4). The import removes the script's old rules and then adds the new ones, so do it while no one is relying on the Wi-Fi. If it stops with an error part-way, import it again before leaving the router.

1. Back up first, on the router: `/export file=before-media` and `/system backup save name=before-media`. Download both.
2. Upload `mikrotik-hotspot.rsc` and `mikrotik-sso.rsc` (from `/etc/authelia/generated/` on LXC 102), and `hotspot-login.html`, with WinBox Files or `scp`. Put the login page in the router's `hotspot/` folder as `hotspot/login.html`.
3. Import the hotspot script, then the single sign-on names:

```
/import file-name=mikrotik-hotspot.rsc
/import file-name=mikrotik-sso.rsc
```

4. Replace the placeholder values the script created. Until the RADIUS secret is right nobody can log in.

| Setting | Command | Must match |
| --- | --- | --- |
| RADIUS secret | `/radius set [find comment="media portal"] secret="<secret>"` | The router's entry in `clients.conf` on LXC 102 |
| Portal's router password | `/user set portal password="<new>"` | `ROUTER_PASS` in `portal.env` on LXC 103 |
| Certificate for the REST address | `/certificate add name=portal-api common-name=router.lan days-valid=3650 key-usage=tls-server`, then `/certificate sign portal-api` and `/ip service set www-ssl certificate=portal-api` | `ROUTER_URL` is an https address |
| Admin laptop | `/ip hotspot ip-binding add mac-address=<mac> address=10.20.1.2 type=bypassed` | `ADMIN_NETS` |

5. On LXC 103 set `ROUTER_URL`, `ROUTER_USER=portal` and `ROUTER_PASS` in `portal.env`, then `systemctl restart portal`.
6. Check that nothing fast-tracks Wi-Fi traffic: `/ip firewall filter print where action=fasttrack-connection`. If one exists, limit it with `src-address=!10.20.1.0/24 dst-address=!10.20.1.0/24`, so that a suspension also stops a running stream.
7. Check the walled garden: before login, a phone may reach only ports 80 and 443 of the portal. The script limits `www-ssl` to the portal's address.

**Check:** a phone joining the open Wi-Fi is sent to `https://portal.webmart.one/` with a valid padlock (and on an Android phone with Private DNS set to a hostname, and on an iPhone, as well); `/ip hotspot host print` shows it; `nc -vz 10.20.0.31 22` from that phone, not logged in, fails; and `/ip dns static print where comment="media sso"` lists the app names pointing at 10.20.0.11.

## Phase 6: apps (LXC 104) and photos (LXC 105)

Both setup scripts install Docker and pull pinned images from the internet, so the LTE link must be up. Pinned versions: Jellyfin 12.4, Navidrome 0.65.0, Kavita 0.9.1, Audiobookshelf 2.38.0, Immich v3.1.0. Members must be in `media_members` or `media_admin` to open anything.

1. On LXC 102 run `SSO_LDAP_PASSWORD='<authelia password>' bash sso/authelia-setup.sh` again. It adds the Kavita, Audiobookshelf and Immich sign-in clients and keeps every secret. Check that `APPS_ADDRESS` and `IMMICH_ADDRESS` are set in `sso.env` on LXC 101 and 102.
2. From the Proxmox host, copy the sign-in secrets to both app containers and remove the temporary copy:

```bash
pct pull 102 /etc/authelia/secrets/oidc-clients.env /root/oidc-clients.env
pct push 104 /root/oidc-clients.env /etc/media-apps/oidc-clients.env --perms 400
pct push 105 /root/oidc-clients.env /etc/immich/oidc-clients.env --perms 400
rm /root/oidc-clients.env
```

(Create `/etc/media-apps` on 104 and `/etc/immich` on 105 first with `mkdir -p`.)

3. On LXC 104, clone the repo, then copy `apps/apps.env.example` to `/etc/media-apps/apps.env` and check it: `DOMAIN`, `PROXY_ADDRESS=10.20.0.11`, `LDAP_HOST=10.20.0.21`, `MEDIA_DIR=/srv/media`, `DATA_DIR=/srv/apps`, `TZ`, and the guest account (`GUEST_JELLYFIN_USER=guest`, a `GUEST_JELLYFIN_PASSWORD` you choose; it is public on purpose). Put what guests may watch in `/mnt/media/guest` on the host.
4. Run the apps setup:

```bash
JELLYFIN_LDAP_PASSWORD='<jellyfin account password>' bash apps/apps-setup.sh
```

It starts the four apps, creates a local `admin` in each (password in `/etc/media-apps/secrets/admin_password`), installs and sets up the Jellyfin LDAP plugin, makes the Guest library and account, and switches on Kavita and Audiobookshelf sign-in. If `/dev/dri/renderD128` exists it adds GPU transcoding and says so.

5. On LXC 105, clone the repo, copy `immich/immich.env.example` to `/etc/immich/immich.env`, check `UPLOAD_LOCATION=/srv/immich/library` and `DB_DATA_LOCATION=/srv/immich/postgres`, then run `bash immich/immich-setup.sh`. It stops with a hint if LXC 105 cannot resolve `auth.webmart.one` through the router.
6. On LXC 101, add the apps snippet on the line below the sso import, then run `sso/wildcard-cert.sh` again to check and reload Caddy:

```
import /etc/caddy/sso/Caddyfile-sso.snippet
import /etc/caddy/sso/Caddyfile-apps.snippet
```

7. On the router, import `mikrotik-sso.rsc` again only if you changed `APP_HOSTS`.
8. On LXC 103, add to `portal.env`, then `systemctl restart portal`: `NAVIDROME_URL=https://music.webmart.one`, `NAVIDROME_API_URL=http://10.20.0.41:4533`, `NAVIDROME_ADMIN=admin`, `NAVIDROME_PASS`, `APPS_ADMIN=admin`, `APPS_ADMIN_PASS`, `JELLYFIN_URL`, `JELLYFIN_API_URL`, `KAVITA_URL`, `KAVITA_API_URL`, `AUDIOBOOKSHELF_URL`, `AUDIOBOOKSHELF_API_URL`, `IMMICH_URL=https://photos.webmart.one`, and `GUEST_JELLYFIN_USER` and `GUEST_JELLYFIN_PASSWORD` equal to the values in `apps.env`. The admin passwords come from `/etc/media-apps/secrets/admin_password`.
9. Apply the Proxmox firewall rules from Phase 1 step 6.
10. Make the first Immich uploads while the LTE link is up; it downloads its face and search models then, and runs offline afterwards.

**Check:** on a phone, open each site as a member (`watch`, `music`, `books`, `audiobooks`, `photos`), then as an account in neither group (each must refuse). Sign in once from the Immich phone app. Play one film, and confirm GPU use in Jellyfin's dashboard if you passed `/dev/dri` through. The Jellyfin and Immich checks matter most, because both are the least exercised against their pinned versions.

## Phase 7: verification and the offline test

Run the user journey on a real phone first, then the hardware checks the repo could not run, then cut the internet. Do not open the network to others until every row passes.

| # | Test | Expected |
| --- | --- | --- |
| 1 | Join the open Wi-Fi as a new phone | Sent to `https://portal.webmart.one/` with a valid certificate |
| 2 | Guest login | Welcome page; the Guest library opens in Jellyfin with the shown guest password; no internet; the sixth guest session in a day is refused |
| 3 | Sign up with a real-looking email and phone number | Waiting-for-approval page; the same email twice is refused |
| 4 | Approve it in `/admin` from the admin laptop | Account in LLDAP, Navidrome password set, groups added last |
| 5 | Member login on the Wi-Fi | Dashboard at `/member`; the service catalogue lists each app |
| 6 | Open `watch`, `music`, `books`, `audiobooks`, `photos` | Each opens through Authelia with no second login (Jellyfin and Navidrome use the media password) |
| 7 | A user in neither group opens an app | "This account cannot open the media apps" |
| 8 | Play a film, then suspend the member in `/admin` | The stream stops within about a minute; open Kavita and Audiobookshelf sessions end; Immich cannot be ended and is an accepted gap |
| 9 | Restore the member | Login works again; app access is restored only if every app confirms |
| 10 | Disconnect a session from `/admin` | The phone is returned to the login page |
| 11 | Member without `media_internet` | Reaches the media LAN only; a member with the group also reaches the internet at the limit set in `INTERNET_RATE` |

**Hardware checks still open**

- RADIUS `Class` attribute: confirm it arrives as hex in an accounting packet (`journalctl -u portal`, and FreeRADIUS debug with `freeradius -X`).
- FreeRADIUS passes `User-Password` in plain text for PAP to the `rest` module.
- The router accepts the login handoff by GET; if not, set `HANDOFF_METHOD=post` in `portal.env`.
- The apps' API paths behave as the scripts expect on the pinned versions (Jellyfin 12.4 and Immich v3.1.0 first).

**Offline test**

1. Note the certificate expiry dates, then unplug or disable the LTE link and wait five minutes.
2. On a phone, forget the network and rejoin: the portal page still opens with a valid certificate (the router answers the name locally).
3. Run rows 2, 5, 6 and 10 again offline. All must pass.
4. Confirm tiers offline: a guest and a member without `media_internet` cannot reach any internet address; the `media_admin` laptop on Tailscale is not part of this test.
5. Reconnect the LTE link and run `certbot renew --dry-run` on LXC 101 and LXC 103. Both must pass.

**Pass condition:** every table row passes on the first run, and rows 2, 5, 6 and 10 pass offline.

## Operations

**Backups.** Take a full container backup of all five to a USB disk after Phase 7 and before every upgrade, and keep a second copy of the photos, because Immich's library is the only copy.

```bash
vzdump 101 102 103 104 105 --mode snapshot --compress zstd --storage <usb-storage>
```

| What | Where | Why it matters |
| --- | --- | --- |
| Users and groups | LLDAP data on LXC 102 | Every login |
| Authelia secrets | `/etc/authelia/secrets/` on LXC 102 | Replacing them signs everyone out and breaks the app clients |
| Portal settings and database | `/etc/portal/` and `/var/lib/portal/portal.db` on LXC 103 | Sign-ups, tiers, audit log, Fernet key |
| Router config | `/export file=media-backup` | Hotspot, DNS names, tiers |
| App settings and databases | `/srv/apps` on LXC 104 | Libraries, watch state |
| Photos and database | `/srv/immich` on LXC 105 | The only copy of members' photos |
| Media | `/mnt/media` on the host | Copy to the USB disk; the container backups skip it |

**Updates**

1. Take backups, then on each container run `apt update && apt full-upgrade`.
2. Portal: `cd portal && git pull && bash deploy/install.sh`. The script keeps every secret. Run `deploy/https-setup.sh` again only if the HTTPS files changed.
3. Apps: change a pinned image in `apps.env` or `immich.env` on purpose, read the release notes, then run the setup script again. Never use `latest`.
4. SSO changes: run `sso/authelia-setup.sh` again on LXC 102 and `sso/wildcard-cert.sh` on LXC 101.
5. After adding libraries in Kavita, run `apps/apps-setup.sh` again so new members get them.

**Rollback.** For code, check out the previous `main` commit in the same directory and run the install script again (the last reviewed commit before this guide is `6fdff3d`). For a container, run `pct stop <id>`, then `pct restore <id> <backup> --force`, and start it. For the router, import the `before-media` export or restore the backup file.

**Troubleshooting**

| Symptom | Look at |
| --- | --- |
| Nobody can log in on Wi-Fi | The RADIUS secret on the router against `clients.conf`; `journalctl -u freeradius` on LXC 102; `/healthz` on the portal |
| Portal will not start | `journalctl -u portal`: an empty `RADIUS_CLIENT_IP`, `ADMIN_NETS` or `TRUSTED_PROXIES` stops it |
| Admin pages refuse you | `ADMIN_NETS` against your address; `TRUSTED_PROXIES` against Caddy at 10.20.0.11 |
| Security warning on the login page | Certificate expired: run `certbot renew` on LXC 103 with the LTE link up |
| An approval stopped part-way | `journalctl -u portal` and the audit log; an LDAP or app error stops it, and pressing Approve again finishes it |
| App refuses a member who should get in | Group membership in LLDAP; Authelia re-checks groups every 5 minutes |
| Authelia will not start | `journalctl -u authelia`; nesting on LXC 102 |
| Immich cannot sign in | LXC 105 DNS points at the router; `auth.webmart.one` resolves there |
| Suspended member still streams | Fasttrack rules on the router (Phase 5 step 6) |
| Music app cannot sign in for an older member | Reset their password in `/admin` so Navidrome gets one |

The repo's README holds the reference detail for each script.
