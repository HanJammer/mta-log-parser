"""
Authentication: local accounts (table ``auth``, hashed passwords), optional LDAP and (2.11) Microsoft Entra ID
(:mod:`mlp.entra`).

Local account rows look like ``{"id": <login>, "password_hash": <werkzeug hash>}``. Rows written by
1.x hold a plaintext ``password`` field; they keep working and are upgraded to a hash on the first
successful login.

``python-ldap`` is imported lazily, only when ``LDAP_CONNECT`` is configured, so the app runs without it.
"""
import asyncio
import hashlib
import hmac
import logging
import re
from typing import List, Optional, Tuple

from werkzeug.security import check_password_hash, generate_password_hash

from mlp import settings
from mlp.core import get_rethink

log = logging.getLogger(__name__)

AUTH_TABLE = 'auth'

LOGIN_RE = re.compile(r'^[A-Za-z0-9._@-]{3,64}$')
PASSWORD_MIN_LEN = 8
PASSWORD_MAX_LEN = 1024

# Used to spend the same time on unknown logins as on known ones.
_DUMMY_HASH = generate_password_hash('not-a-real-password-' + 'x' * 16)


class AuthError(Exception):
    """Authentication failed for a reason that should be shown as a specific error code."""

    def __init__(self, error_code: str, message: str, status: int = 401):
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.status = status


MODES = ('local', 'ldap', 'entra')


def auth_mode() -> str:
    """The login method: ``AUTH_MODE`` (2.11), or for ``auto`` LDAP when ``LDAP_CONNECT`` is set, else local accounts."""
    mode = (settings.auth_mode or 'auto').lower()
    if mode in MODES:
        return mode
    return 'ldap' if settings.ldap_connect else 'local'


def directory_mode(mode: str) -> bool:
    """Roles come from a directory (LDAP groups, Entra ID groups) and are re-checked periodically."""
    return mode in ('ldap', 'entra')


def groups_configured(mode: str) -> bool:
    """LDAP without groups = every user is an admin; Entra always reads its groups (an empty config refuses login)."""
    return mode == 'entra' or ldap_groups_configured()


def group_fingerprint(mode: str) -> str:
    if mode == 'entra':
        from mlp import entra
        return entra.group_fingerprint()
    return ldap_group_fingerprint()


async def directory_role(mode: str, key: str) -> Tuple[bool, Optional[str], Optional[str]]:
    """
    ``(found, role, display login)`` of a directory user for the periodic re-check (LDAP: the login; Entra: the oid,
    the display login is the current UPN). Raises AuthError when the directory cannot be asked.
    """
    if mode == 'entra':
        from mlp import entra
        res = await entra.lookup(key)
        return res.found, res.role if res.found and res.enabled else None, res.upn or None
    found, role = await ldap_lookup_role(key)
    return found, role, None


def unreachable_code(mode: str) -> str:
    return 'ENTRA_UNREACHABLE' if mode == 'entra' else 'LDAP_UNREACHABLE'


def validate_login(login) -> Optional[str]:
    """Return an error message if ``login`` is not an acceptable new account name."""
    if not isinstance(login, str) or not LOGIN_RE.match(login):
        return 'Login must be 3-64 characters: letters, digits, ".", "_", "@" or "-".'
    return None


def validate_password(password) -> Optional[str]:
    if not isinstance(password, str) or len(password) < PASSWORD_MIN_LEN:
        return f'Password must be at least {PASSWORD_MIN_LEN} characters long.'
    if len(password) > PASSWORD_MAX_LEN:
        return f'Password must be at most {PASSWORD_MAX_LEN} characters long.'
    return None


def password_version(row: dict) -> str:
    """Short fingerprint of the stored credential; sessions carry it so a password change logs other sessions out."""
    secret = row.get('password_hash') or row.get('password') or ''
    return hashlib.sha256(('mlp-pwv:' + secret).encode('utf-8')).hexdigest()[:16]


async def _hash(password: str) -> str:
    return await asyncio.to_thread(generate_password_hash, password)


async def _check(pwhash: str, password: str) -> bool:
    return await asyncio.to_thread(check_password_hash, pwhash, password)


# --- local account store -----------------------------------------------------------------------

async def _table():
    r, conn, _ = await get_rethink()
    return r.table(AUTH_TABLE), conn


async def get_user(login: str) -> Optional[dict]:
    if not isinstance(login, str) or not login:
        return None
    tbl, conn = await _table()
    return await tbl.get(login).run(conn)


