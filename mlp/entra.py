"""
Microsoft Entra ID sign-in (2.11): OpenID Connect (authorization code + PKCE) against one tenant, roles from Entra ID
groups read through Microsoft Graph with application permissions. See docs/DESIGN-v2.md, "Microsoft Entra ID sign-in",
for the contract and the Microsoft documentation it follows.

Built from Microsoft's documentation only and not yet run against a real tenant. Everything that talks to Microsoft
goes through :data:`transport` (tests replace it); every request has a timeout. Nothing here logs or returns a secret,
an authorization code, the PKCE verifier or a token.
"""
import asyncio
import base64
import hashlib
import hmac
import http.client
import json
import logging
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Dict, List, NamedTuple, Optional, Tuple

from mlp import settings
from mlp.settings_registry import ENTRA_REQUIRED, GUID_RE

log = logging.getLogger(__name__)

LOGIN_URL = 'https://login.microsoftonline.com'
GRAPH_URL = 'https://graph.microsoft.com'
OIDC_SCOPES = 'openid profile email'
GRAPH_SCOPE = 'https://graph.microsoft.com/.default'
CALLBACK_PATH = '/api/auth/entra/callback'
START_PATH = '/api/auth/entra/start'
FLOWS_TABLE = 'entra_flows'

TIMEOUT = 15
"""Seconds per request to Microsoft"""
SKEW = 120
"""Clock skew allowed for exp / nbf / iat (seconds)"""
FLOW_TTL = 600
"""A sign-in must come back within this many seconds"""
MAX_FLOWS = 5000
"""Pending sign-ins at most (all browsers); more -> ENTRA_BUSY"""
MAX_PENDING_PER_BROWSER = 5
MAX_STARTS_PER_IP = 30
"""Sign-ins one address may start within FLOW_TTL (so nobody fills MAX_FLOWS for everyone)"""
JWKS_TTL = 24 * 3600
JWKS_REFETCH = 60
"""An unknown kid fetches the keys again, at most this often (seconds)"""
NEXT_MAX = 512
MAX_BODY = 2 * 1024 * 1024

GRAPH_PERMISSIONS = 'User.Read.All and GroupMember.Read.All (type Application, with admin consent)'


# ----------------------------------------------------------------------------------------------------------------------
# configuration
# ----------------------------------------------------------------------------------------------------------------------

def tenant() -> str:
    return (settings.entra_tenant_id or '').strip().lower()


def client_id() -> str:
    return (settings.entra_client_id or '').strip().lower()


def missing_settings() -> List[str]:
    """Keys that keep the sign-in from working (empty, or not a GUID); empty list = usable."""
    out = []
    for key in ENTRA_REQUIRED:
        v = (getattr(settings, key.lower(), '') or '').strip()
        if not v or (key in ('ENTRA_TENANT_ID', 'ENTRA_CLIENT_ID') and not GUID_RE.match(v)):
            out.append(key)
    return out


def _hash(*parts) -> str:
    return hashlib.sha256('\x1f'.join(str(p or '') for p in parts).encode('utf-8')).hexdigest()[:12]


def group_fingerprint() -> str:
    """Changes whenever a setting that decides Entra roles changes (sessions and tokens then re-check at once)."""
    return _hash('entra', tenant(), client_id(), settings.entra_admin_group, settings.entra_operator_group,
                 settings.entra_default_role)


def flow_fingerprint() -> str:
    """A sign-in started under another tenant / client is not finished."""
    return _hash(tenant(), client_id())


def issuer() -> str:
    return f'{LOGIN_URL}/{tenant()}/v2.0'


def authorize_endpoint() -> str:
    return f'{LOGIN_URL}/{tenant()}/oauth2/v2.0/authorize'


def token_endpoint() -> str:
    return f'{LOGIN_URL}/{tenant()}/oauth2/v2.0/token'


def jwks_uri() -> str:
    return f'{LOGIN_URL}/{tenant()}/discovery/v2.0/keys'


def discovery_uri() -> str:
    return f'{LOGIN_URL}/{tenant()}/v2.0/.well-known/openid-configuration'


