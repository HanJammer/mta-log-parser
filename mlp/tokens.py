"""
API tokens (2.10) for the REST API ``/api/v1`` and the MCP server ``/mcp``. See docs/DESIGN-v2.md, "REST API and MCP".

Table ``api_tokens``: ``{id, hash, prefix, name, mode, login, owner, scopes, servers, created_at, created_by,
expires_at, last_used_at, last_used_ip}``. Only the SHA-256 of a token is stored; the value is shown once. Every use
re-evaluates the owner (auth mode, account, role, server access) - a token never carries rights of its own beyond the
narrowing ``servers`` list.
"""
import hashlib
import hmac
import logging
import re
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Deque, Dict, List, Optional, Tuple

from rethinkdb import r

from mlp import access, auth, settings
from mlp.core import get_rethink, run
from mlp.queries import HostScope

log = logging.getLogger(__name__)

TABLE = 'api_tokens'
TOKEN_PREFIX = 'mlp_'
TOKEN_RE = re.compile(r'^mlp_[A-Za-z0-9_-]{43}$')
SCOPES = ('api', 'mcp')
MAX_PER_OWNER = 50
NAME_MAX = 64
LAST_USED_EVERY = 60.0
"""Seconds between two writes of ``last_used_at`` per token and worker"""
RATE_WINDOW = 60.0
LDAP_RETRY = 60
"""Seconds until the next LDAP / Entra ID role check after a failed one (a known role stays meanwhile)"""


class TokenError(Exception):
    """Refused token (``status`` 401 / 403 / 503); the message is generic, the reason only goes to the log."""

    def __init__(self, error_code: str, message: str, status: int = 401, scope: Optional[str] = None):
        super().__init__(message)
        self.error_code, self.message, self.status, self.scope = error_code, message, status, scope


class InvalidInput(ValueError):
    def __init__(self, errors: Dict[str, str]):
        super().__init__('invalid token fields')
        self.errors = errors


def may_manage(role: Optional[str]) -> bool:
    """The user may create tokens: a switch is on and the user is an admin, or operators may create them."""
    if not (settings.api_enabled or settings.mcp_enabled):
        return False
    return role == 'admin' or (role == 'operator' and bool(settings.api_operators_may_create_tokens))


def state(role: Optional[str]) -> dict:
    """``config.api`` of ``/api/session``."""
    return {'api': bool(settings.api_enabled), 'mcp': bool(settings.mcp_enabled), 'tokens': may_manage(role)}


