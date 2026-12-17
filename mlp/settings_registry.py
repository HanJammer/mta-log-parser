"""
Registry of every setting of MTA Log Parser (2.8): key, type, default, group, description and how a change applies.

:mod:`mlp.settings` computes its module attributes through this registry (env value or default), and
:mod:`mlp.config_store` applies values stored in the administration panel with the same code. This module must not
import :mod:`mlp.settings`.

Value forms:

* **text** - an env value (always a string): ``from_text`` parses it leniently, like the 2.7 ``env_*`` helpers did.
* **typed** - the JSON value of the panel / API: ``str``, ``int``, ``float``, ``bool``, ``list`` of ``str`` or ``None``
  (an empty optional number). ``validate`` checks a panel value strictly (type, range, choices, extra check).
* **attribute** - what :mod:`mlp.settings` holds (``to_attr``), e.g. a time zone object or a list of tuples.
"""
import ipaddress
import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

#: Groups in display order. ``bootstrap`` holds the env-only values.
GROUPS = ('general', 'access', 'sessions', 'ldap', 'ldap_groups', 'entra', 'import', 'messages', 'parser', 'oauth2_proxy',
          'exchange_online', 'dns', 'api', 'bootstrap')
KINDS = ('str', 'int', 'float', 'bool', 'list', 'enum')
APPLIES = ('now', 'import', 'restart')

MAX_TEXT = 4096
MAX_LIST_ITEMS = 500


@dataclass(frozen=True)
class Setting:
    key: str
    group: str
    kind: str
    default: Any
    description: str
    attr: Optional[str] = None
    """Attribute of :mod:`mlp.settings`; None for values only run.sh / docker compose read"""
    applies: str = 'now'
    bootstrap: bool = False
    secret: bool = False
    choices: Tuple[str, ...] = ()
    min: Optional[float] = None
    max: Optional[float] = None
    optional: bool = False
    """``int`` / ``float``: empty is allowed and means "off" (``None``)"""
    clamp: bool = False
    """Env values outside min/max are clamped (2.7 behaviour) instead of being refused"""
    check: Optional[Callable[[Any], Optional[str]]] = None
    """Extra validation of a typed value (env and panel); returns an error message"""
    panel_check: Optional[Callable[[Any], Optional[str]]] = None
    """Validation of panel values only (stricter than what env accepts)"""
    convert: Optional[Callable[[Any], Any]] = None
    """typed -> attribute value (default: unchanged)"""
    shell: bool = False
    """Read by run.sh / docker compose only (shown read-only, never used by Python)"""

    # --- parsing ------------------------------------------------------------------------------

    def from_text(self, text: Optional[str]) -> Any:
        """Typed value of an env value (``None`` / empty -> default). Raises ValueError for an unusable value."""
        if text is None:
            return self.default
        if self.kind == 'str':
            return text
        t = text.strip()
        if t == '':
            return None if self.optional else self.default
        if self.kind == 'bool':
            return t.lower() in ('true', 'yes', 'y', '1', 'on')
        if self.kind == 'int':
            v = int(t)
            return self._clamped(v)
        if self.kind == 'float':
            v = float(t)
            return self._clamped(v)
        if self.kind == 'list':
            return [p.strip() for p in t.split(',') if p.strip()]
        if self.kind == 'enum':
            v = t.lower()
            if v not in self.choices:
                raise ValueError(f'must be one of {", ".join(self.choices)}')
            return v
        raise ValueError(f'unknown kind {self.kind}')  # pragma: no cover

    def _clamped(self, v):
        if self.clamp:
            if self.min is not None and v < self.min:
                v = type(v)(self.min)
            if self.max is not None and v > self.max:
                v = type(v)(self.max)
        return v

    def validate(self, value: Any) -> Any:
        """Strict check of a panel (JSON) value; returns the typed value or raises ValueError with a message."""
        k = self.kind
        if value is None or (value == '' and k in ('int', 'float')):
            if k in ('int', 'float') and self.optional:
                return None
            if k == 'str':
                value = ''
            elif k == 'list':
                value = []
            else:
                raise ValueError('a value is required')
        if k == 'str':
            if not isinstance(value, str):
                raise ValueError('must be text')
            if len(value) > MAX_TEXT:
                raise ValueError(f'at most {MAX_TEXT} characters')
            if any(c in value for c in '\x00\r\n'):
                raise ValueError('must be one line')
            typed = value
        elif k == 'bool':
            if not isinstance(value, bool):
                raise ValueError('must be true or false')
            typed = value
        elif k in ('int', 'float'):
            if isinstance(value, bool):
                raise ValueError('must be a number')
            if isinstance(value, str):
                try:
                    value = int(value.strip()) if k == 'int' else float(value.strip())
                except ValueError:
                    raise ValueError('must be a whole number' if k == 'int' else 'must be a number')
            if k == 'int':
                if isinstance(value, float) and value.is_integer():
                    value = int(value)
                if not isinstance(value, int):
                    raise ValueError('must be a whole number')
            elif not isinstance(value, (int, float)) or value != value or value in (float('inf'), float('-inf')):
                raise ValueError('must be a number')
            else:
                value = float(value)
            if self.min is not None and value < self.min:
                raise ValueError(f'at least {_num(self.min)}')
            if self.max is not None and value > self.max:
                raise ValueError(f'at most {_num(self.max)}')
            typed = value
        elif k == 'list':
            if isinstance(value, str):
                value = [p for p in value.split(',')]
            if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
                raise ValueError('must be a list of texts')
            items = []
            for x in value:
                x = x.strip()
                if not x:
                    continue
                if ',' in x or any(c in x for c in '\x00\r\n') or len(x) > 512:
                    raise ValueError(f'invalid entry {x[:40]!r} (no commas or line breaks, at most 512 characters)')
                if x not in items:
                    items.append(x)
            if len(items) > MAX_LIST_ITEMS:
                raise ValueError(f'at most {MAX_LIST_ITEMS} entries')
            typed = items
        elif k == 'enum':
            if not isinstance(value, str) or value.strip().lower() not in self.choices:
                raise ValueError(f'must be one of {", ".join(self.choices)}')
            typed = value.strip().lower()
        else:  # pragma: no cover
            raise ValueError('unknown type')
        for fn in (self.check, self.panel_check):
            msg = fn(typed) if fn else None
            if msg:
                raise ValueError(msg)
        return typed

    def to_attr(self, typed: Any) -> Any:
        return self.convert(typed) if self.convert else typed

    def to_text(self, typed: Any) -> str:
        """Typed value written like an env value (for the CLI and logs)."""
        if typed is None:
            return ''
        if self.kind == 'list':
            return ','.join(typed)
        if self.kind == 'bool':
            return 'true' if typed else 'false'
        return str(typed)

    def describe(self) -> dict:
        return {
            'key': self.key, 'group': self.group, 'type': self.kind, 'secret': self.secret,
            'bootstrap': self.bootstrap, 'shell': self.shell, 'applies': self.applies,
            'description': self.description, 'choices': list(self.choices), 'min': self.min, 'max': self.max,
            'optional': self.optional,
        }


