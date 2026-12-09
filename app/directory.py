"""LLDAP (LDAP bind + GraphQL), and the optional Navidrome account sync."""
import logging
import os
import re
import ssl

import httpx
from ldap3 import Connection, Server
from ldap3.core.exceptions import LDAPException
from ldap3.utils.conv import escape_filter_chars

from . import config
from .security import valid_login_username

log = logging.getLogger("portal.directory")


class DirectoryError(Exception):
    """The directory (or an integration) is unreachable or rejected a request."""


def user_dn(username: str) -> str:
    return f"uid={username},ou=people,{config.S.ldap_base}"


def _server() -> Server:
    return Server(config.S.ldap_url, connect_timeout=3)


def _service() -> Connection:
    s = config.S
    c = Connection(_server(), user=user_dn(s.ldap_bind_user), password=s.ldap_bind_password,
                   receive_timeout=6)
    try:
        if not c.bind():
            raise DirectoryError("portal service account could not bind to LLDAP")
    except LDAPException as e:
        raise DirectoryError(f"LLDAP unreachable: {e}") from e
    return c


def groups_of(username: str) -> set:
    c = _service()
    try:
        try:
            c.search(f"ou=people,{config.S.ldap_base}", f"(uid={escape_filter_chars(username)})",
                     attributes=["memberOf"])
        except LDAPException as e:
            raise DirectoryError(f"LLDAP search failed: {e}") from e
        groups = set()
        for entry in c.entries:
            if "memberOf" in entry.entry_attributes:
                for dn in entry["memberOf"].values:
                    m = re.match(r"(?i)cn=([^,]+),", str(dn))
                    if m:
                        groups.add(m.group(1).lower())
        return groups
    finally:
        c.unbind()


def user_exists(username: str) -> bool:
    c = _service()
    try:
        try:
            c.search(f"ou=people,{config.S.ldap_base}", f"(uid={escape_filter_chars(username)})",
                     attributes=["uid"])
        except LDAPException as e:
            raise DirectoryError(f"LLDAP search failed: {e}") from e
        return bool(c.entries)
    finally:
        c.unbind()


def authenticate(username: str, password: str):
    """Return the user's group set when the password is right, None when it is wrong."""
    if not valid_login_username(username) or not password or len(password) > 256:
        return None  # an empty password would be an anonymous bind, so never try it
    c = Connection(_server(), user=user_dn(username), password=password, receive_timeout=6)
    try:
        ok = c.bind()
    except LDAPException as e:  # a refused password returns False; an exception means LLDAP failed
        raise DirectoryError(f"LLDAP unreachable: {e}") from e
    finally:
        try:
            c.unbind()
        except Exception:
            pass
    return groups_of(username) if ok else None


def tier_for(groups: set):
    if "media_admin" in groups:
        return "admin"
    if "media_internet" in groups:
        return "internet"
    if "media_members" in groups:
        return "member"
    return None


# ---- LLDAP GraphQL (user and group management) -------------------------------------

def _gql(query: str, variables: dict = None) -> dict:
    s = config.S
    try:
        r = httpx.post(f"{s.lldap_http}/auth/simple/login",
                       json={"username": s.ldap_bind_user, "password": s.ldap_bind_password}, timeout=5)
        r.raise_for_status()
        token = r.json()["token"]
        r = httpx.post(f"{s.lldap_http}/api/graphql", json={"query": query, "variables": variables or {}},
                       headers={"Authorization": f"Bearer {token}"}, timeout=8)
        r.raise_for_status()
    except (httpx.HTTPError, KeyError, ValueError) as e:
        raise DirectoryError(f"LLDAP request failed: {e}") from e
    try:
        data = r.json()
    except ValueError as e:
        raise DirectoryError(f"LLDAP answered with something that is not JSON: {e}") from e
    if data.get("errors"):
        raise DirectoryError("LLDAP: " + str(data["errors"][0].get("message")))
    return data["data"]


def _group_id(name: str) -> int:
    for g in _gql("{ groups { id displayName } }")["groups"]:
        if g["displayName"].lower() == name.lower():
            return g["id"]
    raise DirectoryError(f"group {name} does not exist in LLDAP")


def create_user(username: str, email: str, display_name: str) -> None:
    _gql("mutation($u: CreateUserInput!){ createUser(user: $u){ id } }",
         {"u": {"id": username, "email": email, "displayName": display_name}})


