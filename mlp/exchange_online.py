"""
Exchange Online message trace of Microsoft 365 tenants, read from the Microsoft Graph API and stored as ``sent_mail``
documents next to the mail logs (``docs/DESIGN-v2.md``, *Exchange Online message trace*).

Each tenant is configured in the administration panel (:mod:`mlp.exo_tenants`, 2.9) or, the legacy way, in a TOML
file (``EXCHANGE_ONLINE_CONFIG``; a name in both: the panel wins) with its name (shown as the server), the app
registration and either a client secret or a certificate. Every run of the import (at most every
``EXCHANGE_ONLINE_INTERVAL`` minutes) reads the trace records received since the end of the previous window, minus an
overlap (statuses change, records arrive late), turns them into documents and saves them. Errors of one tenant are
logged and never stop the other tenants or the mail log import. ``IMPORT_EXCHANGE_ONLINE=false`` turns it all off.

Tenants with ``headers = true`` also get the internet headers of their messages from a mailbox of the tenant
(application permission ``Mail.ReadBasic.All``, never the body): authentication results, spam verdicts and the hops of
the delivery path (:mod:`mlp.headers`), and every header as a log line of the message.

Nothing here logs or saves secrets, tokens or message content (the trace API does not give the content; the headers are
read without the body).
"""
import base64
import hashlib
import json
import logging
import os
import re
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, Iterable, List, NamedTuple, Optional, Tuple

from mlp import headers as mail_headers
from mlp import settings
from mlp.core import message_key
from mlp.objects import PostfixLog, PostfixMessage

log = logging.getLogger(__name__)

SERVICE = 'exchange-online'
LOGIN_URL = 'https://login.microsoftonline.com'
GRAPH_URL = 'https://graph.microsoft.com'
TRACES_PATH = '/v1.0/admin/exchange/tracing/messageTraces'
SCOPE = 'https://graph.microsoft.com/.default'
ASSERTION_TYPE = 'urn:ietf:params:oauth:client-assertion-type:jwt-bearer'
API_APP_ID = '8bd644d1-64a1-4d4b-ae52-2e0cbf64e373'
"""App id of the message trace API: its service principal must exist in the tenant"""

MAX_WINDOW = timedelta(days=10)
"""Longest time range of one query"""
RETENTION = timedelta(days=90)
"""How far back the API answers (a little less, so that a window never starts before it)"""
PENDING_LOOKBACK = timedelta(days=2)
"""Messages not final yet are read again for at most this long"""
REVISIT_BEFORE = timedelta(minutes=1)
REVISIT_AFTER = timedelta(minutes=10)
"""A message not final yet is read again in a narrow window around its time (its other recipients may come later)"""
RETRY_STATUSES = (401, 500, 502, 503, 504)
"""Answers that are worth one more try (Microsoft gives an occasional 401 with an empty body and 500 "Query failed")"""
RETRY_PAUSE = 2.0
END_MARGIN = timedelta(minutes=2)
"""The end of a window must not be later than Microsoft's clock: stay a little behind ours"""
PAGE_SIZE = 5000
REQUEST_TIMEOUT = 60
TRACE_KEEP = timedelta(days=3)
"""How long the state remembers a trace (longer than any window re-reads it)"""
MAX_MESSAGE = 1000
"""Longer texts from the API (event descriptions, header values) are shortened"""

HEADER_SELECT = ('internetMessageId,internetMessageHeaders,from,sender,toRecipients,ccRecipients,replyTo,'
                 'receivedDateTime,sentDateTime,conversationId')
"""Properties of a message read for its headers (``internetMessageHeaders`` only comes with ``$select``; never the
body, which ``Mail.ReadBasic.All`` does not give anyway)"""
HEADER_ATTEMPTS = 3
"""Tries to find a message in a mailbox (it may not be there yet) before giving up"""
HEADER_RETRY = timedelta(minutes=10)
"""Pause between two tries for the same message"""
HEADER_CANDIDATES = 3
"""Mailboxes tried for one message (recipients of the tenant it was delivered to, then the sender)"""
HEADER_FORBIDDEN_STOP = 3
"""Header requests refused (403) in one run of a tenant, without any success, after which the run stops asking"""
HEADER_TEXT_KEEP = timedelta(hours=1)
"""The state keeps the header lines of a message while a read can still rebuild it: until it is this long before the
start of the regular read (and not pending); a later rebuild reads them again"""
MAX_HEADER_LINES = 200
NOT_KEPT_HEADERS = ('subject', 'thread-topic')
"""Headers that are not stored as lines (the subject is a field of the message already)"""
GRAPH_HEADERS = {'Prefer': 'include-unknown-enum-members'}
"""Without it Graph answers the statuses added to its enum later (resolved, recalled) as unknownFutureValue
(https://learn.microsoft.com/en-us/graph/best-practices-concept#handling-future-members-in-evolvable-enumerations)"""

MAILBOX_GONE = (400, 403, 404)
"""Answers that mean the mailbox cannot be used for this message (no such mailbox, external, out of the app's scope)"""

NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$')
_DSN = re.compile(r'\b([245]\.\d{1,3}\.\d{1,3})\b')

# Exchange status (lower case) -> (MLP status code, text)
STATUS_MAP = {
    'delivered': ('sent', 'Delivered'),
    'expanded': ('sent', 'Expanded (distribution group)'),
    # the next ones come after unknownFutureValue in Graph's evolvable enum: only with GRAPH_HEADERS' Prefer header
    'resolved': ('sent', 'Resolved (redirected to another address, e.g. a group or an alias)'),
    'unknownfuturevalue': ('unknown', 'A status this version of MLP does not know (unknownFutureValue)'),
    'failed': ('bounced', 'Failed'),
    'pending': ('deferred', 'Pending'),
    'quarantined': ('quarantined', 'Quarantined'),
    'filteredasspam': ('reject', 'Filtered as spam'),
    'gettingstatus': ('unknown', 'Getting status'),
    'recalled': ('unknown', 'Recalled'),
}
NOT_FINAL = ('pending', 'gettingstatus')
"""Statuses that change later: such messages are read again"""
DETAIL_STATUSES = {
    'failed': ('failed', 'quarantined', 'filteredasspam'),
    'all': None,
    'none': (),
}


class ConfigError(Exception):
    """The tenants file is missing a value or has a wrong one."""


class GraphError(Exception):
    """An error answer of Microsoft Entra ID or Microsoft Graph."""

    def __init__(self, message: str, status: int = 0, code: str = ''):
        super().__init__(message)
        self.status = status
        self.code = code


class Throttled(GraphError):
    """429: too many requests for this tenant (100 per 5 minutes per API) or mailbox."""

TRACE_THROTTLED = 'too many requests (HTTP 429): Microsoft allows 100 per 5 minutes per tenant'
MAILBOX_THROTTLED = ('too many mailbox requests (HTTP 429): Microsoft allows 10,000 per 10 minutes per app and '
                     'mailbox')


# ----------------------------------------------------------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------------------------------------------------------