async def count_users() -> int:
    tbl, conn = await _table()
    return await tbl.count().run(conn)


async def list_users() -> List[dict]:
    tbl, conn = await _table()
    logins = await tbl.pluck('id').order_by('id').run(conn, array_limit=settings.rethink_arr_limit)
    return [{'login': u['id']} for u in logins]


async def create_user(login: str, password: str) -> bool:
    """Create an account. Returns False if the login already exists."""
    tbl, conn = await _table()
    res = await tbl.insert({'id': login, 'password_hash': await _hash(password)}, conflict='error').run(conn)
    return res.get('inserted', 0) == 1


async def set_password(login: str, password: str) -> Optional[dict]:
    """Replace the password of an existing account. Returns the new row, or None if it does not exist."""
    tbl, conn = await _table()
    row = {'id': login, 'password_hash': await _hash(password)}
    if await tbl.get(login).run(conn) is None:
        return None
    await tbl.get(login).replace(row).run(conn)
    return row


async def delete_user(login: str) -> bool:
    tbl, conn = await _table()
    res = await tbl.get(login).delete().run(conn)
    return res.get('deleted', 0) == 1


async def authenticate_local(login: str, password: str) -> Optional[dict]:
    """
    Check a local login. Returns the (possibly upgraded) account row on success, else None.
    Legacy plaintext rows are re-written with a password hash after a successful login.
    """
    row = await get_user(login)
    if row is None:
        await _check(_DUMMY_HASH, password)
        return None
    if row.get('password_hash'):
        return row if await _check(row['password_hash'], password) else None

    legacy = row.get('password')
    if not isinstance(legacy, str) or not legacy:
        await _check(_DUMMY_HASH, password)
        return None
    if not hmac.compare_digest(legacy.encode('utf-8'), password.encode('utf-8')):
        return None
    new_row = {'id': row['id'], 'password_hash': await _hash(password)}
    tbl, conn = await _table()
    await tbl.get(row['id']).replace(new_row).run(conn)
    log.info('Upgraded legacy plaintext password of account %r to a hash.', row['id'])
    return new_row


# --- LDAP --------------------------------------------------------------------------------------
#
# Flow per server of LDAP_CONNECT (tried in order; the next one only when a server cannot be reached):
#   1. bind as the service account (LDAP_BIND_DN), 2. search LDAP_SEARCHBASE for the login in any of the
#   LDAP_USERNAME_ATTR attributes, 3. bind as the one entry found, on the same server.
# Every failure is logged with the step, the server, python-ldap's desc + info (AD puts its "data 52e"-style
# sub-code and referral targets there) and a hint. Clients only get a generic error code.
# Referrals are reported, never followed: following one would send the service password to a host named
# by a server response.

def _import_ldap():
    try:
        import ldap  # noqa
        import ldap.filter  # noqa
    except ImportError as e:  # pragma: no cover - depends on the environment
        raise AuthError('LDAP_UNAVAILABLE', 'LDAP_CONNECT is set but python-ldap is not installed.', 500) from e
    return ldap


def ldap_servers() -> List[str]:
    """``LDAP_CONNECT``: one or more server URLs separated by spaces or commas, tried in this order."""
    return [u for u in re.split(r'[\s,]+', settings.ldap_connect or '') if u]


def ldap_username_attrs() -> List[str]:
    """``LDAP_USERNAME_ATTR``: one or more attributes the login may match (``sAMAccountName,userPrincipalName``)."""
    return [a for a in re.split(r'[\s,]+', settings.ldap_username_attr or '') if a] or ['sAMAccountName']


_FILTER_HELP = ('LDAP_SEARCHFILTER must contain two %s - the attribute and the login - e.g. (%s=%s) or '
                '(&(objectClass=user)(%s=%s))')
_URL_RE = re.compile(r'^(ldaps?://[^/\s]+|ldapi://\S*)', re.IGNORECASE)
_URL_HELP = 'LDAP_CONNECT entries must be LDAP URLs such as ldaps://dc.example.com:636 or ldap://dc.example.com:389'