def hash_token(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def new_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def owner_id(mode: str, login: str) -> str:
    return access.access_id(mode, login)


async def _table():
    db, conn, _ = await get_rethink()
    return db.table(TABLE), conn


def _now() -> datetime:
    return datetime.now(timezone.utc)


def public(row: dict) -> dict:
    """The row as the API shows it (never the hash)."""
    exp = row.get('expires_at')
    return {
        'id': row['id'], 'name': row.get('name', ''), 'prefix': row.get('prefix', ''), 'mode': row.get('mode'),
        'login': row.get('login'), 'scopes': list(row.get('scopes') or []), 'servers': row.get('servers'),
        'created_at': row.get('created_at'), 'created_by': row.get('created_by'), 'expires_at': exp,
        'last_used_at': row.get('last_used_at'), 'last_used_ip': row.get('last_used_ip'),
        'expired': bool(exp is not None and exp <= _now()),
    }


def _sort_key(row: dict):
    c = row.get('created_at')
    return (-(c.timestamp() if isinstance(c, datetime) else 0), row['id'])


async def list_tokens(mode: Optional[str] = None, login: Optional[str] = None) -> List[dict]:
    """Tokens of one owner, or of everyone (``login`` None)."""
    tbl, conn = await _table()
    q = tbl.get_all(owner_id(mode, login), index='owner') if login is not None else tbl
    rows = await run(q.without('hash'), conn)
    return [public(x) for x in sorted(rows, key=_sort_key)]


def _validate(body: dict, may_see: HostScope) -> Tuple[str, List[str], Optional[int], Optional[List[str]]]:
    errors = {}
    name = body.get('name')
    if not isinstance(name, str) or not name.strip():
        errors['name'] = 'a name is required'
    elif len(name.strip()) > NAME_MAX or any(ord(c) < 32 or ord(c) == 127 for c in name):
        errors['name'] = f'at most {NAME_MAX} printable characters'
    scopes = body.get('scopes')
    if not isinstance(scopes, list) or not scopes or not all(s in SCOPES for s in scopes):
        errors['scopes'] = 'one or both of: api, mcp'
        scopes = []
    max_days = int(settings.api_token_max_days or 0)
    days = body.get('expires_days')
    if days is None:
        if max_days > 0:
            errors['expires_days'] = f'required: 1 to {max_days} days'
    elif isinstance(days, bool) or not isinstance(days, int) or days < 1 or (max_days > 0 and days > max_days):
        errors['expires_days'] = f'a whole number of days from 1 to {max_days}' if max_days > 0 \
            else 'a whole number of days (at least 1), or null for no expiry'
    servers = None
    if body.get('servers') is not None:
        try:
            servers = access.validate_servers(body.get('servers'))
        except ValueError as e:
            errors['servers'] = str(e)
        else:
            if not servers:
                errors['servers'] = 'leave it empty (null) for every server you may see, or list servers'
            else:
                hidden = [h for h in servers if not may_see.allows(h)]
                if hidden:
                    errors['servers'] = f'not among your servers: {", ".join(hidden[:5])}'
    if errors:
        raise InvalidInput(errors)
    return name.strip(), [s for s in SCOPES if s in scopes], days, servers


async def create(mode: str, login: str, body: dict, may_see: HostScope, by: str,
                 display: Optional[str] = None) -> Tuple[str, dict]:
    """Validate and store a new token of ``mode:login`` (``login`` = the identity key; Entra ID: the oid, with the UPN
    as ``display``); returns ``(value, public entry)``. Raises InvalidInput or OverflowError (too many tokens)."""
    name, scopes, days, servers = _validate(body, may_see)
    tbl, conn = await _table()
    owner = owner_id(mode, login)
    if await run(tbl.get_all(owner, index='owner').count(), conn) >= MAX_PER_OWNER:
        raise OverflowError(f'at most {MAX_PER_OWNER} tokens per user')
    value = new_token()
    now = _now()
    row = {
        'id': secrets.token_hex(8), 'hash': hash_token(value), 'prefix': value[:10], 'name': name,
        'mode': mode, 'login': display or (login.lower() if mode == 'ldap' else login), 'owner': owner,
        'scopes': scopes,
        'servers': servers, 'created_at': now, 'created_by': by,
        'expires_at': now + timedelta(days=days) if days else None, 'last_used_at': None, 'last_used_ip': None,
    }
    await run(tbl.insert(row), conn)
    log.info('API token %s (%s, %s) created for %s by %r', row['prefix'], name, '+'.join(scopes), owner, by)
    row.pop('hash')
    return value, public(row)


async def get(token_id: str) -> Optional[dict]:
    if not isinstance(token_id, str) or not re.match(r'^[0-9a-f]{16}$', token_id):
        return None
    tbl, conn = await _table()
    return await run(tbl.get(token_id), conn)


async def revoke(row: dict, by: str):
    tbl, conn = await _table()
    await run(tbl.get(row['id']).delete(), conn)
    _last_used.pop(row['id'], None)
    log.info('API token %s (%s) of %s revoked by %r', row.get('prefix'), row.get('name'), row.get('owner'), by)


async def delete_owner(mode: str, login: str, by: str) -> int:
    """Remove every token of an owner (deleted account)."""
    tbl, conn = await _table()
    res = await run(tbl.get_all(owner_id(mode, login), index='owner').delete(), conn)
    n = int((res or {}).get('deleted', 0))
    if n:
        log.info('%d API token(s) of %s removed with the account by %r', n, owner_id(mode, login), by)
    return n


# --- using a token ------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Principal:
    """The owner of a valid token as resolved for this request."""
    token: dict
    login: str
    mode: str
    role: str
    scope: HostScope


def narrow(scope: HostScope, servers: Optional[List[str]]) -> HostScope:
    """The owner's scope limited to the token's servers (never wider than ``scope``)."""
    if servers is None:
        return scope
    allowed = frozenset(servers) if scope.allowed is None else scope.allowed & frozenset(servers)
    return HostScope(allowed=allowed, denied=scope.denied)


_directory_roles: Dict[str, Tuple[Optional[str], float, str]] = {}
"""owner id (``ldap:<login>``, ``entra:<oid>``) -> (role, monotonic time of the check, group fingerprint): the
server-side twin of the session's role cache"""
_ldap_roles = _directory_roles      # name of 2.10
_ldap_lock = threading.Lock()
_NAMES = {'ldap': 'LDAP', 'entra': 'Microsoft Entra ID'}


async def _directory_role(mode: str, key: str) -> Optional[str]:
    """Role of an LDAP / Entra ID token owner, re-checked like a session (``ROLE_RECHECK_MINUTES``, group settings)."""
    if not auth.groups_configured(mode):
        return 'admin'
    fp = auth.group_fingerprint(mode)
    owner = owner_id(mode, key)
    now = time.monotonic()
    period = max(settings.role_recheck_minutes, 1) * 60
    with _ldap_lock:
        known = _directory_roles.get(owner)
    if known and known[2] == fp and now - known[1] < period:
        return known[0]
    try:
        found, role, _display = await auth.directory_role(mode, key)
    except auth.AuthError as e:
        if known and known[0] in access.ROLES and known[2] == fp:
            with _ldap_lock:
                _directory_roles[owner] = (known[0], now - period + LDAP_RETRY, fp)
            log.warning('%s role check of token owner %r failed (%s) - keeping the role %s for now', _NAMES[mode],
                        owner, e.error_code, known[0])
            return known[0]
        log.warning('%s role check of token owner %r failed (%s)', _NAMES[mode], owner, e.error_code)
        raise TokenError(auth.unreachable_code(mode), 'The role of the token owner cannot be checked now.', 503)
    role = role if found and role in access.ROLES else None
    with _ldap_lock:
        _directory_roles[owner] = (role, now, fp)
        if len(_directory_roles) > 10000:
            _directory_roles.clear()
    return role


def clear_role_cache():
    with _ldap_lock:
        _directory_roles.clear()


def _refuse(row: Optional[dict], reason: str, value: str = ''):
    who = f'{row.get("prefix")} of {row.get("owner")}' if row else (value[:10] + '…' if value.startswith(TOKEN_PREFIX)
                                                                      else 'a malformed token')
    log.warning('API token refused (%s): %s', reason, who)
    raise TokenError('INVALID_TOKEN', 'The API token is invalid, expired or revoked.', 401)


async def authenticate(value: str, scope: str, ip: str = '') -> Principal:
    """Resolve a bearer token for ``scope`` (``api`` / ``mcp``) or raise :class:`TokenError`."""
    if not isinstance(value, str) or not TOKEN_RE.match(value):
        _refuse(None, 'malformed', value or '')
    digest = hash_token(value)
    tbl, conn = await _table()
    rows = await run(tbl.get_all(digest, index='hash'), conn)
    row = next((x for x in rows if hmac.compare_digest(str(x.get('hash', '')), digest)), None)
    if row is None:
        _refuse(None, 'unknown or revoked', value)
    exp = row.get('expires_at')
    if exp is not None and exp <= _now():
        _refuse(row, 'expired')
    mode, login = row.get('mode'), row.get('login') or ''
    if mode != auth.auth_mode():
        _refuse(row, f'created under the {mode} login, MLP now uses {auth.auth_mode()}')
    if mode == 'local':
        if await auth.get_user(login) is None:      # local_role(None) would say "admin": check the account first
            _refuse(row, 'the account no longer exists')
        arow = await access.get_row('local', login)
        role = access.local_role(arow)
    elif mode in ('ldap', 'entra'):
        # the identity key is the one of the owner id (Entra ID: the oid; ``login`` is only the UPN shown)
        key = str(row.get('owner') or '').partition(':')[2] if mode == 'entra' else login
        if not key:
            _refuse(row, 'no owner')
        role = await _directory_role(mode, key)
        arow = await access.get_row(mode, key) if role else None
    else:
        _refuse(row, f'unknown login method {mode!r}')
    if role not in access.ROLES:
        _refuse(row, 'the owner has no role')
    if scope not in (row.get('scopes') or []):
        log.warning('API token %s of %s used without the %s scope', row.get('prefix'), row.get('owner'), scope)
        raise TokenError('INSUFFICIENT_SCOPE', f'This token is not valid for the {scope} scope.', 403, scope=scope)
    host_scope = narrow(access.scope_for(role, access.row_servers(arow)), row.get('servers'))
    await _touch(row, ip)
    return Principal(token=row, login=login, mode=mode, role=role, scope=host_scope)


_last_used: Dict[str, float] = {}


async def _touch(row: dict, ip: str):
    now = time.monotonic()
    if now - _last_used.get(row['id'], -LAST_USED_EVERY) < LAST_USED_EVERY:
        return
    _last_used[row['id']] = now
    if len(_last_used) > 10000:
        _last_used.clear()
    try:
        tbl, conn = await _table()
        await run(tbl.get(row['id']).update({'last_used_at': r.now(), 'last_used_ip': (ip or '')[:64] or None}), conn)
    except Exception:       # never fail a request over this
        log.exception('Could not record the use of API token %s', row.get('prefix'))


class RateLimiter:
    """Sliding window of :data:`RATE_WINDOW` seconds per token id (in memory, per worker)."""

    def __init__(self):
        self._hits: Dict[str, Deque[float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str, limit: int) -> int:
        """Count a request; returns 0 when allowed, else the seconds to wait."""
        now = time.monotonic()
        with self._lock:
            dq = self._hits.setdefault(key, deque())
            while dq and dq[0] <= now - RATE_WINDOW:
                dq.popleft()
            if limit > 0 and len(dq) >= limit:
                return max(int(dq[0] + RATE_WINDOW - now) + 1, 1)
            dq.append(now)
            if len(self._hits) > 10000:
                for k in [k for k, d in self._hits.items() if not d or d[-1] <= now - RATE_WINDOW]:
                    del self._hits[k]
            return 0

    def reset(self):
        with self._lock:
            self._hits.clear()


rate_limiter = RateLimiter()


def bearer(headers) -> Optional[str]:
    """The token of ``Authorization: Bearer <token>`` (None when there is no such header)."""
    h = headers.get('Authorization', '')
    if not h:
        return None
    scheme, _, value = h.partition(' ')
    if scheme.lower() != 'bearer':
        return None
    return value.strip()