@dataclass
class Tenant:
    name: str
    tenant_id: str
    client_id: str
    client_secret: str = field(default='', repr=False)
    certificate_file: str = ''
    private_key_file: str = ''
    certificate_password: str = field(default='', repr=False)
    enabled: bool = True
    details: str = 'failed'
    headers: bool = False
    certificate_data: bytes = field(default=b'', repr=False)
    """Panel tenants: the uploaded certificate (PEM or PKCS#12), kept in memory only"""
    private_key_data: bytes = field(default=b'', repr=False)
    """Panel tenants: a separate PEM private key (optional)"""
    source: str = 'file'
    """``file`` (TOML) or ``panel`` (:mod:`mlp.exo_tenants`)"""

    @property
    def auth(self) -> str:
        return 'certificate' if self.certificate_file or self.certificate_data else 'secret'


@dataclass
class Sources:
    """The tenants to use: the panel's, then the file's whose name is not in the panel."""
    tenants: List[Tenant]
    errors: List[str] = field(default_factory=list)
    """Problems that hide tenants (a broken file, panel entries that cannot be used): no state is dropped then"""
    overridden: List[Tenant] = field(default_factory=list)
    """File tenants whose name is also in the panel (the panel wins)"""
    names: List[str] = field(default_factory=list)
    """Every configured name, also of tenants that cannot be used"""


def combine(panel: Optional[List[Tenant]] = None, broken: Optional[Dict[str, str]] = None,
            path: Optional[str] = None) -> Sources:
    """The panel tenants (``panel``; ``broken``: names of panel entries that cannot be used, with the reason) and the
    tenants of the TOML file at ``path`` (default ``EXCHANGE_ONLINE_CONFIG``; optional) whose name is not in the panel,
    ignoring case. ``panel=None``: the file only."""
    panel = list(panel or [])
    broken = dict(broken or {})
    out = Sources(tenants=list(panel), names=[t.name for t in panel] + list(broken))
    out.errors.extend(f'tenant "{n}": {e}' for n, e in broken.items())
    taken = {n.lower() for n in out.names}
    path = settings.exchange_online_config if path is None else path
    if path and os.path.exists(path):
        try:
            for t in load_tenants(path):
                if t.name.lower() in taken:
                    out.overridden.append(t)
                else:
                    out.tenants.append(t)
                    out.names.append(t.name)
        except ConfigError as e:
            out.errors.append(str(e))
    return out


def _read_text(path: str) -> str:
    with open(path, encoding='utf-8') as f:
        return f.read().strip()


def load_tenants(path: str) -> List[Tenant]:
    """The tenants of the TOML file at ``path`` (``ConfigError`` with the reason if it is wrong)."""
    try:
        with open(path, 'rb') as f:
            data = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f'{path}: not valid TOML: {e}')
    base = os.path.dirname(os.path.abspath(path))
    entries = data.get('tenant', [])
    if not isinstance(entries, list):
        raise ConfigError(f'{path}: tenants are [[tenant]] tables')
    known = {'name', 'tenant_id', 'client_id', 'client_secret', 'client_secret_file', 'certificate_file',
             'private_key_file', 'certificate_password', 'certificate_password_file', 'enabled', 'details', 'headers'}
    tenants, names = [], set()
    for i, e in enumerate(entries, 1):
        where = f'{path}, tenant #{i}'
        if not isinstance(e, dict):
            raise ConfigError(f'{where}: not a table')
        unknown = sorted(set(e) - known)
        if unknown:
            raise ConfigError(f'{where}: unknown setting(s) {", ".join(unknown)}')
        name = str(e.get('name') or '').strip()
        if not NAME_RE.match(name):
            raise ConfigError(f'{where}: "name" must be 1-63 letters, digits, ".", "_" or "-" (it is shown as the server)')
        where = f'{path}, tenant "{name}"'
        if name.lower() in names:
            raise ConfigError(f'{where}: the name is used twice')
        names.add(name.lower())
        for k in ('tenant_id', 'client_id'):
            if not str(e.get(k) or '').strip():
                raise ConfigError(f'{where}: "{k}" is missing')

        def file_of(key):
            value = str(e.get(key) or '').strip()
            return os.path.join(base, value) if value else ''

        secret = str(e.get('client_secret') or '').strip()
        if e.get('client_secret_file'):
            if secret:
                raise ConfigError(f'{where}: give "client_secret" or "client_secret_file", not both')
            try:
                secret = _read_text(file_of('client_secret_file'))
            except OSError as ex:
                raise ConfigError(f'{where}: cannot read client_secret_file: {ex.strerror}')
        cert = file_of('certificate_file')
        if bool(secret) == bool(cert):
            raise ConfigError(f'{where}: give either a client secret or a certificate_file')
        password = str(e.get('certificate_password') or '')
        if e.get('certificate_password_file'):
            try:
                password = _read_text(file_of('certificate_password_file'))
            except OSError as ex:
                raise ConfigError(f'{where}: cannot read certificate_password_file: {ex.strerror}')
        details = str(e.get('details', 'failed')).strip().lower()
        if details not in DETAIL_STATUSES:
            raise ConfigError(f'{where}: "details" must be failed, all or none')
        enabled = e.get('enabled', True)
        if not isinstance(enabled, bool):
            raise ConfigError(f'{where}: "enabled" must be true or false')
        headers = e.get('headers', False)
        if not isinstance(headers, bool):
            raise ConfigError(f'{where}: "headers" must be true or false')
        tenants.append(Tenant(
            name=name, tenant_id=str(e['tenant_id']).strip(), client_id=str(e['client_id']).strip(),
            client_secret=secret, certificate_file=cert, private_key_file=file_of('private_key_file'),
            certificate_password=password, enabled=enabled, details=details, headers=headers,
        ))
    return tenants


# ----------------------------------------------------------------------------------------------------------------------
# HTTP and authentication
# ----------------------------------------------------------------------------------------------------------------------

class Response(NamedTuple):
    status: int
    headers: dict
    body: bytes


Transport = Callable[[str, str, Optional[bytes], Dict[str, str]], Response]


def http_request(method: str, url: str, data: Optional[bytes], headers: Dict[str, str]) -> Response:
    """One HTTPS request (stdlib); an HTTP error status is returned, not raised."""
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as r:
            return Response(r.status, dict(r.headers), r.read())
    except urllib.error.HTTPError as e:
        return Response(e.code, dict(e.headers or {}), e.read() or b'')


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _error_text(resp: Response) -> Tuple[str, str]:
    """(code, message) of an Entra or Graph error answer, without trace ids and timestamps."""
    try:
        data = json.loads(resp.body or b'{}')
    except ValueError:
        return '', resp.body[:200].decode('utf-8', 'replace')
    if isinstance(data.get('error'), dict):     # Graph
        return str(data['error'].get('code') or ''), str(data['error'].get('message') or '')
    # Entra: the reason only, without its trace id, correlation id and time
    text = re.split(r'\s*(?:\r?\n|Trace ID:)', str(data.get('error_description') or ''))[0]
    return str(data.get('error') or ''), text


def is_pem(data: bytes) -> bool:
    return b'-----BEGIN' in data