def ldap_filter(login: str, escape) -> str:
    """The search filter: ``LDAP_SEARCHFILTER`` applied to every username attribute, OR-ed."""
    value = escape(login)
    parts = []
    for attr in ldap_username_attrs():
        try:
            p = settings.ldap_searchfilter % (attr, value)
        except (TypeError, ValueError) as e:
            log.error('LDAP: invalid LDAP_SEARCHFILTER %r (%s) - %s.', settings.ldap_searchfilter, e, _FILTER_HELP)
            raise AuthError('LDAP_CONFIG_ERROR', 'LDAP is misconfigured.', 500) from e
        parts.append(p if p.startswith('(') else f'({p})')
    return parts[0] if len(parts) == 1 else '(|' + ''.join(parts) + ')'


def _info(e) -> dict:
    """python-ldap puts ``{result, desc, info, matched, ...}`` in ``e.args[0]``."""
    try:
        if e.args and isinstance(e.args[0], dict):
            return e.args[0]
    except Exception:
        pass
    return {}


def _ldap_err(e) -> str:
    """``desc`` plus ``info`` of a python-ldap error, on one line."""
    d = _info(e)
    if not d:
        return str(e) or type(e).__name__
    desc = str(d.get('desc') or type(e).__name__)
    info = str(d.get('info') or '').replace('\n', ' ').replace('\t', ' ').replace('\x00', '').strip()
    return f'{desc} ({info})' if info else desc


_REF_RE = re.compile(r"(ldaps?://[^\s'\"]+)|ref \d+: '([^']+)'", re.IGNORECASE)


def _referral_target(e) -> str:
    m = _REF_RE.search(str(_info(e).get('info') or ''))
    return (m.group(1) or m.group(2)) if m else ''


def _ldap_hint(ldap, e, step: str, url: str) -> str:
    """What to check, for the failures that can be recognised. Empty if nothing specific."""
    def isa(name):
        cls = getattr(ldap, name, None)
        return isinstance(cls, type) and isinstance(e, cls)

    if isa('REFERRAL'):
        target = _referral_target(e) or 'another server'
        return (f'LDAP_SEARCHBASE is not held by {url}; it refers to {target}. Point LDAP_CONNECT at a domain '
                f'controller of the domain that holds LDAP_SEARCHBASE, or - Active Directory forest - at a Global '
                f'Catalog (ldaps://<dc>:3269, ldap://<dc>:3268). Referrals are not followed.')
    if isa('NO_SUCH_OBJECT'):
        return (f'LDAP_SEARCHBASE does not exist on {url}, or the service account may not read it. '
                f'Check the DN and the account\'s permissions.')
    if isa('SERVER_DOWN') or isa('CONNECT_ERROR') or isa('TIMEOUT'):
        tls = ' For ldaps:// also check that the server certificate is trusted (see the CA lines in build/Dockerfile) ' \
              'and issued for this host name.' if url.lower().startswith('ldaps') else ''
        return f'Check the host name, port and firewall.{tls}'
    if isa('INVALID_CREDENTIALS') and step == 'service bind':
        return ('Check LDAP_BIND_DN and LDAP_BIND_DN_PWD (Active Directory: "data 52e" = wrong password, '
                '"data 525" = no such user, "data 533" = disabled, "data 532"/"data 773" = password expired / '
                'must change, "data 775" = locked).')
    if isa('INVALID_DN_SYNTAX') and step.startswith('user bind') and settings.ldap_username_domain_part:
        return ('LDAP_USERNAME_DOMAIN_PART makes the user bind as login@domain, which only Active Directory '
                'accepts; leave it empty to bind with the DN of the entry found.')
    if isa('FILTER_ERROR'):
        return 'LDAP_SEARCHFILTER / LDAP_USERNAME_ATTR give an invalid filter.'
    if isa('STRONG_AUTH_REQUIRED') or isa('CONFIDENTIALITY_REQUIRED'):
        return 'The server requires an encrypted connection: use ldaps:// in LDAP_CONNECT.'
    return ''


def _log_ldap_failure(ldap, e, step: str, url: str, level=logging.ERROR, extra: str = ''):
    hint = _ldap_hint(ldap, e, step, url)
    log.log(level, 'LDAP %s failed on %s%s: %s%s', step, url, extra, _ldap_err(e), f' - {hint}' if hint else '')


def _unreachable_errors(ldap) -> tuple:
    return tuple(c for c in (getattr(ldap, n, None) for n in ('SERVER_DOWN', 'CONNECT_ERROR', 'TIMEOUT'))
                 if isinstance(c, type)) or (type('NoSuchError', (Exception,), {}),)