# ----------------------------------------------------------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------------------------------------------------------

class Response(NamedTuple):
    status: int
    headers: dict
    body: bytes


class EntraError(Exception):
    """A request to Microsoft failed. ``kind``: ``unreachable`` (network, timeout, 429, 5xx), ``rejected`` (Microsoft
    said no: 4xx), ``not_found`` (Graph 404), ``bad_answer``. ``message`` is safe to log and show (no secrets)."""

    def __init__(self, kind: str, message: str, status: int = 0, code: str = ''):
        super().__init__(message)
        self.kind, self.message, self.status, self.code = kind, message, status, code


def http_request(method: str, url: str, data: Optional[bytes], headers: Dict[str, str]) -> Response:
    """One HTTPS request (stdlib) with :data:`TIMEOUT`; an HTTP error status is returned, a network failure raises
    :class:`EntraError` (``unreachable``)."""
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return Response(r.status, dict(r.headers), r.read(MAX_BODY))
    except urllib.error.HTTPError as e:
        try:
            body = e.read(MAX_BODY) or b''
        except Exception:
            body = b''
        return Response(e.code, dict(e.headers or {}), body)
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as e:
        reason = getattr(e, 'reason', None) or e
        raise EntraError('unreachable', f'{urllib.parse.urlsplit(url).netloc} not reachable ({_short(reason)})')


transport: Callable[[str, str, Optional[bytes], Dict[str, str]], Response] = http_request
"""Replaced by the tests (fake Microsoft endpoints)"""


def _send(method: str, url: str, data: Optional[bytes] = None, headers: Optional[Dict[str, str]] = None) -> Response:
    return transport(method, url, data, dict(headers or {}))


def _short(e) -> str:
    return ' '.join(str(e).split())[:200] or type(e).__name__


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _b64url_decode(text: str) -> bytes:
    if not isinstance(text, str) or not re.match(r'^[A-Za-z0-9_-]*$', text):
        raise ValueError('not base64url')
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


def _json(resp: Response):
    try:
        return json.loads(resp.body or b'null')
    except ValueError:
        raise EntraError('bad_answer', f'the answer (HTTP {resp.status}) is not JSON', resp.status)


def error_text(resp: Response) -> Tuple[str, str]:
    """(code, message) of an Entra or Graph error answer, without trace ids, correlation ids and times."""
    try:
        data = json.loads(resp.body or b'{}')
    except ValueError:
        return '', resp.body[:200].decode('utf-8', 'replace')
    if not isinstance(data, dict):
        return '', ''
    if isinstance(data.get('error'), dict):     # Graph
        return str(data['error'].get('code') or '')[:80], _short(data['error'].get('message') or '')
    text = re.split(r'\s*(?:\r?\n|Trace ID:)', str(data.get('error_description') or ''))[0]
    return str(data.get('error') or '')[:80], _short(text)


def _failure(resp: Response, what: str) -> EntraError:
    code, text = error_text(resp)
    kind = 'unreachable' if resp.status == 429 or resp.status >= 500 else \
        'not_found' if resp.status == 404 else 'rejected'
    return EntraError(kind, f'{what} failed (HTTP {resp.status} {code}): {text}'.rstrip(': '), resp.status, code)


# ----------------------------------------------------------------------------------------------------------------------
# Graph (client credentials)
# ----------------------------------------------------------------------------------------------------------------------

_tokens: Dict[tuple, Tuple[str, float]] = {}
_lock = threading.Lock()


def _app_key() -> tuple:
    return tenant(), client_id(), hashlib.sha256((settings.entra_client_secret or '').encode('utf-8')).hexdigest()