class CertInfo(NamedTuple):
    format: str
    subject: str
    not_after: datetime
    x5t_s256: str
    key: object


def parse_certificate(data: bytes, key_data: bytes = b'', password: str = '', pfx: Optional[bool] = None) -> CertInfo:
    """Load a certificate and its RSA private key in memory: PEM (the key in the same data unless ``key_data`` is
    given) or PKCS#12 (``pfx``; default: anything that is not PEM). ``ConfigError`` with the reason when they do not
    load or do not belong together."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.serialization import pkcs12

    pfx = not is_pem(data) if pfx is None else pfx
    pw = password.encode('utf-8') if password else None
    try:
        if pfx:
            key, cert, _extra = pkcs12.load_key_and_certificates(data, pw)
        else:
            cert = x509.load_pem_x509_certificate(data)
            key = serialization.load_pem_private_key(key_data or data, pw)
    except (ValueError, TypeError, OSError) as e:
        raise ConfigError(f'cannot load the certificate or its private key ({_short(e)})')
    if cert is None or key is None:
        raise ConfigError('the certificate file has no certificate or no private key')
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ConfigError('the private key must be an RSA key')
    spki = (serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    if cert.public_key().public_bytes(*spki) != key.public_key().public_bytes(*spki):
        raise ConfigError('the private key does not belong to the certificate')
    der = cert.public_bytes(serialization.Encoding.DER)
    return CertInfo('pfx' if pfx else 'pem', cert.subject.rfc4514_string()[:500], cert.not_valid_after_utc,
                    _b64url(hashlib.sha256(der).digest()), key)


def _short(e: Exception) -> str:
    return ' '.join(str(e).split())[:200] or type(e).__name__

class Credential:
    """The certificate and private key of a tenant, read once (from its files, or from the panel's uploaded data)."""

    def __init__(self, tenant: Tenant):
        if tenant.certificate_data:
            data, key_data = tenant.certificate_data, tenant.private_key_data or b''
            pfx = not is_pem(data)
        else:
            try:
                with open(tenant.certificate_file, 'rb') as f:
                    data = f.read()
                key_data = b''
                if tenant.private_key_file:
                    with open(tenant.private_key_file, 'rb') as f:
                        key_data = f.read()
            except OSError as e:
                raise ConfigError(f'tenant "{tenant.name}": cannot read certificate_file: {e.strerror}')
            pfx = tenant.certificate_file.lower().endswith(('.pfx', '.p12'))
        try:
            info = parse_certificate(data, key_data, tenant.certificate_password, pfx)
        except ConfigError as e:
            raise ConfigError(f'tenant "{tenant.name}": {e}')
        self.key = info.key
        self.not_after = info.not_after
        self.subject = info.subject
        self.x5t_s256 = info.x5t_s256
        self.format = info.format

    def assertion(self, tenant: Tenant, now: float) -> str:
        """The signed JWT that proves the app's identity (PS256)."""
        from cryptography.hazmat.primitives.asymmetric import padding
        header = {'alg': 'PS256', 'typ': 'JWT', 'x5t#S256': self.x5t_s256}
        claims = {
            'aud': f'{LOGIN_URL}/{tenant.tenant_id}/oauth2/v2.0/token', 'iss': tenant.client_id,
            'sub': tenant.client_id, 'jti': str(uuid.uuid4()), 'nbf': int(now), 'iat': int(now), 'exp': int(now) + 600,
        }
        signing_input = (_b64url(json.dumps(header, separators=(',', ':')).encode()) + '.' +
                         _b64url(json.dumps(claims, separators=(',', ':')).encode()))
        from cryptography.hazmat.primitives import hashes
        signature = self.key.sign(
            signing_input.encode('ascii'),
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256())
        return signing_input + '.' + _b64url(signature)


class GraphClient:
    """Token and message trace requests of one tenant."""

    def __init__(self, tenant: Tenant, transport: Transport = http_request, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep):
        self.tenant = tenant
        self.transport = transport
        self.clock = clock
        self.sleep = sleep
        self.requests = 0
        self._token: Optional[str] = None
        self._token_until = 0.0
        self._credential: Optional[Credential] = None

    def token(self) -> str:
        if self._token and self.clock() < self._token_until - 60:
            return self._token
        t = self.tenant
        form = {'client_id': t.client_id, 'scope': SCOPE, 'grant_type': 'client_credentials'}
        if t.auth == 'certificate':
            if self._credential is None:
                self._credential = Credential(t)
            form['client_assertion_type'] = ASSERTION_TYPE
            form['client_assertion'] = self._credential.assertion(t, self.clock())
        else:
            form['client_secret'] = t.client_secret
        url = f'{LOGIN_URL}/{urllib.parse.quote(t.tenant_id, safe="")}/oauth2/v2.0/token'
        resp = self.transport('POST', url, urllib.parse.urlencode(form).encode('ascii'),
                              {'Content-Type': 'application/x-www-form-urlencoded', 'Accept': 'application/json'})
        if resp.status != 200:
            code, text = _error_text(resp)
            raise GraphError(f'sign-in failed (HTTP {resp.status} {code}): {text}', resp.status, code)
        try:
            data = json.loads(resp.body)
            self._token = data['access_token']
            self._token_until = self.clock() + float(data.get('expires_in') or 3599)
        except (ValueError, KeyError, TypeError):
            raise GraphError('sign-in failed: the answer has no access token', resp.status)
        return self._token

    def _headers(self) -> Dict[str, str]:
        return {'Authorization': f'Bearer {self.token()}', 'Accept': 'application/json', **GRAPH_HEADERS}

    def get(self, url: str, throttled: str = TRACE_THROTTLED) -> dict:
        resp = self.transport('GET', url, None, self._headers())
        self.requests += 1
        if resp.status in RETRY_STATUSES:
            # a passing error of the service: once more, with a new token after a 401
            log.debug('Exchange Online "%s": HTTP %s, trying again', self.tenant.name, resp.status)
            if resp.status == 401:
                self._token = None
            self.sleep(RETRY_PAUSE)
            resp = self.transport('GET', url, None, self._headers())
            self.requests += 1
        if resp.status == 429:
            raise Throttled(throttled, 429)
        if resp.status != 200:
            code, text = _error_text(resp)
            raise GraphError(f'HTTP {resp.status} {code}: {text}', resp.status, code)
        try:
            return json.loads(resp.body)
        except ValueError:
            raise GraphError('the answer is not JSON', resp.status)

    def traces(self, start: datetime, end: datetime) -> List[dict]:
        """All trace records received in [start, end] (every page)."""
        flt = f'receivedDateTime ge {_iso(start)} and receivedDateTime le {_iso(end)}'
        url = f'{GRAPH_URL}{TRACES_PATH}?' + urllib.parse.urlencode({'$filter': flt, '$top': str(PAGE_SIZE)},
                                                                     quote_via=urllib.parse.quote)
        rows = []
        while url:
            data = self.get(url)
            rows.extend(r for r in data.get('value') or [] if isinstance(r, dict))
            url = data.get('@odata.nextLink')
        return rows

    def details(self, trace_id: str, recipient: str) -> List[dict]:
        """The processing events of one recipient of a trace."""
        address = recipient.replace("'", "''")      # an OData string literal
        url = (f'{GRAPH_URL}{TRACES_PATH}/{urllib.parse.quote(trace_id, safe="")}/getDetailsByRecipient('
               f"recipientAddress='{urllib.parse.quote(address, safe='@')}')")
        data = self.get(url)
        return [r for r in data.get('value') or [] if isinstance(r, dict)]

    def message_headers(self, mailbox: str, internet_message_id: str) -> Optional[List[Tuple[str, str]]]:
        """The internet headers of the message ``internet_message_id`` in ``mailbox`` (all its folders; the copy with
        the most ``Received`` headers when there are several), or ``None`` when the mailbox has no such message."""
        mid = internet_message_id.strip()
        if not mid.startswith('<'):
            mid = f'<{mid}>'
        flt = "internetMessageId eq '" + mid.replace("'", "''") + "'"       # an OData string literal
        url = (f'{GRAPH_URL}/v1.0/users/{urllib.parse.quote(mailbox, safe="@")}/messages?' +
               urllib.parse.urlencode({'$filter': flt, '$select': HEADER_SELECT, '$top': '5'},
                                      quote_via=urllib.parse.quote))
        data = self.get(url, MAILBOX_THROTTLED)
        copies = [mail_headers.normalize(m.get('internetMessageHeaders'))
                  for m in data.get('value') or [] if isinstance(m, dict)]
        if not copies:
            return None
        return max(copies, key=lambda hs: sum(1 for k, _ in hs if k.lower() == 'received'))


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _parse_time(value) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    try:
        t = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


# ----------------------------------------------------------------------------------------------------------------------
# Trace records -> documents
# ----------------------------------------------------------------------------------------------------------------------

def _clip(text: str, n: int = MAX_MESSAGE) -> str:
    text = ' '.join(str(text or '').split())
    return text if len(text) <= n else text[:n] + '…'


def _status(row: dict) -> str:
    return str(row.get('status') or '').strip().lower()


def map_status(status: str) -> Tuple[str, str]:
    code, text = STATUS_MAP.get(status.lower(), ('unknown', ''))
    return code, (text or f'Status {status}' if status else 'No status') + ' (Exchange Online message trace)'


def is_final(status: str) -> bool:
    """A status that does not change any more (pending, getting status and statuses MLP does not know may)."""
    return status.lower() in STATUS_MAP and status.lower() not in NOT_FINAL


def failure_reason(events: List[dict]) -> str:
    """The description of the last event that is not a plain step (Fail, Drop, Quarantine, ...)."""
    plain = ('receive', 'submit', 'deliver', 'send', 'expand', 'resolve', 'transfer', 'spam diagnostics')
    for e in reversed(events):
        if str(e.get('event') or '').strip().lower() not in plain and e.get('description'):
            return _clip(e['description'], 500)
    return ''


def group_key(row: dict) -> str:
    """The message a trace record belongs to: its Message-ID and sender (Exchange gives the copies of an incoming
    message for different recipients different trace ids), else its trace id."""
    mid = message_key(str(row.get('messageId') or ''))
    if mid:
        return f"m:{mid}|{str(row.get('senderAddress') or '').strip().lower()}"
    return f"t:{str(row.get('id') or '').strip()}"


def group_rows(rows: Iterable[dict]) -> Dict[str, List[dict]]:
    """Trace records by message (:func:`group_key`); records without a trace id or a time are left out."""
    out: Dict[str, List[dict]] = {}
    for r in rows:
        if str(r.get('id') or '').strip() and _parse_time(r.get('receivedDateTime')):
            out.setdefault(group_key(r), []).append(r)
    return out


def queue_id_of(key: str) -> str:
    """A stable queue id for a message (the same in every run, whichever of its trace ids is seen first)."""
    return hashlib.sha256(key.encode('utf-8')).hexdigest()[:20].upper()


def compact(row: dict) -> dict:
    """What the state keeps of a record to rebuild a message whose records come in different runs."""
    return {'id': str(row.get('id') or ''), 'to': str(row.get('recipientAddress') or ''),
            'st': str(row.get('status') or ''), 'at': str(row.get('receivedDateTime') or ''),
            'ip': str(row.get('toIP') or '')}


def merge_records(known: List[dict], rows: List[dict]) -> List[dict]:
    """The records of a message: the ones remembered, updated by the ones read now (one per trace id and recipient)."""
    out = {(r['id'], r['to'].lower()): r for r in known}
    for row in rows:
        c = compact(row)
        out[(c['id'], c['to'].lower())] = c
    return sorted(out.values(), key=lambda r: (r['at'], r['to'].lower(), r['id']))


def records_hash(records: List[dict], events: Dict[str, list], headers: str = '') -> str:
    """Digest of what a document is made of (``headers``: ``ok`` once its headers are read; left out before, so that
    tenants without headers keep the digests of 2.7.1)."""
    data = json.dumps([records, sorted(events)] + ([headers] if headers else []), sort_keys=True, default=str)
    return hashlib.sha256(data.encode('utf-8')).hexdigest()[:16]


def wants_details(tenant: Tenant, records: List[dict], events: Dict[str, list]) -> List[dict]:
    """Records whose processing events are still to be read (``details`` of the tenant)."""
    statuses = DETAIL_STATUSES[tenant.details]
    return [r for r in records if r['to'] and r['id'] and f"{r['id']}|{r['to'].lower()}" not in events
            and (statuses is None or r['st'].lower() in statuses)]


def build_message(tenant: Tenant, key: str, head: dict, records: List[dict],
                  events: Optional[Dict[str, List[dict]]] = None,
                  header_lines: Optional[List[List[str]]] = None) -> Optional[PostfixMessage]:
    """The message ``key``: its fields from ``head`` (a record of it read now), a recipient per record, the records,
    the processing events read for it and its headers (``[name, value]``, top first) as log lines; with headers also
    ``auth`` and ``hops``."""
    times = [t for t in (_parse_time(r['at']) for r in records) if t]
    if not times:
        return None
    first = min(times)
    qid = queue_id_of(key)
    msg = PostfixMessage(timestamp=first, queue_id=qid, host=tenant.name)
    events = events or {}
    size = head.get('size')
    lines = []
    for r in records:
        t = _parse_time(r['at']) or first
        lines.append((t, f"{r['st'] or 'no status'}: {head.get('senderAddress') or '<>'} -> {r['to'] or '?'} "
                         f"(trace id {r['id']}, from {head.get('fromIP') or '-'}, to {r['ip'] or '-'}, "
                         f"{size if size is not None else '?'} bytes)"))
    for k, evs in events.items():
        to = k.split('|', 1)[-1]
        for e in evs:
            t = _parse_time(e.get('dateTime')) or first
            action = f" ({e.get('action')})" if e.get('action') else ''
            lines.append((t, _clip(f"{to}: {e.get('event') or 'event'}{action}: {e.get('description') or ''}")))
    for name, value in header_lines or ():
        lines.append((first, _clip(f'Header {name}: {value}')))
    lines.sort(key=lambda x: x[0])        # stable: the headers stay in their order
    msg.lines = [PostfixLog(timestamp=t, queue_id=qid, message=m) for t, m in lines]
    fields = dict(
        mail_from=str(head.get('senderAddress') or ''), subject=str(head.get('subject') or ''),
        message_id=str(head.get('messageId') or ''), service=SERVICE,
        client=dict(host='unknown', ip=str(head.get('fromIP') or '')),
    )
    if isinstance(size, (int, float)):
        fields['size'] = round(size / 1024, 2)
    msg.merge(fields)
    for r in records:
        if not r['to']:
            continue
        code, text = map_status(r['st'])
        reason = failure_reason(events.get(f"{r['id']}|{r['to'].lower()}") or [])
        if reason:
            text = f'{text}: {reason}'
        dsn = _DSN.search(reason) if reason else None
        msg.add_recipient(dict(
            to=r['to'], orig_to='', status=dict(code=code, message=text),
            relay=dict(host='', ip=r['ip'], port=''), dsn=dsn.group(1) if dsn else '',
            delay=None, delays='', timestamp=_parse_time(r['at']) or first, trace_id=r['id'],
        ))
    if header_lines:
        # not fields of PostfixMessage (the mail logs have none): set on the instance only, so that they are in this
        # document only (Dictable turns every attribute into a document field)
        pairs = [(n, v) for n, v in header_lines]
        auth = mail_headers.analyze_auth(pairs)
        hops = mail_headers.hops(pairs)
        if auth:
            msg.auth = auth
        if hops:
            msg.hops = hops
    return msg


# ----------------------------------------------------------------------------------------------------------------------
# Headers (tenants with ``headers = true``)
# ----------------------------------------------------------------------------------------------------------------------

def header_candidates(head: dict, records: List[dict]) -> List[str]:
    """Mailboxes that should hold the message: the recipients it was delivered to inside the tenant (status Delivered,
    no receiving IP - an outgoing message has the IP of the server it went to), then the sender when the message went
    out, was delivered to no one inside or comes from the domain of such a recipient."""
    inside: List[str] = []
    for r in records:
        to = r['to'].strip()
        if r['st'].lower() == 'delivered' and not r['ip'] and '@' in to and to.lower() not in map(str.lower, inside):
            inside.append(to)
    sender = str(head.get('senderAddress') or '').strip()
    domains = {a.rsplit('@', 1)[1].lower() for a in inside}
    outgoing = any(r['ip'] for r in records)
    out = inside[:HEADER_CANDIDATES - 1]
    if '@' in sender and sender.lower() not in map(str.lower, out) and (
            outgoing or not inside or sender.rsplit('@', 1)[1].lower() in domains):
        out.append(sender)
    return out


def headers_due(key: str, head: dict, records: List[dict], hd: dict, now: datetime) -> bool:
    """Whether to ask for the headers of a message now (``hd``: its header state): it has a Message-ID, a final
    status, a mailbox left to try, tries left and the pause since the last one is over; or its saved entry lost the
    header lines in a rebuild (``rf``)."""
    if not key.startswith('m:') or hd.get('s') == 'gone' or (hd.get('s') == 'ok' and not hd.get('rf')):
        return False
    if int(hd.get('n') or 0) >= HEADER_ATTEMPTS or not any(is_final(r['st']) for r in records):
        return False
    bad = {b.lower() for b in hd.get('bad') or ()}
    if not [c for c in header_candidates(head, records) if c.lower() not in bad]:
        return False
    last = _parse_time(hd.get('a'))
    return last is None or now - last >= HEADER_RETRY


def header_hint(e: GraphError) -> str:
    if e.status == 403:
        return (' - the app needs the application permission Mail.ReadBasic.All with admin consent, and the mailbox '
                'must be in its scope (RBAC for Applications)')
    if e.status == 404:
        return (' - no such mailbox in this tenant (an external address, no Exchange Online mailbox, or an address '
                'that is only an alias of a mailbox)')
    return ''


def keep_lines(pairs: List[Tuple[str, str]]) -> List[List[str]]:
    """The headers kept as log lines: without the subject, each value on one line and shortened."""
    return [[n[:100], _clip(v)] for n, v in pairs if n.lower() not in NOT_KEPT_HEADERS][:MAX_HEADER_LINES]


def fetch_headers(client: 'GraphClient', key: str, head: dict, records: List[dict], hd: dict, budget: List[int],
                  result: 'TenantResult', now: datetime) -> dict:
    """Ask the mailboxes of a message for its headers (within ``budget``); the new header state: ``s`` ``ok`` (``x``:
    the lines) or ``gone`` (given up), ``n`` tries, ``a`` time of the last one, ``bad`` mailboxes that cannot be used.
    Errors of a request are logged (the first of a run as a warning) and never stop the tenant; 429 does."""
    hd = dict(hd)
    mid = str(head.get('messageId') or '').strip()
    bad = list(hd.get('bad') or [])
    asked = False
    for mailbox in header_candidates(head, records):
        if mailbox.lower() in {b.lower() for b in bad}:
            continue
        if budget[0] < 1 or (result.headers_forbidden >= HEADER_FORBIDDEN_STOP and not result.headers_found):
            if not asked:
                result.headers_skipped += 1
            return hd
        budget[0] -= 1
        result.headers += 1
        asked = True
        try:
            found = client.message_headers(mailbox, mid)
        except Throttled:
            raise
        except GraphError as e:
            result.header_errors += 1
            if e.status == 403:
                result.headers_forbidden += 1
            elif e.status in (400, 404):
                result.headers_no_mailbox += 1
            if not result.header_error:
                result.header_error = f'{e}{header_hint(e)}'[:400]
            level = logging.WARNING if result.header_errors == 1 else logging.DEBUG
            log.log(level, 'Exchange Online "%s": no headers of a message from a mailbox: %s%s', client.tenant.name,
                    e, header_hint(e))
            if e.status == 403 and not result.headers_found:
                # nothing read in this run yet: most likely the permission is missing for the whole tenant, not this
                # mailbox out of the app's scope - the message keeps its tries for when the consent is granted
                return hd
            if e.status in MAILBOX_GONE:
                bad.append(mailbox)
                hd['bad'] = bad
                continue
            hd.update(n=int(hd.get('n') or 0) + 1, a=_iso(now))
            break
        if found is None:       # not in the mailbox (yet): try again later
            hd.update(n=int(hd.get('n') or 0) + 1, a=_iso(now))
            break
        result.headers_found += 1
        return {'s': 'ok', 'x': keep_lines(found)}
    if hd.get('s') == 'ok':            # read before and the lines are gone: tried again later (``rf``)
        return hd
    left = [c for c in header_candidates(head, records) if c.lower() not in {b.lower() for b in bad}]
    if not left or int(hd.get('n') or 0) >= HEADER_ATTEMPTS:
        hd = {'s': 'gone'}
    return hd


# ----------------------------------------------------------------------------------------------------------------------
# State and the import run
# ----------------------------------------------------------------------------------------------------------------------

STATE_VERSION = 2
"""2 (2.7.1): one document per message instead of one per trace id"""


def state_path() -> str:
    return settings.exchange_online_state or os.path.join(settings.instance_path, 'exchange_online_state.json')


def load_state(path: str) -> dict:
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) and isinstance(data.get('tenants'), dict) else {'tenants': {}}
    except FileNotFoundError:
        return {'tenants': {}}
    except (OSError, ValueError):
        log.warning('Exchange Online: the state file %s cannot be read - starting over', path)
        return {'tenants': {}}