def _ldap_connection(ldap, url: str):
    """A configured connection; ValueError for an entry of LDAP_CONNECT that is not an LDAP URL."""
    if not _URL_RE.match(url):
        raise ValueError(f'{url!r} is not an LDAP URL. {_URL_HELP}.')
    try:
        conn = ldap.initialize(url)
    except ldap.LDAPError as e:
        raise ValueError(f'{url!r} is not a valid LDAP URL ({_ldap_err(e)}). {_URL_HELP}.') from e
    conn.protocol_version = settings.ldap_version
    conn.set_option(ldap.OPT_REFERRALS, 0)
    conn.set_option(ldap.OPT_NETWORK_TIMEOUT, settings.ldap_timeout)
    conn.set_option(ldap.OPT_TIMEOUT, settings.ldap_timeout)
    return conn


def _unbind(conn):
    try:
        conn.unbind_s()
    except Exception:
        pass


def _first_value(attrs: dict, name: str) -> str:
    for k, v in (attrs or {}).items():
        if k.lower() == name.lower() and v:
            first = v[0]
            return first.decode('utf-8', 'replace') if isinstance(first, bytes) else str(first)
    return ''


def _user_bind_name(login: str, user_dn: str, attrs: dict) -> str:
    """
    Who to bind as: ``login@LDAP_USERNAME_DOMAIN_PART`` for a plain login (1.x behaviour); for a login that
    already has a domain (userPrincipalName) the entry's userPrincipalName, else its DN.
    """
    if '@' in login:
        return _first_value(attrs, 'userPrincipalName') or user_dn
    if settings.ldap_username_domain_part:
        return f'{login}@{settings.ldap_username_domain_part}'
    return user_dn


def _search_attrs() -> List[str]:
    attrs = ldap_username_attrs()
    if 'userPrincipalName' not in attrs:
        attrs = attrs + ['userPrincipalName']
    if ldap_groups_configured() and settings.ldap_group_membership == 'memberof':
        attrs = attrs + ['memberOf']
    return attrs


def _ldap_authenticate_sync(login: str, password: str) -> Optional[Tuple[str, Optional[str]]]:
    """
    Blocking LDAP check. Returns ``(account name, role)`` - the name to use for the session (the value of the first
    LDAP_USERNAME_ATTR, e.g. the sAMAccountName also when the user typed the userPrincipalName) and the role from the
    LDAP groups (``None`` = no access) - or None for bad credentials / unknown user. Raises AuthError when LDAP itself
    fails.
    """
    ldap = _import_ldap()
    servers = ldap_servers()
    unreachable = _unreachable_errors(ldap)
    criteria = ldap_filter(login, ldap.filter.escape_filter_chars)
    attrs = _search_attrs()

    for i, url in enumerate(servers):
        failover = ' (trying the next server)' if i + 1 < len(servers) else ''
        try:
            conn = _ldap_connection(ldap, url)
        except ValueError as e:
            log.error('LDAP: %s%s', e, failover)
            continue
        try:
            try:
                conn.simple_bind_s(settings.ldap_bind_dn, settings.ldap_bind_dn_pwd)
            except unreachable as e:
                _log_ldap_failure(ldap, e, 'service bind', url, logging.WARNING, failover)
                continue
            except ldap.LDAPError as e:
                _log_ldap_failure(ldap, e, 'service bind', url)
                if isinstance(e, ldap.INVALID_CREDENTIALS):
                    raise AuthError('LDAP_BIND_ERROR', 'LDAP service account bind failed.', 500)
                raise AuthError('LDAP_ERROR', 'LDAP server error.', 502)
            try:
                result = conn.search_s(settings.ldap_searchbase, ldap.SCOPE_SUBTREE, criteria, attrs)
            except unreachable as e:
                _log_ldap_failure(ldap, e, 'search', url, logging.WARNING, failover)
                continue
            except ldap.LDAPError as e:
                _log_ldap_failure(ldap, e, 'search', url, extra=f' (base {settings.ldap_searchbase!r}, filter {criteria})')
                raise AuthError('LDAP_ERROR', 'LDAP server error.', 502)
        finally:
            _unbind(conn)

        # Search continuation references come back with dn None; exactly one real entry must match.
        entries = [(dn, a) for dn, a in (result or []) if dn]
        if len(entries) != 1:
            if entries:
                log.warning('LDAP: search for %r on %s returned %d entries - refusing login.', login, url, len(entries))
            else:
                log.info('LDAP: no entry for %r under %r on %s.', login, settings.ldap_searchbase, url)
            return None

        user_dn, user_attrs = entries[0]
        bind_name = _user_bind_name(login, user_dn, user_attrs)
        uconn = _ldap_connection(ldap, url)
        try:
            uconn.simple_bind_s(bind_name, password)
        except ldap.INVALID_CREDENTIALS as e:
            # AD tells wrong password / expired / locked apart in "data ...": useful for the admin, not for the client
            log.info('LDAP: bind as %r on %s rejected: %s', bind_name, url, _ldap_err(e))
            return None
        except ldap.LDAPError as e:
            _log_ldap_failure(ldap, e, f'user bind as {bind_name!r}', url)
            raise AuthError('LDAP_ERROR', 'LDAP server error.', 502)
        finally:
            _unbind(uconn)
        name = _first_value(user_attrs, ldap_username_attrs()[0]) or login
        return name, _role_on_server(ldap, url, user_dn, user_attrs, name)

    log.error('LDAP: none of the LDAP_CONNECT servers could be reached (%s).', ', '.join(servers) or 'none configured')
    raise AuthError('LDAP_UNREACHABLE', 'The LDAP server is not reachable.', 503)