def app_token(force: bool = False) -> str:
    """An app-only access token for Graph (cached until a minute before it expires)."""
    key = _app_key()
    with _lock:
        known = _tokens.get(key)
    if known and not force and time.time() < known[1] - 60:
        return known[0]
    form = {'client_id': client_id(), 'scope': GRAPH_SCOPE, 'grant_type': 'client_credentials',
            'client_secret': settings.entra_client_secret or ''}
    resp = _send('POST', token_endpoint(), urllib.parse.urlencode(form).encode('ascii'),
                 {'Content-Type': 'application/x-www-form-urlencoded', 'Accept': 'application/json'})
    if resp.status != 200:
        raise _failure(resp, 'Graph sign-in (client credentials)')
    data = _json(resp)
    try:
        token, until = str(data['access_token']), time.time() + float(data.get('expires_in') or 3599)
    except (KeyError, TypeError, ValueError):
        raise EntraError('bad_answer', 'Graph sign-in: the answer has no access token')
    with _lock:
        _tokens.clear()
        _tokens[key] = (token, until)
    return token


def _graph(method: str, path: str, body: Optional[dict] = None, what: str = 'Graph request') -> dict:
    data = json.dumps(body).encode('utf-8') if body is not None else None

    def once(force):
        headers = {'Authorization': f'Bearer {app_token(force)}', 'Accept': 'application/json'}
        if data is not None:
            headers['Content-Type'] = 'application/json'
        return _send(method, GRAPH_URL + path, data, headers)

    resp = once(False)
    if resp.status == 401:          # an expired or revoked token: once more with a new one
        resp = once(True)
    if resp.status != 200:
        raise _failure(resp, what)
    out = _json(resp)
    if not isinstance(out, dict):
        raise EntraError('bad_answer', f'{what}: unexpected answer')
    return out


def permission_hint(e: EntraError) -> str:
    if e.status in (401, 403):
        return f' - grant the app the Microsoft Graph permissions {GRAPH_PERMISSIONS}'
    return ''


@dataclass
class Group:
    ref: str
    id: str
    name: str


_groups: Dict[tuple, Tuple[Optional[Group], float]] = {}


def resolve_group(ref: str, out=None) -> Optional[Group]:
    """The group configured as ``ref``: an object id (read to confirm it exists) or a display name that matches exactly
    one group. None (logged) when there is no such group or the name is ambiguous; EntraError when Graph fails."""
    ref = (ref or '').strip()
    if not ref:
        return None
    key = (group_fingerprint(), ref)
    period = max(settings.role_recheck_minutes, 1) * 60
    with _lock:
        known = _groups.get(key)
    if known and time.monotonic() - known[1] < period and out is None:
        return known[0]
    if GUID_RE.match(ref):
        try:
            g = _graph('GET', f'/v1.0/groups/{ref.lower()}?$select=id,displayName', what=f'reading group {ref}')
            found: Optional[Group] = Group(ref, str(g.get('id') or ref).lower(), str(g.get('displayName') or ''))
            msg = ''
        except EntraError as e:
            if e.kind != 'not_found':
                raise
            found, msg = None, f'group {ref} does not exist in the tenant'
    else:
        flt = "displayName eq '" + ref.replace("'", "''") + "'"
        q = urllib.parse.urlencode({'$filter': flt, '$select': 'id,displayName', '$top': '5'},
                                   quote_via=urllib.parse.quote)
        data = _graph('GET', f'/v1.0/groups?{q}', what=f'looking up group {ref!r}')
        rows = [x for x in data.get('value') or [] if isinstance(x, dict) and x.get('id')]
        if len(rows) == 1:
            found, msg = Group(ref, str(rows[0]['id']).lower(), str(rows[0].get('displayName') or ref)), ''
        else:
            found = None
            msg = (f'no group named {ref!r}' if not rows else
                   f'group name {ref!r} matches {len(rows)} groups - configure its object ID instead')
    if found is None:
        log.error('Microsoft Entra ID: %s.', msg)
        if out:
            out(f'  FAIL  {msg}')
    elif out:
        out(f'  ok    group {ref!r} = {found.id} ({found.name})')
    with _lock:
        if len(_groups) > 100:
            _groups.clear()
        _groups[key] = (found, time.monotonic())
    return found


@dataclass
class Lookup:
    found: bool
    enabled: bool = False
    oid: str = ''
    upn: str = ''
    role: Optional[str] = None
    groups: List[str] = field(default_factory=list)


def _user_path(user: str) -> str:
    return '/v1.0/users/' + urllib.parse.quote(user, safe='@')