def save_state(path: str, state: dict):
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(state, f, separators=(',', ':'))
    os.replace(tmp, path)


def _pieces(start: datetime, end: datetime) -> List[Tuple[datetime, datetime]]:
    out = []
    while start < end:
        piece = min(start + MAX_WINDOW, end)
        out.append((start, piece))
        start = piece
    return out


def windows(st: dict, now: datetime, overlap: timedelta, initial: timedelta) -> List[Tuple[datetime, datetime]]:
    """The windows of the regular read: from the end of the previous one minus ``overlap`` (or ``initial`` back, or
    from ``resume_from``) to now, in pieces of at most 10 days."""
    end = now - END_MARGIN
    oldest = now - RETENTION + timedelta(hours=1)
    last = _parse_time(st.get('last_end'))
    if last is not None:
        start = min(last, end) - overlap
    else:
        start = _parse_time(st.get('resume_from')) or end - initial
    return _pieces(max(start, oldest), end)


def revisit_windows(st: dict, now: datetime, regular_start: datetime, every: timedelta,
                    limit: int) -> Tuple[List[Tuple[datetime, datetime]], List[str]]:
    """Narrow windows around messages not final yet (pending, getting status, unknown status, details missing) that
    the regular read no longer covers, each at most every ``every``, for two days at most; and their keys."""
    due = []
    for key, m in (st.get('msgs') or {}).items():
        t = _parse_time(m.get('t'))
        checked = _parse_time(m.get('r'))
        if not m.get('p') or t is None or t >= regular_start or t < now - PENDING_LOOKBACK:
            continue
        if checked is not None and now - checked < every:
            continue
        due.append((t, key))
    due.sort()
    out: List[List[datetime]] = []
    keys = []
    for t, key in due:
        start, end = t - REVISIT_BEFORE, min(t + REVISIT_AFTER, regular_start)
        if out and start <= out[-1][1]:
            out[-1][1] = max(out[-1][1], end)
        elif len(out) >= limit:
            break
        else:
            out.append([start, end])
        keys.append(key)
    return [(a, b) for a, b in out], keys


