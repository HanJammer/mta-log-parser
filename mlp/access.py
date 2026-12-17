"""
Roles and per-server access (2.8). See docs/DESIGN-v2.md, "Administration".

Table ``user_access``: one row per user of an auth mode, ``{id: "<mode>:<login>", mode, login, role, servers,
last_login, updated_at, updated_by}`` (LDAP logins lower case in the id). Microsoft Entra ID users (2.11) are keyed by
their immutable object id: ``{id: "entra:<oid>", oid, login: <UPN, display only>, ...}``, so a UPN given to someone
else later never inherits a server list. ``servers`` absent = the default
(``DEFAULT_SERVER_ACCESS``), ``null`` = every server, a list = these servers. ``role`` is authoritative for local
accounts (no row or no role = ``admin``: accounts of 2.7 and older keep full rights); for LDAP it only records the role
seen at the last login (LDAP groups decide).
"""
import logging
import re
from typing import Any, Dict, List, Optional

from rethinkdb import r

from mlp import settings
from mlp.core import get_rethink, run
from mlp.queries import NO_SERVERS, UNRESTRICTED, HostScope, host_scope

log = logging.getLogger(__name__)

TABLE = 'user_access'
ROLES = ('admin', 'operator')
DEFAULT = object()
"""``servers`` of a user without an own entry"""
HOST_RE = re.compile(r'^[A-Za-z0-9._:\-]{1,255}$')
MAX_SERVERS = 500


def access_id(mode: str, login: str) -> str:
    """``login`` is the identity key: the login, or the oid for Entra ID."""
    return f'{mode}:{login.lower() if mode in ("ldap", "entra") else login}'


async def _table():
    db, conn, _ = await get_rethink()
    return db.table(TABLE), conn


async def get_row(mode: str, login: str) -> Optional[dict]:
    if not login:
        return None
    tbl, conn = await _table()
    return await run(tbl.get(access_id(mode, login)), conn)


async def rows(mode: Optional[str] = None) -> List[dict]:
    tbl, conn = await _table()
    q = tbl.filter({'mode': mode}) if mode else tbl
    return await run(q, conn)


def row_servers(row: Optional[dict]):
    """``DEFAULT``, ``None`` (every server) or a list."""
    if not row or 'servers' not in row:
        return DEFAULT
    v = row['servers']
    return None if v is None else [h for h in v if isinstance(h, str)]


def local_role(row: Optional[dict]) -> str:
    role = (row or {}).get('role')
    return role if role in ROLES else 'admin'


def scope_for(role: Optional[str], servers) -> HostScope:
    """Servers a user with ``role`` and the access entry ``servers`` may see."""
    if role == 'admin':
        return UNRESTRICTED
    if role != 'operator':
        return NO_SERVERS
    denied = frozenset(settings.admin_only_servers or [])
    if servers is DEFAULT:
        return NO_SERVERS if settings.default_server_access == 'none' else HostScope(denied=denied)
    if servers is None:
        return HostScope(denied=denied)
    return HostScope(allowed=frozenset(servers), denied=denied)


def host_visible(host) -> bool:
    """Whether the current request may see a document of ``host`` (for queries without :class:`Filters`)."""
    return host_scope().allows(host)


def validate_servers(value) -> Optional[List[str]]:
    """``None`` (every server) or a list of host names; raises ValueError."""
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(h, str) for h in value):
        raise ValueError('servers must be null (every server) or a list of server names')
    out = []
    for h in value:
        h = h.strip()
        if h and h not in out:
            if not HOST_RE.match(h):
                raise ValueError(f'{h[:40]!r} is not a server name')
            out.append(h)
    if len(out) > MAX_SERVERS:
        raise ValueError(f'at most {MAX_SERVERS} servers')
    return out


async def upsert(mode: str, login: str, fields: Dict[str, Any], by: Optional[str] = None, display: Optional[str] = None):
    """``login`` = the identity key (Entra ID: the oid; ``display`` is then the UPN shown as the login)."""
    tbl, conn = await _table()
    row = {'id': access_id(mode, login), 'mode': mode, **fields}
    if mode == 'entra':
        row['oid'] = login.lower()
        if display:                 # addressed by oid only: keep the UPN already stored
            row['login'] = display
    else:
        row['login'] = login
    if by is not None:
        row.update(updated_at=r.now(), updated_by=by)
    await run(tbl.insert(row, conflict='update'), conn)


async def set_servers(mode: str, login: str, servers: Optional[List[str]], by: str, display: Optional[str] = None):
    await upsert(mode, login, {'servers': servers}, by, display)
    log.info('Server access of %s user %r set by %r: %s', mode, display or login, by,
             'all servers' if servers is None else (', '.join(servers) or 'no servers'))


async def clear_servers(mode: str, login: str, by: str) -> bool:
    """
    Back to the default access. The row stays when it holds a local role or login data; an entry that only held the
    server list (e.g. a mistyped LDAP login added before its first login) is removed.
    """
    tbl, conn = await _table()
    rid = access_id(mode, login)
    row = await run(tbl.get(rid), conn)
    if row is None or 'servers' not in row:
        return False
    if 'role' not in row and not row.get('last_login'):
        await run(tbl.get(rid).delete(), conn)
    else:
        await run(tbl.get(rid).replace(r.row.without('servers').merge({'updated_at': r.now(), 'updated_by': by})),
                  conn)
    log.info('Server access of %s user %r reset to the default by %r', mode, login, by)
    return True


async def set_local_role(login: str, role: str, by: Optional[str]):
    await upsert('local', login, {'role': role}, by)
    if by:
        log.info('Role of local account %r set to %s by %r', login, role, by)


async def delete_local(login: str):
    tbl, conn = await _table()
    await run(tbl.get(access_id('local', login)).delete(), conn)


async def local_roles(logins: List[str]) -> Dict[str, str]:
    """Role of every local account in ``logins``."""
    by_id = {row['id']: row for row in await rows('local')}
    return {login: local_role(by_id.get(access_id('local', login))) for login in logins}


async def record_login(mode: str, login: str, role: str, display: Optional[str] = None):
    """Remember the last login (and, for LDAP and Entra ID, the role it got) - shown in the Users & access tab."""
    fields = {'last_login': r.now()}
    if mode in ('ldap', 'entra'):
        fields['role'] = role
    try:
        await upsert(mode, login, fields, None, display)
    except Exception:   # never fail a login over this
        log.exception('Could not record the login of %r', login)