def _num(v):
    return int(v) if float(v).is_integer() else v


# --- extra checks ---------------------------------------------------------------------------------

def _check_regex(v: str) -> Optional[str]:
    if not v:
        return None
    try:
        re.compile(v)
    except re.error as e:
        return f'not a valid regular expression ({e})'
    return None


def _check_searchfilter(v: str) -> Optional[str]:
    try:
        out = v % ('attr', 'login')
    except (TypeError, ValueError):
        return 'must contain exactly two %s: the attribute and the login, e.g. (%s=%s)'
    if 'attr' not in out or 'login' not in out:
        return 'must contain exactly two %s: the attribute and the login, e.g. (%s=%s)'
    return None


LDAP_URL_RE = re.compile(r'^(ldaps?://[^/\s]+|ldapi://\S*)$', re.IGNORECASE)


def _check_ldap_urls(v: str) -> Optional[str]:
    for u in re.split(r'[\s,]+', v or ''):
        if u and not LDAP_URL_RE.match(u.rstrip('/')):
            return f'{u!r} is not an LDAP URL such as ldaps://dc1.example.com:636'
    return None


def _check_networks(v: List[str]) -> Optional[str]:
    for n in v:
        try:
            ipaddress.ip_network(n, strict=False)
        except ValueError:
            return f'{n!r} is not an IP network such as 10.0.0.0/8'
    return None


def _check_ips(v: List[str]) -> Optional[str]:
    for n in v:
        try:
            ipaddress.ip_address(n)
        except ValueError:
            return f'{n!r} is not an IP address'
    return None


def _check_timezone(v: str) -> Optional[str]:
    if not v.strip():
        return None
    import pytz
    try:
        pytz.timezone(v.strip())
    except pytz.UnknownTimeZoneError:
        return f'{v!r} is not a known time zone (e.g. Europe/Warsaw, UTC)'
    return None


def _check_proxy_names(v: List[str]) -> Optional[str]:
    for e in v:
        pattern, sep, name = e.partition('=')
        if not sep or not pattern.strip() or not name.strip():
            return f'{e!r}: use pattern=name'
    return None


def _check_log_files(v: List[str]) -> Optional[str]:
    for e in v:
        p = e.replace('\\', '/')
        if p.startswith('/') or re.match(r'^[A-Za-z]:', p) or '..' in p.split('/') or p.startswith('~'):
            return f'{e!r}: only names / patterns relative to MAIL_LOG_PATH (no absolute paths, no "..")'
    return None


_HOST_RE = re.compile(r'^[A-Za-z0-9._:\-]{1,255}$')