@dataclass
class TenantResult:
    name: str
    records: int = 0
    documents: int = 0
    unchanged: int = 0
    details: int = 0
    details_skipped: int = 0
    revisited: int = 0
    headers: int = 0
    headers_found: int = 0
    headers_skipped: int = 0
    header_errors: int = 0
    headers_forbidden: int = 0
    headers_no_mailbox: int = 0
    header_error: str = ''
    """the first header error of the run with its hint, shown in the panel"""
    error: str = ''
    done: bool = False


def process_window(client: GraphClient, st: dict, rows: List[dict], budget: List[int], result: TenantResult,
                   header_budget: Optional[List[int]] = None,
                   now: Optional[datetime] = None) -> Tuple[List[PostfixMessage], Dict[str, dict]]:
    """Messages to save for the records of one window, and their state entries to remember once they are saved.
    ``header_budget``: header requests left in this run (tenants with ``headers = true``)."""
    tenant = client.tenant
    msgs = st.get('msgs') or {}
    messages, remember = [], {}
    now = now or datetime.now(timezone.utc)
    header_budget = header_budget if header_budget is not None else [0]
    for key, grows in group_rows(rows).items():
        prev = msgs.get(key) or {}
        records = merge_records(prev.get('rows') or [], grows)
        events = dict(prev.get('ev') or {})
        wanted = wants_details(tenant, records, events)
        head = max(grows, key=lambda r: str(r.get('receivedDateTime') or ''))
        hd = dict(prev.get('hd') or {}) if tenant.headers else {}
        want_headers = tenant.headers and headers_due(key, head, records, hd, now)
        h = records_hash(records, events, 'ok' if hd.get('s') == 'ok' else '')
        if prev.get('h') == h and not wanted:
            if want_headers:
                hd = fetch_headers(client, key, head, records, hd, header_budget, result, now)
            if hd.get('s') != 'ok' or hd == prev.get('hd'):
                # nothing new for the entry (headers not found, left for later or given up): no save, only the state
                result.unchanged += 1
                if hd != (prev.get('hd') or {}):
                    remember[key] = dict(prev, hd=hd)
                continue
            want_headers = False            # read now: the entry is rebuilt with them below
        for r in wanted:
            if budget[0] < 1:
                break
            budget[0] -= 1
            result.details += 1
            try:
                evs = client.details(r['id'], r['to'])
            except Throttled:
                raise
            except GraphError as e:
                # one recipient the API cannot answer for must not hold the tenant up: kept without its events
                log.warning('Exchange Online "%s": no details for a recipient of trace %s: %s', tenant.name, r['id'], e)
                evs = []
            events[f"{r['id']}|{r['to'].lower()}"] = [
                {k: e.get(k) for k in ('dateTime', 'event', 'action', 'description')} for e in evs]
        if hd.get('s') == 'ok' and 'x' not in hd and not hd.get('rf'):
            # read in an earlier run and no longer kept: this rebuild would save the entry without them
            hd.update(rf=1, n=0)
            hd.pop('a', None)
        if want_headers or hd.get('rf'):
            if headers_due(key, head, records, hd, now) and 'x' not in hd:
                hd = fetch_headers(client, key, head, records, hd, header_budget, result, now)
        msg = build_message(tenant, key, head, records, events, hd.get('x'))
        if msg is None:
            continue
        messages.append(msg)
        missing = wants_details(tenant, records, events)
        if missing:
            result.details_skipped += 1
        remember[key] = {'t': _iso(msg.timestamp), 'h': records_hash(records, events, 'ok' if hd.get('s') == 'ok' else ''),
                         'rows': records, 'ev': events,
                         'p': bool(missing) or not all(is_final(r['st']) for r in records)}
        if hd:
            remember[key]['hd'] = hd
    return messages, remember