async def authenticate_ldap_user(login: str, password: str) -> Optional[Tuple[str, Optional[str]]]:
    """``(account name, role)`` for the session, or None. See :func:`_ldap_authenticate_sync`."""
    # An empty password would make simple_bind_s an anonymous (unauthenticated) bind that "succeeds".
    if not password or not login or not LOGIN_RE.match(login):
        return None
    return await asyncio.to_thread(_ldap_authenticate_sync, login, password)


async def authenticate_ldap(login: str, password: str) -> Optional[str]:
    """The account name for the session, or None (the role is not looked at)."""
    res = await authenticate_ldap_user(login, password)
    return res[0] if res else None


# --- LDAP groups -> roles (2.8) ---------------------------------------------------------------------
#
# LDAP_ADMIN_GROUP / LDAP_OPERATOR_GROUP: a DN, or a name resolved to exactly one group DN (cn=<name> under
# LDAP_GROUP_SEARCHBASE, default LDAP_SEARCHBASE). DNs are compared, never names: a group with the same name in another
# OU does not count. Membership (LDAP_GROUP_MEMBERSHIP): memberof = the user's memberOf values; nested = Active
# Directory's LDAP_MATCHING_RULE_IN_CHAIN on the user entry (nested groups too); member = the group entry lists the user
# (member / uniqueMember = DN, memberUid = login). Read with the service account, referrals never followed.

MATCHING_RULE_IN_CHAIN = '1.2.840.113556.1.4.1941'
_GROUP_CLASSES = '(|(objectClass=group)(objectClass=groupOfNames)(objectClass=groupOfUniqueNames)(objectClass=posixGroup))'


def ldap_groups_configured() -> bool:
    """No group configured = every LDAP user who can log in is an admin (as before 2.8)."""
    return bool((settings.ldap_admin_group or '').strip() or (settings.ldap_operator_group or '').strip())


def ldap_group_fingerprint() -> str:
    """Changes whenever a setting that decides LDAP roles changes (sessions then re-check at once)."""
    parts = (settings.ldap_connect, settings.ldap_searchbase, settings.ldap_admin_group, settings.ldap_operator_group,
             settings.ldap_group_membership, settings.ldap_group_searchbase, settings.ldap_default_role)
    return hashlib.sha256('\x1f'.join(str(p or '') for p in parts).encode('utf-8')).hexdigest()[:12]


def _norm_dn(dn: str) -> str:
    return re.sub(r'\s*([,=+])\s*', r'\1', (dn or '').strip()).lower()


def _all_values(attrs: dict, name: str) -> List[str]:
    for k, v in (attrs or {}).items():
        if k.lower() == name.lower():
            return [x.decode('utf-8', 'replace') if isinstance(x, bytes) else str(x) for x in (v or [])]
    return []


GLOBAL_CATALOG_PORTS = (3268, 3269)
_gc_warned: set = set()


def _is_global_catalog(url: str) -> bool:
    m = re.search(r':(\d+)/?$', (url or '').strip())
    return bool(m) and int(m.group(1)) in GLOBAL_CATALOG_PORTS