def _check_hosts(v: List[str]) -> Optional[str]:
    for h in v:
        if not _HOST_RE.match(h):
            return f'{h!r} is not a server name'
    return None


_ORIGIN_RE = re.compile(r'^https?://[A-Za-z0-9.\-]+(?::\d{1,5})?$|^https?://\[[0-9A-Fa-f:.]+\](?::\d{1,5})?$')


def _check_origins(v: List[str]) -> Optional[str]:
    for o in v:
        if not _ORIGIN_RE.match(o):
            return f'{o!r} is not an origin such as http://localhost:6274 (scheme, host and port, no path)'
    return None


def _lower_origins(v: List[str]) -> List[str]:
    return [o.lower().rstrip('/') for o in v]


GUID_RE = re.compile(r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$')


def _check_guid(v: str) -> Optional[str]:
    if v and not GUID_RE.match(v.strip()):
        return 'must be a GUID such as 00000000-0000-0000-0000-000000000001 (find it on the app registration\'s Overview)'
    return None


_REDIRECT_RE = re.compile(r'^https?://[^/\s?#]+(/[^\s?#]*)?$', re.IGNORECASE)


def _check_redirect_uri(v: str) -> Optional[str]:
    if v and not _REDIRECT_RE.match(v.strip()):
        return 'must be an http(s) URL without query or fragment, e.g. https://mlp.example.com/api/auth/entra/callback'
    return None


def _check_entra_group(v: str) -> Optional[str]:
    if v and (len(v.strip()) > 256 or any(ord(c) < 32 for c in v)):
        return 'a group object ID (GUID) or a display name of at most 256 characters'
    return None


def _strip(v: str) -> str:
    return (v or '').strip()


def _check_group(v: str) -> Optional[str]:
    if v and any(c in v for c in '()*\\\x00'):
        return 'a group DN (CN=mlp_admins,OU=Groups,DC=example,DC=com) or a group name, without ( ) * \\'
    return None


# --- converters -----------------------------------------------------------------------------------

_COLUMN_ALIASES = {'mail_from': 'from', 'sender': 'from', 'mail_to': 'to', 'recipient': 'to', 'recipients': 'to',
                   'id': 'queue_id', 'timestamp': 'time', 'sasl_username': 'sasl', 'status.message': 'status_message'}


def exclude_columns(v: List[str]) -> List[str]:
    """Columns the web UI must not offer: our column ids, plus upstream's names. Time and status always stay."""
    out = []
    for c in v:
        c = _COLUMN_ALIASES.get(c.strip().lower(), c.strip().lower())
        if c and c not in ('time', 'status') and c not in out:
            out.append(c)
    return out


def proxy_names(v: List[str]) -> List[Tuple[str, str]]:
    return [(p.strip().lower(), n.strip()) for p, sep, n in (e.partition('=') for e in v)
            if sep and p.strip() and n.strip()]


def detect_log_timezone(environ=None, timezone_file='/etc/timezone', localtime='/etc/localtime'):
    """
    Timezone of log timestamps that carry no offset (BSD syslog "Oct 26 06:28:47"): ``LOG_TIMEZONE``, else the
    machine's own zone - ``TZ``, ``/etc/timezone`` or the ``/etc/localtime`` link - else UTC. Mail servers log in
    their local time, so the host's zone is a better default than UTC; RFC 3339 timestamps carry their offset and are
    not affected.
    """
    import pytz
    get = (lambda k: (environ or {}).get(k, '')) if environ is not None else (lambda k: os.environ.get(k, ''))
    candidates = [get('LOG_TIMEZONE'), get('TZ')]
    try:
        with open(timezone_file, encoding='utf-8') as fh:
            candidates.append(fh.read().strip())
    except OSError:
        pass
    try:
        target = os.path.realpath(localtime)
        if 'zoneinfo/' in target.replace('\\', '/'):
            candidates.append(target.replace('\\', '/').split('zoneinfo/', 1)[1])
    except OSError:
        pass
    for i, name in enumerate(candidates):
        name = (name or '').strip().lstrip(':')
        if not name:
            continue
        try:
            return pytz.timezone(name)
        except pytz.UnknownTimeZoneError:
            if i == 0:
                raise ValueError(f'LOG_TIMEZONE={name!r} is not a known timezone (e.g. Europe/Warsaw, UTC)')
    return pytz.UTC


def detect_timezone(value: str):
    """``LOG_TIMEZONE`` (an unknown name -> error log and the machine's zone), else the machine's zone, else UTC."""
    try:
        return detect_log_timezone({'LOG_TIMEZONE': value or '', 'TZ': os.environ.get('TZ', '')})
    except ValueError as e:
        log.error('%s - using the machine\'s time zone', e)
        return detect_log_timezone({'LOG_TIMEZONE': '', 'TZ': os.environ.get('TZ', '')})


def _csv_text(v: List[str]) -> str:
    return ','.join(v)


def _lower_list(v: List[str]) -> List[str]:
    return [x.lower() for x in v]


# --- the registry -------------------------------------------------------------------------------

def S(key, group, kind, default, description, **kw) -> Setting:
    if 'attr' not in kw and not kw.get('shell'):
        kw['attr'] = key.lower()
    return Setting(key=key, group=group, kind=kind, default=default, description=description, **kw)


_B = dict(bootstrap=True, applies='restart')
_SH = dict(bootstrap=True, applies='restart', shell=True)
_I = dict(applies='import')

REGISTRY: List[Setting] = [
    # --- general (web UI) ---
    S('MAIL_DOMAIN', 'general', 'str', '', 'Title shown in the header and on the login page.'),
    S('DATETIME_FORMAT', 'general', 'str', 'HH:mm:ss, DD.MM.YYYY',
      'Legacy date format (moment.js) still accepted in date filters of 1.x clients.'),
    S('GUI_MAX_LOG_PERIOD', 'general', 'int', 4320, 'Largest auto-refresh log period offered in the user settings '
      '(minutes).', min=1, max=525600),
    S('GUI_REFRESH_BLOCK', 'general', 'bool', True, 'Show "processing" and pause auto-refresh while an import runs.'),
    S('DEFAULT_LIMIT', 'general', 'int', 50, 'Rows per page when a client does not ask for a page size.',
      min=1, max=100000),
    S('MAX_LIMIT', 'general', 'int', 1000, 'Largest page size, also the row limit of "export all".',
      min=1, max=1000000),
    S('EXCLUDE_GUI_COLUMNS', 'general', 'list', [], 'Columns the web UI does not offer (table, column chooser, '
      'export), e.g. sasl, dkim. Not an access control: details and the API still show every field.',
      attr='exclude_gui_columns', convert=exclude_columns),
    S('EXCLUDE_FROM_TOP_SENDERS', 'general', 'list', [], 'Addresses never counted in the top senders.',
      convert=_csv_text),
    S('EXCLUDE_FROM_TOP_RECIPIENTS', 'general', 'list', [], 'Addresses never counted in the top recipients.',
      convert=_csv_text),
    S('QUERY_TIMEOUT', 'general', 'int', 60, 'Give up on one API query after this many seconds (0 = no limit).',
      min=0, max=3600),
    S('RETHINK_ARR_LIMIT', 'general', 'int', 100000, 'Largest array RethinkDB builds for one query (statistics, '
      'export).', min=1000, max=100000000),
    S('FLOWS_MAX_DAYS', 'general', 'int', 31, 'Flows view: the longest time window read, counted back from its end '
      '(days).', min=1, max=366),
    S('FLOWS_MAX_DOCS', 'general', 'int', 50000, 'Flows view: entries read at most (the newest are kept; about 2.5 s '
      'per 50 000).', min=100, max=1000000),

    # --- access ---
    S('ADMIN_ONLY_SERVERS', 'access', 'list', [], 'Servers (host names) only admins see. Managed in "Users & '
      'access".', check=_check_hosts),
    S('DEFAULT_SERVER_ACCESS', 'access', 'enum', 'all', 'Servers an operator without an own entry sees: all (except '
      'admin-only ones) or none.', choices=('all', 'none')),

    # --- sessions ---
    S('SESSION_COOKIE_SECURE', 'sessions', 'bool', False, 'Send the session cookie over HTTPS only (set when MLP is '
      'served over HTTPS).'),
    S('SESSION_LIFETIME_HOURS', 'sessions', 'int', 12, 'Log in again after this many hours.', min=1, max=8760),
    S('LOGIN_MAX_FAILURES', 'sessions', 'int', 5, 'Failed logins allowed per address and login within the window '
      '(0 = no limit).', min=0, max=10000),
    S('LOGIN_MAX_FAILURES_IP', 'sessions', 'int', 50, 'Failed logins allowed per address within the window '
      '(0 = no limit).', min=0, max=100000),
    S('LOGIN_THROTTLE_WINDOW', 'sessions', 'int', 900, 'Login throttling window (seconds).', min=1, max=86400),
    S('TRUSTED_PROXIES', 'sessions', 'list', [], 'Reverse proxies (addresses or networks, e.g. 172.20.0.0/16 for a '
      'Traefik or nginx container) whose X-Forwarded-For header names the client; the login throttling and the logs '
      'then use the client\'s address. Empty = the connecting address is the client.', panel_check=_check_networks),
    S('ROLE_RECHECK_MINUTES', 'sessions', 'int', 15, 'LDAP and Microsoft Entra ID: how often the group membership of a '
      'logged-in user (and of the owner of an API token) is checked again (minutes).', min=1, max=1440),
    S('AUTH_MODE', 'sessions', 'enum', 'auto', 'Login method: auto = LDAP when LDAP_CONNECT is set, else local '
      'accounts; local; ldap; entra = Microsoft Entra ID (sign-in with Microsoft). Changing it ends every session. '
      'Locked out: run.sh settings set AUTH_MODE=auto.', choices=('auto', 'local', 'ldap', 'entra')),

    # --- LDAP ---
    S('LDAP_CONNECT', 'ldap', 'str', '', 'LDAP servers (spaces or commas), tried in this order when one cannot be '
      'reached. With AUTH_MODE=auto: empty = local accounts, and changing it switches the login method at once.',
      panel_check=_check_ldap_urls),
    S('LDAP_VERSION', 'ldap', 'int', 3, 'LDAP protocol version.', min=2, max=3),
    S('LDAP_BIND_DN', 'ldap', 'str', '', 'Service account that searches the directory.'),
    S('LDAP_BIND_DN_PWD', 'ldap', 'str', '', 'Password of the service account.', secret=True),
    S('LDAP_SEARCHBASE', 'ldap', 'str', '', 'Where users are searched, e.g. DC=example,DC=com.'),
    S('LDAP_SEARCHFILTER', 'ldap', 'str', '(%s=%s)', 'Search filter with two %s: the attribute and the login, '
      'e.g. (&(objectClass=user)(%s=%s)).', panel_check=_check_searchfilter),
    S('LDAP_USERNAME_ATTR', 'ldap', 'str', '', 'Attributes the login may match (comma separated), e.g. '
      'sAMAccountName,userPrincipalName. Empty = sAMAccountName.'),
    S('LDAP_USERNAME_DOMAIN_PART', 'ldap', 'str', '', 'Active Directory: a plain login binds as '
      'login@<this domain>; empty = bind with the user\'s DN.'),
    S('LDAP_TIMEOUT', 'ldap', 'int', 10, 'Timeout of LDAP network operations (seconds).', min=1, max=300),

    # --- LDAP groups ---
    S('LDAP_ADMIN_GROUP', 'ldap_groups', 'str', '', 'Group whose members are admins: a DN or a group name '
      '(e.g. mlp_admins). Empty and no operator group = every LDAP user is an admin.', check=_check_group),
    S('LDAP_OPERATOR_GROUP', 'ldap_groups', 'str', '', 'Group whose members are operators (work with the data, no '
      'administration).', check=_check_group),
    S('LDAP_GROUP_MEMBERSHIP', 'ldap_groups', 'enum', 'memberof', 'How membership is read: memberof = the user\'s '
      'memberOf attribute; nested = Active Directory rule LDAP_MATCHING_RULE_IN_CHAIN (nested groups too); member = '
      'the group\'s member / uniqueMember / memberUid (OpenLDAP).', choices=('memberof', 'nested', 'member')),
    S('LDAP_GROUP_SEARCHBASE', 'ldap_groups', 'str', '', 'Where group names are looked up (default: LDAP_SEARCHBASE).'),
    S('LDAP_DEFAULT_ROLE', 'ldap_groups', 'enum', 'none', 'Role of LDAP users in none of the groups (when a group is '
      'configured): none = no access, or operator.', choices=('none', 'operator')),

    # --- Microsoft Entra ID sign-in (2.11) ---
    S('ENTRA_TENANT_ID', 'entra', 'str', '', 'Directory (tenant) ID of your Microsoft Entra ID, a GUID. Only users of '
      'this tenant can sign in.', check=_check_guid, convert=_strip),
    S('ENTRA_CLIENT_ID', 'entra', 'str', '', 'Application (client) ID of the app registration, a GUID.',
      check=_check_guid, convert=_strip),
    S('ENTRA_CLIENT_SECRET', 'entra', 'str', '', 'Client secret of the app registration (the secret Value, not its '
      'ID).', secret=True),
    S('ENTRA_REDIRECT_URI', 'entra', 'str', '', 'Redirect URI registered for the app (platform Web), e.g. '
      'https://mlp.example.com/api/auth/entra/callback. Empty = built from the request (behind a reverse proxy set '
      'it, or TRUSTED_PROXIES).', check=_check_redirect_uri, convert=_strip),
    S('ENTRA_ADMIN_GROUP', 'entra', 'str', '', 'Entra ID group whose members are admins (nested groups count): object '
      'ID or display name. Required for AUTH_MODE=entra.', check=_check_entra_group, convert=_strip),
    S('ENTRA_OPERATOR_GROUP', 'entra', 'str', '', 'Entra ID group whose members are operators: object ID or display '
      'name.', check=_check_entra_group, convert=_strip),
    S('ENTRA_DEFAULT_ROLE', 'entra', 'enum', 'none', 'Role of Entra ID users in none of the groups: none = no access, '
      'or operator.', choices=('none', 'operator')),

    # --- import ---
    S('MTA', 'import', 'enum', 'postfix', 'Mail server whose logs are read.',
      choices=('postfix', 'exim', 'sendmail', 'exchange'), **_I),
    S('MAIL_LOG_FILENAME', 'import', 'list', ['mail.log'], 'Log files: names and/or glob patterns relative to '
      'MAIL_LOG_PATH (e.g. mail.log, mail.log.1, hosts/*/mail.log); .gz is read transparently.',
      attr='mail_log_filename', convert=_csv_text, panel_check=_check_log_files, **_I),
    S('MAIL_HOST_NAME', 'import', 'str', '', 'Server name for log lines without a syslog host field.', **_I),
    S('LOG_TIMEZONE', 'import', 'str', '', 'Time zone of log times without an offset (e.g. Europe/Warsaw); empty = '
      'the machine\'s zone.', attr='log_timezone', convert=detect_timezone, check=_check_timezone, **_I),
    S('DATETIME_INPUT_LENGTH', 'import', 'int', 20, 'Length of the date at the start of a log line in unusual formats '
      '(RFC 3339 and BSD syslog are recognised directly).', min=1, max=100, **_I),
    S('HOUSEKEEPING_DAYS', 'import', 'int', None, 'Delete messages older than this many days at every import '
      '(empty = keep everything).', optional=True, min=1, max=36500, **_I),
    S('IMPORT_BATCH_SIZE', 'import', 'int', 500, 'Messages saved per database request while importing.',
      min=1, max=10000, clamp=True, **_I),
    S('PARSE_REMEMBER_POSITION', 'import', 'bool', False, 'Incremental import (postfix): read only the new lines of '
      'every log file.', **_I),
    S('PARSE_PENDING_DAYS', 'import', 'int', 7, 'Unfinished messages without a new line for this many days are '
      'forgotten (incremental import).', min=1, max=365, **_I),

    # --- messages ---
    S('LEGACY_MULTIPLE_STATUS', 'messages', 'bool', False, 'Messages with several recipients get the 1.x status '
      '"multiple" instead of their worst delivery.', **_I),
    S('HIDDEN_RECIPIENTS', 'messages', 'list', [], 'Recipients added to (nearly) every message, e.g. an archive copy: '
      'addresses or shell patterns (*@archive.example.com). Kept in the details, left out of the list.',
      convert=_lower_list, **_I),
    S('IGNORE_DOMAINS', 'messages', 'list', ['localhost', '127.0.0.1'], 'Messages from or to these domains are not imported '
      '(e.g. localhost).',
      **_I),
    S('DECODE_SRS', 'messages', 'bool', True, 'Show the original sender of SRS-rewritten senders.', **_I),
    S('IMPORT_SASL_FAILURES', 'messages', 'bool', True, 'Import failed SASL logins as rejected entries.', **_I),
    S('MERGE_MILTER_HANDOFF', 'messages', 'bool', True, 'Merge a reception a milter took over into the copy it '
      'injected again (e.g. MailScanner).', **_I),

    # --- parser pattern overrides ---
    *[S(f'PARSER_{f.upper()}_REGEX', 'parser', 'str', '', f'Replaces the built-in pattern of the field "{f}" for '
        f'the configured MTA (same number of capture groups; empty = built-in).', attr=None, panel_check=_check_regex, **_I)
      for f in ('to', 'from', 'subject', 'size', 'client', 'relay', 'status', 'message_id')],

    # --- email-oauth2-proxy ---
    S('IMPORT_OAUTH2_PROXY', 'oauth2_proxy', 'bool', True, 'Read email-oauth2-proxy logs found among the mail logs.',
      **_I),
    S('OAUTH2_PROXY_NAMES', 'oauth2_proxy', 'list', [], 'Service names of the proxies: pattern=name entries (shell '
      'pattern on the syslog program name), first match wins.', convert=proxy_names, panel_check=_check_proxy_names, **_I),

    # --- Exchange Online ---
    S('IMPORT_EXCHANGE_ONLINE', 'exchange_online', 'bool', True, 'Read the message trace of the tenants (managed in '
      'the "Exchange Online" tab, or the legacy EXCHANGE_ONLINE_CONFIG file); off = kill switch.', **_I),
    S('EXCHANGE_ONLINE_INTERVAL', 'exchange_online', 'int', 5, 'Minutes between two reads of the message trace.',
      min=1, max=1440, **_I),
    S('EXCHANGE_ONLINE_OVERLAP_MINUTES', 'exchange_online', 'int', 60, 'Each read goes back this far before the end '
      'of the previous one.', min=0, max=1440, **_I),
    S('EXCHANGE_ONLINE_INITIAL_DAYS', 'exchange_online', 'float', 1.0, 'How far back the first read of a tenant goes '
      '(days, at most 90).', min=0.01, max=90, **_I),
    S('EXCHANGE_ONLINE_MAX_DETAILS', 'exchange_online', 'int', 20, 'Detail requests per tenant and run.',
      min=0, max=1000, **_I),
    S('EXCHANGE_ONLINE_MAX_HEADERS', 'exchange_online', 'int', 20, 'Header requests (headers of a message from a '
      'mailbox, tenants with headers = true) per tenant and run.', min=0, max=1000, **_I),
    S('EXCHANGE_ONLINE_RUN_SECONDS', 'exchange_online', 'int', 120, 'Time limit of one run for all tenants (seconds).',
      min=10, max=3600, **_I),
    S('EXCHANGE_ONLINE_REVISIT_MINUTES', 'exchange_online', 'int', 30, 'Messages not final yet are read again at '
      'most this often (minutes).', min=1, max=1440, **_I),
    S('EXCHANGE_ONLINE_MAX_REVISITS', 'exchange_online', 'int', 20, 'Narrow windows read again per tenant and run.',
      min=0, max=1000, **_I),

    # --- reverse DNS ---
    S('RESOLVE_CLIENT_NAMES', 'dns', 'bool', False, 'Look up PTR names of clients logged as "unknown".', **_I),
    S('RESOLVE_NETWORKS', 'dns', 'list', ['10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '100.64.0.0/10',
                                          'fc00::/7'], 'Only addresses in these networks are looked up.',
      panel_check=_check_networks, **_I),
    S('DNS_SERVERS', 'dns', 'list', [], 'DNS servers for the lookups (empty = the system resolver).',
      panel_check=_check_ips, **_I),
    S('DNS_TIMEOUT', 'dns', 'float', 2.0, 'Timeout of one lookup (seconds).', min=0.1, max=60, **_I),
    S('DNS_CACHE_HOURS', 'dns', 'int', 24, 'Names are kept this many hours.', min=1, max=8760, clamp=True, **_I),
    S('DNS_MAX_LOOKUPS', 'dns', 'int', 200, 'Lookups per import run.', min=0, max=100000, clamp=True, **_I),
    S('DNS_LOOKUP_BUDGET', 'dns', 'float', 30.0, 'Seconds per import run for lookups.', min=1, max=3600, clamp=True,
      **_I),

    # --- REST API and MCP (2.10) ---
    S('API_ENABLED', 'api', 'bool', False, 'REST API /api/v1 for API tokens (read-only), with its OpenAPI document.'),
    S('MCP_ENABLED', 'api', 'bool', False, 'MCP server /mcp for AI agents (read-only tools, API tokens with the mcp '
      'scope).'),
    S('API_OPERATORS_MAY_CREATE_TOKENS', 'api', 'bool', True, 'Operators may create their own API tokens (admins '
      'always may).'),
    S('API_TOKEN_MAX_DAYS', 'api', 'int', 365, 'Longest lifetime of a new API token (days, 0 = tokens may never '
      'expire).', min=0, max=3650),
    S('API_RATE_LIMIT', 'api', 'int', 120, 'Requests per minute per API token (counted per worker process).',
      min=1, max=100000),
    S('MCP_INCLUDE_LOG_LINES', 'api', 'bool', True, 'MCP tools may return raw log lines (off: never; addresses and '
      'subjects are still sent).'),
    S('MCP_ALLOWED_ORIGINS', 'api', 'list', [], 'Browser origins allowed to call /mcp, e.g. http://localhost:6274 '
      '(requests without an Origin header, i.e. not from a browser, are always allowed).', check=_check_origins,
      convert=_lower_origins),

    # --- bootstrap (env only) ---
    S('RETHINK_HOST', 'bootstrap', 'str', 'localhost', 'RethinkDB host.', **_B),
    S('RETHINK_PORT', 'bootstrap', 'int', 28015, 'RethinkDB port.', **_B),
    S('RETHINK_DB', 'bootstrap', 'str', 'maildata', 'RethinkDB database.', **_B),
    S('RETHINK_USER', 'bootstrap', 'str', '', 'RethinkDB account (optional).', **_B),
    S('RETHINK_PASSWORD', 'bootstrap', 'str', '', 'RethinkDB password (optional).', secret=True, **_B),
    S('SECRET_KEY', 'bootstrap', 'str', '', 'Signs session cookies and encrypts the secrets stored in the panel '
      '(empty = generated in instance/secret_key).', secret=True, **_B),
    S('INSTANCE_PATH', 'bootstrap', 'str', '', 'Directory of the generated secret key and the import state.', **_B),
    S('PATH_PREFIX', 'bootstrap', 'str', '', 'URL path prefix behind a reverse proxy (e.g. /logs).', **_B),
    S('MAIL_LOG_PATH', 'bootstrap', 'str', '/var/log', 'Directory of the mail logs (mounted into the container).',
      **_B),
    S('LOCK_FILE', 'bootstrap', 'str', '', 'Lock file that exists while an import runs.', **_B),
    S('PARSE_STATE_FILE', 'bootstrap', 'str', '', 'State file of the incremental import.', **_B),
    S('EXCHANGE_ONLINE_CONFIG', 'bootstrap', 'str', '/app/exchange-online/tenants.toml', 'Legacy Exchange Online '
      'tenants file (optional; tenants are managed in the panel, a name in both places is taken from the panel).',
      **_B),
    S('EXCHANGE_ONLINE_STATE', 'bootstrap', 'str', '', 'State file of the Exchange Online import.', **_B),
    S('DEBUG', 'bootstrap', 'bool', False, 'Debug mode of the web framework.', attr='DEBUG', **_B),
    S('HOST', 'bootstrap', 'str', '127.0.0.1', 'Address the web server listens on (run.sh).', **_SH),
    S('PORT', 'bootstrap', 'str', '8487', 'Port of the web server (run.sh, docker compose).', **_SH),
    S('GU_WORKERS', 'bootstrap', 'str', '10', 'Web server worker processes (run.sh).', **_SH),
    S('PARSE_INTERVAL', 'bootstrap', 'str', '1', 'Minutes between imports (run.sh; 0 = off).', **_SH),
    S('COMMAND', 'bootstrap', 'str', 'prod', 'Start command of the container (docker compose).', **_SH),
    S('MAIL_LOG_GID', 'bootstrap', 'str', '4', 'Group that may read the mail log (docker compose).', **_SH),
    S('RETHINK_EXP_GUI_PORT', 'bootstrap', 'str', '8080', 'Host port of the RethinkDB admin page (docker compose).',
      **_SH),
]

BY_KEY: Dict[str, Setting] = {s.key: s for s in REGISTRY}
assert len(BY_KEY) == len(REGISTRY), 'duplicate setting key'
assert all(s.group in GROUPS and s.kind in KINDS and s.applies in APPLIES for s in REGISTRY)

#: Panel keys whose change needs the bind password in the same save (it would go to a new host / account).
SECRET_GUARDS = {'LDAP_CONNECT': 'LDAP_BIND_DN_PWD', 'LDAP_BIND_DN': 'LDAP_BIND_DN_PWD',
                 'ENTRA_TENANT_ID': 'ENTRA_CLIENT_SECRET', 'ENTRA_CLIENT_ID': 'ENTRA_CLIENT_SECRET'}

ENTRA_REQUIRED = ('ENTRA_TENANT_ID', 'ENTRA_CLIENT_ID', 'ENTRA_CLIENT_SECRET', 'ENTRA_ADMIN_GROUP')
"""Settings ``AUTH_MODE=entra`` cannot work without"""


def cross_check(effective: Callable[[str], Any], touched: set) -> Dict[str, str]:
    """
    Rules across settings, checked on the merged result of a save (``effective(KEY)`` = the typed value after it) when
    the save touches one of the keys involved: the login method must be usable.
    """
    errors: Dict[str, str] = {}
    mode = effective('AUTH_MODE')
    if mode == 'entra' and touched & ({'AUTH_MODE'} | {k for k in BY_KEY if k.startswith('ENTRA_')}):
        missing = [k for k in ENTRA_REQUIRED if not (effective(k) or '').strip()]
        for k in missing:
            errors[k] = 'required while AUTH_MODE=entra'
        if missing and 'AUTH_MODE' in touched:
            errors['AUTH_MODE'] = f'Microsoft Entra ID sign-in needs {", ".join(missing)} first'
    if mode == 'ldap' and touched & {'AUTH_MODE', 'LDAP_CONNECT'} and not (effective('LDAP_CONNECT') or '').strip():
        errors['AUTH_MODE' if 'AUTH_MODE' in touched else 'LDAP_CONNECT'] = 'AUTH_MODE=ldap needs LDAP_CONNECT'
    return errors


def editable() -> List[Setting]:
    return [s for s in REGISTRY if not s.bootstrap]


def env_text(key: str, environ=None) -> Optional[str]:
    """The env value of ``key`` (``None`` when unset or empty, like the 2.7 ``env_*`` helpers)."""
    v = (os.environ if environ is None else environ).get(key)
    return None if v is None or (v == '' and BY_KEY[key].kind != 'str') else v


def env_typed(key: str, environ=None) -> Tuple[Any, bool, Optional[str]]:
    """
    ``(typed value, from env?, error)`` of ``key`` from the environment: an unusable env value gives the default and
    an error message (logged by the caller).
    """
    s = BY_KEY[key]
    text = env_text(key, environ)
    if text is None:
        return s.default, False, None
    try:
        typed = s.from_text(text)
        msg = s.check(typed) if s.check and typed not in (None, '', []) else None
        if msg:
            raise ValueError(msg)
        return typed, True, None
    except ValueError as e:
        return s.default, False, f'{key}={text!r} is not usable ({e}) - using the default'


def initial(key: str):
    """Attribute value of ``key`` from env / default (used by :mod:`mlp.settings` at import time)."""
    typed, _, err = env_typed(key)
    if err:
        log.error('%s', err)
    return BY_KEY[key].to_attr(typed)