def documents(messages: List[PostfixMessage]) -> List[dict]:
    """``sent_mail`` documents, with the same rules as the mail logs (status of the worst recipient, hidden recipients,
    ``IGNORE_DOMAINS``)."""
    from mlp.main import build_documents
    return build_documents({'messages': {m.id: m for m in messages}, 'multiple_recipients': {}})


def _prune(st: dict, now: datetime, regular_start: Optional[datetime] = None):
    """Forget messages older than ``TRACE_KEEP``, and the header lines of those no read can rebuild any more (their
    latest record older than ``HEADER_TEXT_KEEP`` before the start of the regular read, not pending)."""
    limit = now - TRACE_KEEP
    st['msgs'] = {k: v for k, v in (st.get('msgs') or {}).items() if (_parse_time(v.get('t')) or limit) > limit}
    if regular_start is not None:
        text_limit = regular_start - HEADER_TEXT_KEEP
        for m in st['msgs'].values():
            hd = m.get('hd')
            if not hd or 'x' not in hd or m.get('p'):
                continue
            latest = max((t for t in (_parse_time(r.get('at')) for r in m.get('rows') or ()) if t), default=None)
            if (latest or text_limit) < text_limit:
                del hd['x']


async def import_tenant(tenant: Tenant, st: dict, save, now: datetime, deadline: float,
                        transport: Transport = http_request, clock: Callable[[], float] = time.time,
                        sleep: Callable[[float], None] = time.sleep) -> TenantResult:
    """Read, convert and save the new trace records of one tenant; ``st`` (its state) is updated after each save."""
    import asyncio
    result = TenantResult(tenant.name)
    client = GraphClient(tenant, transport, clock, sleep)
    budget = [max(0, settings.exchange_online_max_details)]
    header_budget = [max(0, settings.exchange_online_max_headers) if tenant.headers else 0]
    overlap = timedelta(minutes=max(0, settings.exchange_online_overlap_minutes))
    initial = timedelta(days=min(90, max(0.01, settings.exchange_online_initial_days)))
    every = timedelta(minutes=max(1, settings.exchange_online_revisit_minutes))

    async def read(start, end, regular: bool) -> bool:
        if clock() > deadline:
            log.info('Exchange Online "%s": time is up for this run, continuing from %s next time',
                     tenant.name, _iso(start))
            return False
        rows = await asyncio.to_thread(client.traces, start, end)
        result.records += len(rows)
        messages, remember = await asyncio.to_thread(process_window, client, st, rows, budget, result,
                                                     header_budget, now)
        docs = documents(messages)
        if docs:
            totals = await save(docs)
            if totals.get('errors'):
                result.error = f'{totals["errors"]} document(s) could not be saved'
                return False
        result.documents += len(docs)
        st.setdefault('msgs', {}).update(remember)
        if regular:
            st['last_end'] = _iso(end)
            st.pop('resume_from', None)
        return True

    regular: List[Tuple[datetime, datetime]] = []
    try:
        regular = windows(st, now, overlap, initial)
        for start, end in regular:
            if not await read(start, end, True):
                return result
        if regular:
            spans, keys = revisit_windows(st, now, regular[0][0], every, max(0, settings.exchange_online_max_revisits))
            for start, end in spans:
                if not await read(start, end, False):
                    return result
            for key in keys:
                if key in st.get('msgs', {}):
                    st['msgs'][key]['r'] = _iso(now)
            result.revisited = len(keys)
        result.done = True
    except Throttled as e:
        result.error = str(e)
    except GraphError as e:
        result.error = str(e) + _hint(e)
    except ConfigError as e:
        result.error = str(e)
    except OSError as e:
        result.error = f'connection failed: {e}'
    finally:
        _prune(st, now, regular[0][0] if regular else None)
    return result