def set_password(username: str, password: str) -> None:
    c = _service()
    try:
        ok = c.extend.standard.modify_password(user=user_dn(username), old_password=None,
                                               new_password=password)
        if not ok:
            raise DirectoryError(f"LLDAP refused the password change: {c.result.get('description')}")
    finally:
        c.unbind()


def add_to_group(username: str, group: str) -> None:
    _gql("mutation($u: String!, $g: Int!){ addUserToGroup(userId: $u, groupId: $g){ ok } }",
         {"u": username, "g": _group_id(group)})


def remove_from_group(username: str, group: str) -> None:
    _gql("mutation($u: String!, $g: Int!){ removeUserFromGroup(userId: $u, groupId: $g){ ok } }",
         {"u": username, "g": _group_id(group)})


def delete_user(username: str) -> None:
    _gql("mutation($u: String!){ deleteUser(userId: $u){ ok } }", {"u": username})


def list_users() -> list:
    data = _gql("{ users { id email displayName groups { displayName } } }")["users"]
    return [{"id": u["id"], "email": u["email"],
             "groups": sorted(g["displayName"] for g in u["groups"])} for u in data]


# ---- Navidrome (optional: skipped until NAVIDROME_URL is set in phase 5) --------------

def _tls():
    """System CAs plus the media CA (CA_FILE), so NAVIDROME_URL can be the https://*.media.lan
    address members open as well as a plain internal http:// one."""
    ctx = ssl.create_default_context()
    if os.path.isfile(config.S.ca_file):
        ctx.load_verify_locations(config.S.ca_file)
    return ctx


def _navidrome_client():
    """Authenticate to the local Navidrome API with certificate verification enabled."""
    s = config.S
    if not s.navidrome_api_url:
        return None
    try:
        r = httpx.post(f"{s.navidrome_api_url}/auth/login",
                       json={"username": s.navidrome_admin, "password": s.navidrome_pass},
                       timeout=5, verify=_tls())
        r.raise_for_status()
        token = r.json()["token"]
        return httpx.Client(base_url=s.navidrome_api_url,
                            headers={"X-ND-Authorization": f"Bearer {token}"},
                            timeout=8, verify=_tls())
    except (httpx.HTTPError, KeyError, ValueError) as e:
        raise DirectoryError(f"Navidrome authentication failed: {e}") from e


def _navidrome_user(client, username: str):
    try:
        r = client.get("/api/user")
        r.raise_for_status()
        users = r.json()
        if isinstance(users, dict):
            users = users.get("data", users.get("users", []))
        return next((u for u in users if u.get("userName") == username), None)
    except (httpx.HTTPError, ValueError, TypeError) as e:
        raise DirectoryError(f"Navidrome user lookup failed for {username}: {e}") from e


def navidrome_create(username: str, password: str, email: str) -> None:
    """Create or reconcile a user; only a confirmed successful API response advances approval."""
    client = _navidrome_client()
    if client is None:
        return
    try:
        user = _navidrome_user(client, username)
        if user:
            raise DirectoryError(f"Navidrome username {username} already exists; refusing to take over an unmanaged account")
        payload = {"userName": username, "name": username, "email": email,
                   "password": password, "isAdmin": False}
        r = client.post("/api/user", json=payload)
        r.raise_for_status()
    except (httpx.HTTPError, KeyError, ValueError) as e:
        raise DirectoryError(f"Navidrome account provisioning failed for {username}: {e}") from e
    finally:
        client.close()


def navidrome_update_password(username: str, password: str) -> None:
    client = _navidrome_client()
    if client is None:
        return
    try:
        user = _navidrome_user(client, username)
        if not user:
            raise DirectoryError(f"Navidrome account {username} does not exist")
        r = client.put(f"/api/user/{user['id']}", json={"password": password})
        r.raise_for_status()
    except (httpx.HTTPError, KeyError, ValueError) as e:
        raise DirectoryError(f"Navidrome password update failed for {username}: {e}") from e
    finally:
        client.close()


def navidrome_delete(username: str) -> None:
    client = _navidrome_client()
    if client is None:
        return
    try:
        user = _navidrome_user(client, username)
        if user:
            r = client.delete(f"/api/user/{user['id']}")
            r.raise_for_status()
    except (httpx.HTTPError, KeyError, ValueError) as e:
        raise DirectoryError(f"Navidrome account deletion failed for {username}: {e}") from e
    finally:
        client.close()


def navidrome_exists(username: str) -> bool:
    client = _navidrome_client()
    if client is None:
        return False
    try:
        return _navidrome_user(client, username) is not None
    finally:
        client.close()