def _group_scope(attrs: dict) -> Optional[str]:
    """Active Directory group scope from groupType (None for other directories)."""
    try:
        gt = int(_all_values(attrs, 'groupType')[0])
    except (IndexError, ValueError):
        return None
    return 'universal' if gt & 0x8 else 'global' if gt & 0x2 else 'domain local' if gt & 0x4 else None


def _check_group_scope(dn: str, scope: Optional[str], url: str, out=None):
    """
    A Global Catalog (port 3268/3269) holds the members of universal groups only, for every domain but its own: the
    members of a global or domain local group of another domain are missing there and nobody is found in it.
    """
    if not scope or scope == 'universal' or not _is_global_catalog(url):
        return
    hint = (f'{url} is a Global Catalog: for a {scope} group of another domain it has no members, so nobody is found '
            f'in it. Make the group universal, or use a domain controller of that domain on port 636 (ldaps) / 389.')
    if out:
        out(f'  WARN  {hint}')
    elif (url, dn) not in _gc_warned:
        _gc_warned.add((url, dn))
        log.warning('LDAP: group %r - %s', dn, hint)


def _resolve_group_dn(ldap, conn, name: str, url: str, out=None) -> Optional[str]:
    """The DN of a configured group: as given when it is a DN, else the one group named so."""
    name = (name or '').strip()
    if '=' in name:
        if out:         # ldaptest: read its scope too (the login path does not spend a query on it)
            try:
                res = conn.search_s(name, getattr(ldap, 'SCOPE_BASE', 0), '(objectClass=*)', ['groupType'])
                scope = _group_scope(res[0][1]) if res else None
            except ldap.LDAPError:
                scope = None
            out(f'  ok    group {name!r}' + (f' ({scope} group)' if scope else ''))
            _check_group_scope(name, scope, url, out)
        return name
    base = settings.ldap_group_searchbase or settings.ldap_searchbase
    flt = f'(&{_GROUP_CLASSES}(cn={ldap.filter.escape_filter_chars(name)}))'
    try:
        result = conn.search_s(base, ldap.SCOPE_SUBTREE, flt, ['cn', 'groupType'])
    except ldap.LDAPError as e:
        _log_ldap_failure(ldap, e, f'group search for {name!r}', url, extra=f' (base {base!r})')
        raise AuthError('LDAP_ERROR', 'LDAP server error.', 502)
    dns = [dn for dn, _ in (result or []) if dn]
    if len(dns) != 1:
        msg = (f'group {name!r} not found under {base!r}' if not dns else
               f'group name {name!r} matches {len(dns)} groups under {base!r} - configure its DN instead')
        log.error('LDAP: %s.', msg)
        if out:
            out(f'  FAIL  {msg}')
        return None
    scope = _group_scope(next(a for dn, a in result if dn == dns[0]) or {})
    if out:
        out(f'  ok    group {name!r} = {dns[0]}' + (f' ({scope} group)' if scope else ''))
    _check_group_scope(dns[0], scope, url, out)
    return dns[0]


def _is_member(ldap, conn, group_dn: str, user_dn: str, user_attrs: dict, name: str, url: str) -> bool:
    mode = settings.ldap_group_membership
    esc = ldap.filter.escape_filter_chars
    scope_base = getattr(ldap, 'SCOPE_BASE', 0)
    if mode == 'memberof':
        wanted = _norm_dn(group_dn)
        return any(_norm_dn(v) == wanted for v in _all_values(user_attrs, 'memberOf'))
    try:
        if mode == 'nested':
            res = conn.search_s(user_dn, scope_base, f'(memberOf:{MATCHING_RULE_IN_CHAIN}:={esc(group_dn)})', ['1.1'])
        else:
            res = conn.search_s(group_dn, scope_base,
                                f'(|(member={esc(user_dn)})(uniqueMember={esc(user_dn)})(memberUid={esc(name)}))',
                                ['1.1'])
    except ldap.LDAPError as e:
        if isinstance(e, getattr(ldap, 'NO_SUCH_OBJECT', ())):
            log.error('LDAP: group %r does not exist on %s.', group_dn, url)
            return False
        _log_ldap_failure(ldap, e, f'membership check ({mode}) of {user_dn!r} in {group_dn!r}', url)
        raise AuthError('LDAP_ERROR', 'LDAP server error.', 502)
    return any(dn for dn, _ in (res or []))