AADSTS_HINTS = {
    'AADSTS90002': ' - check tenant_id',
    'AADSTS700016': ' - no such app in this tenant: check client_id and tenant_id',
    'AADSTS7000215': ' - the client secret is wrong: use its value, not its id',
    'AADSTS7000222': ' - the client secret has expired: create a new one',
    'AADSTS700027': ' - the certificate is not uploaded to the app registration (or has expired)',
    'AADSTS700024': ' - check the clock of the server (the signed assertion is out of its time range)',
}


def _hint(e: GraphError) -> str:
    text = str(e)
    for code, hint in AADSTS_HINTS.items():
        if code + ':' in text:
            return hint
    if 'Service principal-less' in text or 'service principal' in text.lower() and e.status == 401:
        return (f' - create the service principal of the message trace API in the tenant '
                f'(New-MgServicePrincipal -AppId {API_APP_ID}; it can take a few hours)')
    if e.status == 403:
        return ' - the app needs the application permission ExchangeMessageTrace.Read.All with admin consent'
    if e.code in ('invalid_client', 'unauthorized_client'):
        return ' - check client_id and the client secret or certificate'
    return ''


def enabled_tenants(panel: Optional[List[Tenant]] = None) -> List[Tenant]:
    """The tenants to import (none when the import is off or not configured); a broken file raises ``ConfigError``."""
    if not settings.import_exchange_online:
        return []
    src = combine(panel)
    if src.errors and panel is None:
        raise ConfigError(src.errors[0])
    return [t for t in src.tenants if t.enabled]


async def migrate(state: dict, names: Iterable[str], purge, persist: Callable[[dict], None]):
    """State of 2.7.0 (one document per trace id): the documents of every tenant (``names``: all of the config,
    disabled ones too, and all of the state) are removed and the time they cover is read again, so that every message
    is one document. ``purge(host, delete)`` returns the time of the oldest Exchange Online document of a tenant
    (``delete=False``) or deletes them all (``delete=True``). The state is saved (``persist``) before and after each
    delete, so a run that stops half way goes on where it stopped and never loses the start of the history."""
    if state.get('version') == STATE_VERSION:
        return
    if purge is None:
        state['version'] = STATE_VERSION
        return
    done = state.setdefault('purged', [])
    initial = timedelta(days=min(90, max(0.01, settings.exchange_online_initial_days)))
    for name in sorted(set(names) | set(state['tenants'])):
        if name in done:
            continue
        st = state['tenants'].get(name) or {}
        last = _parse_time(st.get('last_end'))
        if last is not None:
            oldest = await purge(name, False)
            start = min(oldest, last) if oldest else last - initial
            log.info('Exchange Online "%s": one entry per message now - the entries of 2.7.0 are replaced, reading '
                     'again from %s', name, _iso(start))
            state['tenants'][name] = {'resume_from': _iso(start)}
            persist(state)
        await purge(name, True)
        done.append(name)
        persist(state)
    state.pop('purged', None)
    state['version'] = STATE_VERSION
    persist(state)


