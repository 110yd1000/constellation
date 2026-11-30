# LLDAP: the read-only account for Authelia

Authelia checks passwords and reads group membership in LLDAP. It needs its own account, which can
read but not change anything.

In the LLDAP web page (http://10.20.0.21:17170), as the LLDAP admin:

1. **Create user** `authelia` (the `LDAP_USER` in `sso.env`). Any email address will do, for example
   `authelia@webmart.one`.
2. Set its password: either the one `authelia-setup.sh` printed, or your own, passed once to the
   script as `SSO_LDAP_PASSWORD=...`.
3. Users > `authelia` > **Add to group** `lldap_strict_readonly`. Do not add it to `lldap_admin`: Authelia
   never needs to change users, and a read-only account limits the damage if its password leaks.
4. Check the groups the sign-in rules use exist: `media_members` and `media_admin` (already there for
   the portal). People in neither group are refused by every app behind Authelia.

Quick check from LXC 102 (replace the password):

    curl -s -X POST http://127.0.0.1:17170/auth/simple/login \
      -H 'Content-Type: application/json' -d '{"username":"authelia","password":"..."}'

A JSON reply starting `{"token":` means the account and password are right; `Authentication error`
means the password does not match.