def lookup_sync(user: str, out=None) -> Lookup:
    """
    The role of ``user`` (an ``oid``, or a UPN for the diagnostics) read through Graph: deleted -> not found; disabled
    -> no role; else the configured groups, transitively. Raises :class:`EntraError` when Graph fails.
    """
    try:
        u = _graph('GET', _user_path(user) + '?$select=id,userPrincipalName,accountEnabled', what='reading the user')
    except EntraError as e:
        if e.kind == 'not_found':
            if out:
                out(f'  FAIL  user {user!r} not found in the tenant')
            return Lookup(found=False)
        raise
    oid, upn = str(u.get('id') or '').lower(), str(u.get('userPrincipalName') or '').lower()
    enabled = u.get('accountEnabled') is True
    res = Lookup(found=True, enabled=enabled, oid=oid, upn=upn)
    if out:
        out(f'  ok    user {upn} (object ID {oid}), account {"enabled" if enabled else "DISABLED"}')
    if not enabled:
        if u.get('accountEnabled') is None:
            log.warning('Microsoft Entra ID: Graph did not return accountEnabled of %s - grant User.Read.All', oid)
            if out:
                out('  WARN  Graph did not return accountEnabled: grant the application permission User.Read.All')
        if out:
            out('  ok    role: none (account disabled - login refused)')
        return res
    wanted = [(role, resolve_group(ref)) for role, ref in (('admin', settings.entra_admin_group),
                                                           ('operator', settings.entra_operator_group)) if ref]
    ids = [g.id for _, g in wanted if g]
    member = set()
    if ids:
        data = _graph('POST', _user_path(oid or user) + '/checkMemberGroups', {'groupIds': ids},
                      what='checking the group membership')
        member = {str(x).lower() for x in data.get('value') or [] if isinstance(x, str)}
    for role, g in wanted:
        if g and g.id in member:
            res.groups.append(role)
    for role, g in wanted:
        if g and g.id in member:
            res.role = role
            if out:
                out(f'  ok    member of the {role} group (nested groups count)')
            break
        if g and out:
            out(f'  info  not a member of the {role} group')
    if res.role is None:
        res.role = 'operator' if settings.entra_default_role == 'operator' else None
        if out:
            out(f'  info  in no group: ENTRA_DEFAULT_ROLE={settings.entra_default_role}')
    if out:
        out(f'  ok    role: {res.role or "none (login refused)"}')
    return res


async def lookup(user: str) -> Lookup:
    """:func:`lookup_sync` off the event loop; Graph failures become ``AuthError ENTRA_UNREACHABLE`` (503)."""
    from mlp.auth import AuthError
    try:
        return await asyncio.to_thread(lookup_sync, user)
    except EntraError as e:
        log.warning('Microsoft Entra ID role check of %s failed: %s%s', user, e.message, permission_hint(e))
        raise AuthError('ENTRA_UNREACHABLE', 'Microsoft Entra ID is not reachable.', 503) from e


async def resolve_user(upn: str) -> Optional[Tuple[str, str]]:
    """``(oid, upn)`` of a user (object id or UPN), None when Entra has no such user; AuthError when Graph fails."""
    from mlp.auth import AuthError

    def go():
        try:
            u = _graph('GET', _user_path(upn) + '?$select=id,userPrincipalName', what='reading the user')
        except EntraError as e:
            if e.kind == 'not_found':
                return None
            raise
        return str(u.get('id') or '').lower(), str(u.get('userPrincipalName') or '').lower()
    try:
        return await asyncio.to_thread(go)
    except EntraError as e:
        log.warning('Microsoft Entra ID: looking up %r failed: %s%s', upn, e.message, permission_hint(e))
        raise AuthError('ENTRA_UNREACHABLE', 'Microsoft Entra ID is not reachable.', 503) from e


def clear_caches():
    with _lock:
        _tokens.clear()
        _groups.clear()
        _jwks.clear()


# ----------------------------------------------------------------------------------------------------------------------
# OpenID Connect
# ----------------------------------------------------------------------------------------------------------------------