async def run_import(save, now: Optional[datetime] = None, transport: Transport = http_request,
                     clock: Callable[[], float] = time.time, purge=None,
                     sleep: Callable[[float], None] = time.sleep, panel: Optional[List[Tenant]] = None,
                     broken: Optional[Dict[str, str]] = None, report=None) -> List[TenantResult]:
    """One import run for all tenants (called by the mail log import; does nothing before its interval is up).
    ``purge``: see :func:`migrate`. ``panel`` / ``broken``: the tenants of the administration panel and the names of
    its entries that cannot be used (``None``: the file only). ``report(result)`` (async) gets the result of every
    tenant that ran."""
    if not settings.import_exchange_online:
        log.info('Exchange Online: off (IMPORT_EXCHANGE_ONLINE=false)')
        return []
    src = combine(panel, broken)
    for e in src.errors:
        log.error('Exchange Online: %s - %s', e, 'nothing imported' if panel is None else 'tenant(s) skipped')
    if src.errors and panel is None:
        return []
    tenants = [t for t in src.tenants if t.enabled]
    if not tenants:
        return []
    now = now or datetime.now(timezone.utc)
    path = state_path()
    state = load_state(path)
    last_run = _parse_time(state.get('last_run'))
    interval = timedelta(minutes=max(1, settings.exchange_online_interval))
    if last_run is not None and timedelta(0) <= now - last_run < interval - timedelta(seconds=30):
        return []
    state['last_run'] = _iso(now)

    def persist(data):
        try:
            save_state(path, data)
        except OSError as e:
            log.error('Exchange Online: cannot write the state file %s: %s', path, e)

    await migrate(state, set(src.names), purge, persist)
    deadline = clock() + max(10, settings.exchange_online_run_seconds)
    results = []
    names = {t.name for t in tenants}
    for tenant in tenants:
        st = state['tenants'].setdefault(tenant.name, {})
        if clock() > deadline:
            log.info('Exchange Online "%s": skipped, the time for this run is up', tenant.name)
            continue
        res = await import_tenant(tenant, st, save, now, deadline, transport, clock, sleep)
        results.append(res)
        if report is not None:
            try:
                await report(res)
            except Exception as e:      # the result is only informative: never stop the import for it
                log.warning('Exchange Online "%s": cannot store the result of this run: %s', tenant.name, e)
        if res.error:
            log.error('Exchange Online "%s": %s', tenant.name, res.error)
        log.info('Exchange Online "%s": %d record(s), %d document(s) saved, %d unchanged, %d detail request(s), '
                 '%d message(s) not final read again%s',
                 tenant.name, res.records, res.documents, res.unchanged, res.details, res.revisited,
                 f', {res.details_skipped} message(s) without details (limit EXCHANGE_ONLINE_MAX_DETAILS)'
                 if res.details_skipped else '')
        if tenant.headers:
            log.info('Exchange Online "%s": %d header request(s), headers of %d message(s) read, %d error(s)%s',
                     tenant.name, res.headers, res.headers_found, res.header_errors,
                     f', {res.headers_skipped} message(s) left for later (limit EXCHANGE_ONLINE_MAX_HEADERS)'
                     if res.headers_skipped else '')
        try:
            save_state(path, state)
        except OSError as e:
            log.error('Exchange Online: cannot write the state file %s: %s', path, e)
    # tenants removed from the config (or disabled) are forgotten - not while a source could not be read completely
    if not src.errors:
        state['tenants'] = {k: v for k, v in state['tenants'].items() if k in names}
    try:
        save_state(path, state)
    except OSError as e:
        log.error('Exchange Online: cannot write the state file %s: %s', path, e)
    return results


# ----------------------------------------------------------------------------------------------------------------------
# exotest
# ----------------------------------------------------------------------------------------------------------------------

def check(name: Optional[str] = None, out=print, transport: Optional[Transport] = None,
          panel: Optional[List[Tenant]] = None, broken: Optional[Dict[str, str]] = None) -> bool:
    """``manage.py exotest``: the configuration, a token and the last hour of each tenant (or of ``name``); for tenants
    with ``headers = true`` also one header request. ``panel`` / ``broken``: see :func:`run_import`."""
    path = settings.exchange_online_config
    if not settings.import_exchange_online:
        out('IMPORT_EXCHANGE_ONLINE=false: the import is off (checking the configuration anyway)')
    src = combine(panel, broken)
    for e in src.errors:
        out(f'Configuration error: {e}')
    if src.errors and panel is None:
        return False
    tenants = src.tenants
    if not tenants and not src.errors:
        out(f'No tenants in the administration panel and no tenants file at {path} (EXCHANGE_ONLINE_CONFIG)')
        return False
    for t in src.overridden:
        out(f'{t.name}: the entry of {path} is not used (the panel has a tenant of this name)')
    if name:
        tenants = [t for t in tenants if t.name.lower() == name.lower()]
        if not tenants:
            out(f'No tenant named "{name}"')
            return False
    ok = not src.errors
    for t in tenants:
        ok = check_tenant(t, out, transport) and ok
    return ok


def check_tenant(t: Tenant, out=print, transport: Optional[Transport] = None, records: bool = True) -> bool:
    """``exotest`` of one tenant: certificate, sign-in, the last hour (``records``: a few records printed raw) and the
    header request of tenants with headers. Never prints a token or a secret."""
    where = 'panel' if t.source == 'panel' else 'file'
    out(f'--- {t.name} (tenant {t.tenant_id}, app {t.client_id}, {t.auth}, {where}'
        f'{"" if t.enabled else ", disabled"})')
    client = GraphClient(t, transport or http_request)
    try:
        if t.auth == 'certificate':
            cred = Credential(t)
            out(f'certificate: valid until {cred.not_after:%Y-%m-%d}, x5t#S256 {cred.x5t_s256}')
            client._credential = cred
        client.token()
        out('sign-in: OK')
        now = datetime.now(timezone.utc)
        rows = client.traces(now - timedelta(hours=1) - END_MARGIN, now - END_MARGIN)
        ids = {str(r.get('id') or '') for r in rows}
        out(f'message trace, last hour: {len(rows)} record(s), {len(ids)} trace id(s), '
            f'{len(group_rows(rows))} message(s)')
        if records:
            for r in rows[:5]:
                out('  ' + json.dumps({k: r.get(k) for k in ('id', 'receivedDateTime', 'status', 'senderAddress',
                                                             'recipientAddress', 'messageId', 'size', 'fromIP',
                                                             'toIP')}, ensure_ascii=False))
        if t.headers:
            return check_headers(client, rows, out)
        return True
    except (GraphError, ConfigError) as e:
        out(f'ERROR: {e}{_hint(e) if isinstance(e, GraphError) else ""}')
    except OSError as e:
        out(f'ERROR: connection failed: {e}')
    return False


def check_headers(client: GraphClient, rows: List[dict], out=print) -> bool:
    """``exotest`` of a tenant with headers: the headers of one delivered message of the last hour (a summary, no
    header values)."""
    for key, grows in group_rows(rows).items():
        records = merge_records([], grows)
        head = grows[-1]
        mailboxes = header_candidates(head, records) if key.startswith('m:') else []
        if not mailboxes:
            continue
        try:
            found = client.message_headers(mailboxes[0], str(head.get('messageId') or ''))
        except Throttled as e:
            out(f'headers: ERROR: {e}')
            return False
        except GraphError as e:
            out(f'headers: ERROR: {e}{header_hint(e)}')
            return False
        if found is None:
            out(f'headers: the message {head.get("messageId")} is not in the mailbox {mailboxes[0]} (not there yet, '
                f'moved or deleted) - the request itself works')
            return True
        auth = mail_headers.analyze_auth(found)
        summary = ', '.join(f'{k} {auth[k]}' for k in ('spf', 'dkim', 'dmarc', 'compauth', 'scl', 'bcl') if k in auth)
        out(f'headers: OK, {len(found)} header(s) of {head.get("messageId")} from {mailboxes[0]}, '
            f'{len(mail_headers.hops(found))} hop(s){", " + summary if summary else ", no authentication results"}')
        return True
    out('headers: no delivered message with a Message-ID in the last hour to try them with')
    return True
