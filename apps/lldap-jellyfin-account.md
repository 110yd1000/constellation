# LLDAP: the read-only account for Jellyfin

Jellyfin's LDAP plugin looks members up in LLDAP and checks their password there. Like Authelia,
it gets its own account that can read but not change anything.

In the LLDAP web page (http://10.20.0.21:17170), as the LLDAP admin:

1. **Create user** `jellyfin` (the `JELLYFIN_LDAP_USER` in `apps.env`). Any email address will do,
   for example `jellyfin@webmart.one`.
2. Set its password: either the one `apps-setup.sh` printed, or your own, passed once to the script
   as `JELLYFIN_LDAP_PASSWORD=...`. The script keeps it in `/etc/media-apps/secrets/` (root only).
3. Users > `jellyfin` > **Add to group** `lldap_strict_readonly`, not `lldap_admin`.

What Jellyfin then does with LLDAP (set by `apps-setup.sh`):

- Members of `media_members` and `media_admin` sign in with their media username (or email) and
  password. Their Jellyfin account is created on the first sign-in, with every library.
- Members of `media_admin` are Jellyfin administrators.
- Anyone else is refused. Removing someone from both groups stops their next sign-in; to end a
  session that is already open, sign them out under Dashboard > Devices or delete the Jellyfin user.
- Passwords cannot be changed in Jellyfin; admins reset them in the portal as before.

The local `admin` account (password in `/etc/media-apps/secrets/admin_password` on LXC 104) does not
use LLDAP, so it still works if LXC 102 is down.

Quick check from LXC 104 (replace the password):

    curl -s -X POST http://10.20.0.21:17170/auth/simple/login \
      -H 'Content-Type: application/json' -d '{"username":"jellyfin","password":"..."}'

A JSON reply starting `{"token":` means the account and password are right.