def pkce_pair() -> Tuple[str, str]:
    """``(code_verifier, code_challenge)``: 86 base64url characters (RFC 7636: 43-128) and its S256 challenge."""
    verifier = secrets.token_urlsafe(64)
    return verifier, _b64url(hashlib.sha256(verifier.encode('ascii')).digest())


def authorize_url(state: str, nonce: str, challenge: str, redirect_uri: str) -> str:
    q = {'client_id': client_id(), 'response_type': 'code', 'redirect_uri': redirect_uri, 'response_mode': 'query',
         'scope': OIDC_SCOPES, 'state': state, 'nonce': nonce, 'code_challenge': challenge,
         'code_challenge_method': 'S256'}
    return authorize_endpoint() + '?' + urllib.parse.urlencode(q, quote_via=urllib.parse.quote)


def redeem_code(code: str, verifier: str, redirect_uri: str) -> str:
    """The ``id_token`` for an authorization code (confidential client: the secret is sent); EntraError otherwise."""
    form = {'client_id': client_id(), 'client_secret': settings.entra_client_secret or '',
            'grant_type': 'authorization_code', 'code': code, 'redirect_uri': redirect_uri, 'code_verifier': verifier,
            'scope': OIDC_SCOPES}
    resp = _send('POST', token_endpoint(), urllib.parse.urlencode(form).encode('ascii'),
                 {'Content-Type': 'application/x-www-form-urlencoded', 'Accept': 'application/json'})
    if resp.status != 200:
        raise _failure(resp, 'code redemption')
    data = _json(resp)
    token = data.get('id_token') if isinstance(data, dict) else None
    if not isinstance(token, str) or not token:
        raise EntraError('bad_answer', 'code redemption: the answer has no id_token')
    return token


class TokenInvalid(Exception):
    """The id_token is not acceptable; ``wrong_tenant`` when it is a valid token of another tenant."""

    def __init__(self, reason: str, wrong_tenant: bool = False):
        super().__init__(reason)
        self.reason, self.wrong_tenant = reason, wrong_tenant


_jwks: Dict[str, dict] = {}
"""tenant -> {'keys': {kid: public key}, 'at': monotonic time of the fetch}"""


def _load_jwks() -> Dict[str, object]:
    from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicNumbers
    resp = _send('GET', jwks_uri(), None, {'Accept': 'application/json'})
    if resp.status != 200:
        raise _failure(resp, 'reading the signing keys')
    data = _json(resp)
    keys = {}
    for k in (data.get('keys') if isinstance(data, dict) else None) or []:
        if not isinstance(k, dict) or k.get('kty') != 'RSA' or not k.get('kid') or k.get('use', 'sig') != 'sig':
            continue
        try:
            n = int.from_bytes(_b64url_decode(k['n']), 'big')
            e = int.from_bytes(_b64url_decode(k['e']), 'big')
            keys[str(k['kid'])] = RSAPublicNumbers(e, n).public_key()
        except (KeyError, ValueError, TypeError):
            continue
    return keys


def signing_key(kid: str):
    """The tenant's public key ``kid`` (keys cached for a day, fetched again for an unknown kid at most once a
    minute); None when there is no such key."""
    t = tenant()
    now = time.monotonic()
    with _lock:
        entry = _jwks.get(t)
    if entry and now - entry['at'] < JWKS_TTL and kid in entry['keys']:
        return entry['keys'][kid]
    if entry and now - entry['at'] < JWKS_REFETCH and now - entry['at'] < JWKS_TTL:
        return None         # fetched a moment ago: an unknown kid stays unknown
    keys = _load_jwks()
    with _lock:
        _jwks[t] = {'keys': keys, 'at': now}
    return keys.get(kid)


def _claim_time(claims: dict, name: str) -> float:
    v = claims.get(name)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise TokenInvalid(f'{name} missing')
    return float(v)