def _role_with_conn(ldap, conn, url: str, user_dn: str, user_attrs: dict, name: str, out=None) -> Optional[str]:
    """Role from the groups, on a connection bound as the service account."""
    for role, group in (('admin', settings.ldap_admin_group), ('operator', settings.ldap_operator_group)):
        if not (group or '').strip():
            continue
        gdn = _resolve_group_dn(ldap, conn, group, url, out)
        if gdn and _is_member(ldap, conn, gdn, user_dn, user_attrs, name, url):
            if out:
                out(f'  ok    member of the {role} group ({settings.ldap_group_membership})')
            return role
        if out and gdn:
            out(f'  info  not a member of the {role} group ({settings.ldap_group_membership})')
    role = 'operator' if settings.ldap_default_role == 'operator' else None
    if out:
        out(f'  info  in no group: LDAP_DEFAULT_ROLE={settings.ldap_default_role}')
    return role


def _service_connection(ldap, url: str):
    conn = _ldap_connection(ldap, url)
    try:
        conn.simple_bind_s(settings.ldap_bind_dn, settings.ldap_bind_dn_pwd)
    except Exception:
        _unbind(conn)
        raise
    return conn


def _role_on_server(ldap, url: str, user_dn: str, user_attrs: dict, name: str) -> Optional[str]:
    """Role of a user who just bound on ``url``: ``admin`` when no group is configured."""
    if not ldap_groups_configured():
        return 'admin'
    try:
        conn = _service_connection(ldap, url)
    except ldap.LDAPError as e:
        _log_ldap_failure(ldap, e, 'service bind (groups)', url)
        raise AuthError('LDAP_ERROR', 'LDAP server error.', 502)
    try:
        return _role_with_conn(ldap, conn, url, user_dn, user_attrs, name)
    finally:
        _unbind(conn)


def _ldap_lookup_role_sync(login: str) -> Tuple[bool, Optional[str]]:
    """
    Periodic re-check without the user's password: ``(found, role)`` read with the service account. Raises AuthError
    when no server answers or LDAP fails (the caller keeps the current role for a while).
    """
    ldap = _import_ldap()
    servers = ldap_servers()
    unreachable = _unreachable_errors(ldap)
    criteria = ldap_filter(login, ldap.filter.escape_filter_chars)
    for i, url in enumerate(servers):
        try:
            conn = _service_connection(ldap, url)
        except ValueError as e:
            log.error('LDAP: %s', e)
            continue
        except unreachable as e:
            _log_ldap_failure(ldap, e, 'service bind (role check)', url, logging.WARNING)
            continue
        except ldap.LDAPError as e:
            _log_ldap_failure(ldap, e, 'service bind (role check)', url)
            raise AuthError('LDAP_ERROR', 'LDAP server error.', 502)
        try:
            try:
                result = conn.search_s(settings.ldap_searchbase, ldap.SCOPE_SUBTREE, criteria, _search_attrs())
            except unreachable as e:
                _log_ldap_failure(ldap, e, 'search (role check)', url, logging.WARNING)
                continue
            except ldap.LDAPError as e:
                _log_ldap_failure(ldap, e, 'search (role check)', url)
                raise AuthError('LDAP_ERROR', 'LDAP server error.', 502)
            entries = [(dn, a) for dn, a in (result or []) if dn]
            if len(entries) != 1:
                log.info('LDAP role check: %d entries for %r on %s - ending the session.', len(entries), login, url)
                return False, None
            user_dn, user_attrs = entries[0]
            return True, _role_with_conn(ldap, conn, url, user_dn, user_attrs, login)
        finally:
            _unbind(conn)
    raise AuthError('LDAP_UNREACHABLE', 'The LDAP server is not reachable.', 503)


async def ldap_lookup_role(login: str) -> Tuple[bool, Optional[str]]:
    if not ldap_groups_configured():
        return True, 'admin'
    return await asyncio.to_thread(_ldap_lookup_role_sync, login)


# --- LDAP diagnostics (manage.py ldaptest) ----------------------------------------------------

def ldap_diagnose(login: str, password: str = '', out=print) -> bool:
    """
    Walk through the LDAP login of ``login`` on every configured server and print each step with the raw
    error and a hint. Never prints passwords. Returns True if the whole check (incl. the user bind, when a
    password is given) passed on some server.
    """
    try:
        ldap = _import_ldap()
    except AuthError as e:
        out(f'FAIL  {e.message}')
        return False
    servers = ldap_servers()
    attrs = ldap_username_attrs()
    out(f'Servers (LDAP_CONNECT): {", ".join(servers) or "-- none --"}')
    out(f'Service account (LDAP_BIND_DN): {settings.ldap_bind_dn or "-- empty --"} '
        f'(password {"set" if settings.ldap_bind_dn_pwd else "EMPTY"})')
    out(f'Search base (LDAP_SEARCHBASE): {settings.ldap_searchbase or "-- empty --"}')
    try:
        criteria = ldap_filter(login, ldap.filter.escape_filter_chars)
    except AuthError:
        out(f'FAIL  LDAP_SEARCHFILTER {settings.ldap_searchfilter!r}: {_FILTER_HELP}.')
        return False
    out(f'Filter: {criteria}')
    out(f'LDAP_USERNAME_DOMAIN_PART: {settings.ldap_username_domain_part or "-- empty --"}, '
        f'LDAP_VERSION: {settings.ldap_version}, LDAP_TIMEOUT: {settings.ldap_timeout}s')
    if ldap_groups_configured():
        out(f'Groups: admin {settings.ldap_admin_group or "-- none --"}, operator '
            f'{settings.ldap_operator_group or "-- none --"}, membership {settings.ldap_group_membership}, default '
            f'role {settings.ldap_default_role}')
    else:
        out('Groups: none configured - every user who can log in is an admin')
    if not LOGIN_RE.match(login or ''):
        out('FAIL  the login page accepts only 3-64 characters: letters, digits, ".", "_", "@" and "-".')
        return False
    if not servers:
        return False

    def fail(e, step, url):
        out(f'  FAIL  {step}: {_ldap_err(e)}')
        hint = _ldap_hint(ldap, e, step, url)
        if hint:
            out(f'        hint: {hint}')

    ok_any = False
    for url in servers:
        out(f'\n{url}')
        try:
            conn = _ldap_connection(ldap, url)
        except ValueError as e:
            out(f'  FAIL  {e}')
            continue
        try:
            try:
                conn.simple_bind_s(settings.ldap_bind_dn, settings.ldap_bind_dn_pwd)
                out('  ok    service bind')
            except ldap.LDAPError as e:
                fail(e, 'service bind', url)
                continue
            try:
                result = conn.search_s(settings.ldap_searchbase, ldap.SCOPE_SUBTREE, criteria, _search_attrs())
            except ldap.LDAPError as e:
                fail(e, 'search', url)
                continue
            entries = [(dn, a) for dn, a in (result or []) if dn]
            role_lines = []
            if len(entries) == 1 and ldap_groups_configured():
                try:
                    role = _role_with_conn(ldap, conn, url, entries[0][0], entries[0][1],
                                           _first_value(entries[0][1], attrs[0]) or login, role_lines.append)
                    role_lines.append(f'  ok    role: {role or "none (login refused)"}')
                except AuthError:
                    role_lines.append('  FAIL  group lookup failed (details in the server log)')
            elif len(entries) == 1:
                role_lines.append('  ok    role: admin (no groups configured)')
        finally:
            _unbind(conn)
        refs = [r for dn, r in (result or []) if not dn]
        out(f'  ok    search: {len(entries)} entr{"y" if len(entries) == 1 else "ies"}'
            + (f', {len(refs)} search reference(s) not followed' if refs else ''))
        for dn, a in entries[:5]:
            shown = ', '.join(f'{k}={_first_value(a, k)}' for k in a)
            out(f'        {dn}' + (f'  [{shown}]' if shown else ''))
        for ln in role_lines:
            out(ln)
        if len(entries) != 1:
            out('  FAIL  exactly one entry must match the login' if entries else
                '  FAIL  the login was not found: check LDAP_SEARCHBASE, LDAP_USERNAME_ATTR and LDAP_SEARCHFILTER')
            continue
        user_dn, user_attrs = entries[0]
        bind_name = _user_bind_name(login, user_dn, user_attrs)
        session_name = _first_value(user_attrs, attrs[0]) or login
        if not password:
            out(f'  skip  user bind as {bind_name!r} (no password given); session login would be {session_name!r}')
            ok_any = True
            continue
        uconn = _ldap_connection(ldap, url)
        try:
            uconn.simple_bind_s(bind_name, password)
            out(f'  ok    user bind as {bind_name!r}; session login: {session_name!r}')
            ok_any = True
        except ldap.LDAPError as e:
            fail(e, f'user bind as {bind_name!r}', url)
        finally:
            _unbind(uconn)
    return ok_any