def verify_id_token(token: str, nonce: str, now: Optional[float] = None) -> dict:
    """The claims of a valid id_token of this tenant and app (see DESIGN-v2.md for every check); TokenInvalid
    otherwise, EntraError when the signing keys cannot be read."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    now = time.time() if now is None else now
    parts = token.split('.') if isinstance(token, str) else []
    if len(parts) != 3 or not all(parts):
        raise TokenInvalid('not a signed JWT')
    try:
        header = json.loads(_b64url_decode(parts[0]))
        claims = json.loads(_b64url_decode(parts[1]))
        signature = _b64url_decode(parts[2])
    except (ValueError, UnicodeDecodeError):
        raise TokenInvalid('malformed JWT')
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise TokenInvalid('malformed JWT')
    if header.get('alg') != 'RS256':
        raise TokenInvalid(f'algorithm {str(header.get("alg"))[:20]!r} not accepted (RS256 only)')
    if header.get('crit') is not None:
        raise TokenInvalid('critical header parameters not supported')
    kid = header.get('kid')
    if not isinstance(kid, str) or not kid:
        raise TokenInvalid('no kid')
    key = signing_key(kid)
    if key is None or not isinstance(key, rsa.RSAPublicKey):
        raise TokenInvalid(f'unknown signing key {kid[:40]!r}')
    try:
        key.verify(signature, f'{parts[0]}.{parts[1]}'.encode('ascii'), padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature:
        raise TokenInvalid('bad signature')

    tid = str(claims.get('tid') or '').lower()
    if claims.get('iss') != issuer() or tid != tenant():
        wrong = bool(tid) and tid != tenant()
        raise TokenInvalid(f'issued for another tenant ({tid or "no tid"})' if wrong else 'wrong issuer', wrong)
    aud = claims.get('aud')
    if not (isinstance(aud, str) and aud.lower() == client_id()):
        raise TokenInvalid('issued for another application (aud)')
    if claims.get('ver') not in (None, '2.0'):
        raise TokenInvalid('not a v2.0 token')
    if _claim_time(claims, 'exp') <= now - SKEW:
        raise TokenInvalid('expired')
    if 'nbf' in claims and _claim_time(claims, 'nbf') > now + SKEW:
        raise TokenInvalid('not valid yet (nbf)')
    if _claim_time(claims, 'iat') > now + SKEW:
        raise TokenInvalid('issued in the future (iat)')
    got = claims.get('nonce')
    if not isinstance(got, str) or not hmac.compare_digest(got.encode('utf-8'), (nonce or '').encode('utf-8')) \
            or not nonce:
        raise TokenInvalid('nonce does not match')
    oid = str(claims.get('oid') or '')
    if not GUID_RE.match(oid):
        raise TokenInvalid('no oid (the profile scope is required)')
    return claims


# ----------------------------------------------------------------------------------------------------------------------
# pending sign-ins (table entra_flows)
# ----------------------------------------------------------------------------------------------------------------------

def state_id(state: str) -> str:
    return hashlib.sha256(('mlp-entra-state:' + (state or '')).encode('utf-8')).hexdigest()


def safe_next(value) -> str:
    """A local path of the app to go to after the sign-in, else ``/`` (no open redirect)."""
    if not isinstance(value, str) or not value.startswith('/') or value.startswith('//') or '\\' in value \
            or len(value) > NEXT_MAX or any(ord(c) < 33 or ord(c) == 127 for c in value):
        return '/'
    return value


async def _flows():
    from mlp.core import get_rethink
    db, conn, _ = await get_rethink()
    return db.table(FLOWS_TABLE), conn


class Busy(Exception):
    pass


async def create_flow(next_path: str, redirect_uri: str) -> Tuple[str, str]:
    """Store a new pending sign-in; returns ``(state, authorization URL)``. Raises :class:`Busy` when too many are
    pending."""
    from rethinkdb import r
    from mlp.core import run
    tbl, conn = await _flows()
    now = time.time()
    await run(tbl.filter(r.row['created'].default(0) < now - FLOW_TTL).delete(), conn)
    if await run(tbl.count(), conn) >= MAX_FLOWS:
        raise Busy()
    state, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    verifier, challenge = pkce_pair()
    await run(tbl.insert({'id': state_id(state), 'nonce': nonce, 'verifier': verifier, 'next': safe_next(next_path),
                          'redirect_uri': redirect_uri, 'fp': flow_fingerprint(), 'created': now}), conn)
    return state, authorize_url(state, nonce, challenge, redirect_uri)


async def take_flow(state: str) -> Optional[dict]:
    """The pending sign-in of ``state``, removed in the same step (a state works once); None when unknown."""
    from mlp.core import run
    if not isinstance(state, str) or not state or len(state) > 200:
        return None
    tbl, conn = await _flows()
    res = await run(tbl.get(state_id(state)).delete(return_changes=True), conn)
    if not res or res.get('deleted') != 1:
        return None
    changes = res.get('changes') or []
    return (changes[0] or {}).get('old_val') if changes else None


# ----------------------------------------------------------------------------------------------------------------------
# diagnostics (manage.py entratest, POST /api/admin/entra-test)
# ----------------------------------------------------------------------------------------------------------------------

def diagnose(upn: str = '', out=print) -> bool:
    """Walk through the configuration step by step; never prints a secret or a token. True when every step passed."""
    ok = True
    out(f'AUTH_MODE: {settings.auth_mode}')
    out(f'Tenant (ENTRA_TENANT_ID): {tenant() or "-- empty --"}')
    out(f'Application (ENTRA_CLIENT_ID): {client_id() or "-- empty --"}')
    out(f'Client secret (ENTRA_CLIENT_SECRET): {"set" if settings.entra_client_secret else "EMPTY"}')
    out(f'Redirect URI (ENTRA_REDIRECT_URI): {settings.entra_redirect_uri or "-- derived from each request --"}')
    out(f'Groups: admin {settings.entra_admin_group or "-- none --"}, operator '
        f'{settings.entra_operator_group or "-- none --"}, default role {settings.entra_default_role}')
    missing = missing_settings()
    if missing:
        out(f'FAIL  missing or invalid: {", ".join(missing)}')
        if 'ENTRA_TENANT_ID' in missing or 'ENTRA_CLIENT_ID' in missing:
            return False
        ok = False

    out(f'\n{LOGIN_URL}')
    try:
        resp = _send('GET', discovery_uri(), None, {'Accept': 'application/json'})
        if resp.status != 200:
            raise _failure(resp, 'discovery document')
        doc = _json(resp)
        out('  ok    discovery document')
        for name, want in (('issuer', issuer()), ('authorization_endpoint', authorize_endpoint()),
                           ('token_endpoint', token_endpoint()), ('jwks_uri', jwks_uri())):
            got = str((doc or {}).get(name) or '')
            if got.rstrip('/') == want:
                out(f'  ok    {name} {got}')
            else:
                ok = False
                out(f'  FAIL  {name} is {got or "missing"}, MLP uses {want}')
    except EntraError as e:
        ok = False
        out(f'  FAIL  {e.message}')
    try:
        keys = _load_jwks()
        with _lock:
            _jwks[tenant()] = {'keys': keys, 'at': time.monotonic()}
        out(f'  {"ok  " if keys else "FAIL"}  signing keys: {len(keys)}')
        ok = ok and bool(keys)
    except EntraError as e:
        ok = False
        out(f'  FAIL  {e.message}')

    out(f'\n{GRAPH_URL}')
    if not settings.entra_client_secret:
        out('  FAIL  no client secret: Graph cannot be used')
        return False
    try:
        app_token(force=True)
        out('  ok    sign-in with the client secret (client credentials)')
    except EntraError as e:
        out(f'  FAIL  {e.message}')
        if e.code == 'invalid_client':
            out('        hint: check ENTRA_CLIENT_SECRET (the secret Value, not its ID) and its expiry')
        return False
    try:
        for role, ref in (('admin', settings.entra_admin_group), ('operator', settings.entra_operator_group)):
            if ref:
                with _lock:
                    _groups.pop((group_fingerprint(), ref.strip()), None)
                if resolve_group(ref, out) is None:
                    ok = False
            else:
                out(f'  info  no {role} group configured')
        if upn:
            res = lookup_sync(upn.strip(), out)
            ok = ok and res.found
    except EntraError as e:
        out(f'  FAIL  {e.message}')
        hint = permission_hint(e)
        if hint:
            out(f'        hint: {hint[3:]}')
        return False
    return ok
