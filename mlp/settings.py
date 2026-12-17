"""

Copyright::
    +===================================================+
    |                 © 2019 Privex Inc.                |
    |               https://www.privex.io               |
    +===================================================+
    |                                                   |
    |        Postfix Log Parser / Web UI                |
    |                                                   |
    |        Core Developer(s):                         |
    |                                                   |
    |          (+)  Chris (@someguy123) [Privex]        |
    |                                                   |
    +===================================================+

"""
from collections import namedtuple
from typing import List, Dict

import pytz

from os import getenv as env, path as path
from dotenv import load_dotenv
from privex.helpers import env_bool, env_csv, env_int

load_dotenv()

DEBUG = env_bool('DEBUG', False)

vue_debug = env_bool('VUE_DEBUG', False)
"""
If True, the development version of Vue (with devtools support and logging) will be used instead of the 
production minified version.
"""

rethink_host = env('RETHINK_HOST', 'localhost')
rethink_port = int(env('RETHINK_PORT', 28015))
rethink_db = env('RETHINK_DB', 'maildata')
rethink_arr_limit = int(env('RETHINK_ARR_LIMIT', 100000))

rethink_tables = [
    ('sent_mail', 'auth', ['status_code', 'mail_from', 'mail_to', 'mail_to_alias', 'timestamp', 'first_attempt', 'last_attempt', 'host']),
]

# add ldap vars from env
ldap_connect = env('LDAP_CONNECT','')
ldap_version = int(env('LDAP_VERSION',3))
ldap_bind_dn = env('LDAP_BIND_DN', '')
ldap_bind_dn_pwd = env('LDAP_BIND_DN_PWD', '')
ldap_searchbase = env('LDAP_SEARCHBASE' ,'')
ldap_searchfilter = env('LDAP_SEARCHFILTER', '(%s=%s)')
ldap_username_attr = env('LDAP_USERNAME_ATTR', '')
ldap_username_domain_part = env('LDAP_USERNAME_DOMAIN_PART', '')

# --- Web auth / session / secret key (2.0) ---------------------------------------------------
# SECRET_KEY values that must never be used: when SECRET_KEY is empty or one of these, a random
# key is generated once and persisted in ``<instance_path>/secret_key`` (see mlp/security.py).
insecure_secret_keys = ('', 'SetThis!InYourEnv', 'ChangeMe', 'changeme', 'secret')
instance_path = env('INSTANCE_PATH', path.join(path.dirname(path.dirname(path.abspath(__file__))), 'instance'))
session_cookie_secure = env_bool('SESSION_COOKIE_SECURE', False)
session_lifetime_hours = env_int('SESSION_LIFETIME_HOURS', 12)
# Login throttling (in memory, per worker): failures allowed per (IP, login) and per IP in the window.
login_max_failures = env_int('LOGIN_MAX_FAILURES', 5)
login_max_failures_ip = env_int('LOGIN_MAX_FAILURES_IP', 50)
login_throttle_window = env_int('LOGIN_THROTTLE_WINDOW', 900)
# Optional RethinkDB account (RethinkDB's default "admin" user has no password).
rethink_user = env('RETHINK_USER', '')
rethink_password = env('RETHINK_PASSWORD', '')
# Client-side timeout (seconds) of one API query; 0 disables it.
query_timeout = env_int('QUERY_TIMEOUT', 60)
# Network / operation timeout (seconds) for LDAP calls.
ldap_timeout = env_int('LDAP_TIMEOUT', 10)
# ----------------------------------------------------------------------------------------------

mail_domain = env('MAIL_DOMAIN', '')

mail_log_path = env('MAIL_LOG_PATH', '/var/log')
mail_log_filename = env('MAIL_LOG_FILENAME', 'mail.log')
mail_log_filenames = [f.strip() for f in mail_log_filename.split(',') if f.strip()]
"""
``MAIL_LOG_FILENAME`` may be a comma separated list of file names and/or glob patterns (``mail.log,mail.log.1``,
``hosts/*/mail.log``), relative to ``MAIL_LOG_PATH`` (absolute paths are used as they are). Matching files are
parsed oldest first (by modification time); ``.gz`` files are read transparently.
"""

mail_log = mail_log_path+'/'+mail_log_filename
"""Legacy: the single log file path (only meaningful when ``MAIL_LOG_FILENAME`` is one plain file name)"""

mail_host_name = env('MAIL_HOST_NAME', '')
"""Host name stored for lines without a syslog hostname field (e.g. a log written without a syslog header)"""

legacy_multiple_status = env_bool('LEGACY_MULTIPLE_STATUS', False)
"""If True, messages with several recipients get the 1.x catch-all status ``multiple`` instead of their worst delivery status"""

hidden_recipients = [p.strip().lower() for p in env_csv('HIDDEN_RECIPIENTS', []) if p.strip()]
"""
Recipients the server adds to (nearly) every message, e.g. an ``always_bcc`` archive copy: addresses or shell patterns
(``backup@archive.example.com``, ``*@archive.example.com``), case-insensitive. Their deliveries stay in ``recipients`` (flagged
``hidden``) but do not count for ``mail_to``, ``multiple``, the message status or the relay - unless a message has no
other recipient.
"""

import_sasl_failures = env_bool('IMPORT_SASL_FAILURES', True)
"""Import failed SASL logins of smtpd (no queue id) as ``reject`` records with the client and the SASL user name"""

import_oauth2_proxy = env_bool('IMPORT_OAUTH2_PROXY', True)
"""Read the logs of email-oauth2-proxy found among the mail logs (MTA=postfix): SMTP transactions sent through the proxy
and refused logins, see mlp.oauthproxy"""

oauth2_proxy_names = [
    (pattern.strip().lower(), name.strip())
    for pattern, sep, name in (e.partition('=') for e in env_csv('OAUTH2_PROXY_NAMES', []))
    if sep and pattern.strip() and name.strip()
]
"""
Service names of the proxies, by their syslog program name (the container's log tag): ``pattern=name`` entries, the
pattern a case-insensitive shell pattern, the first match wins, e.g. ``proxy-tenant-a-*=oauth-proxy-a``. A proxy without
a match is named by its program name (a trailing container id removed), a line without one ``oauth2-proxy``.
"""

import_exchange_online = env_bool('IMPORT_EXCHANGE_ONLINE', True)
"""Read the message trace of the Exchange Online tenants in ``EXCHANGE_ONLINE_CONFIG`` (see mlp.exchange_online).
``false`` turns it off at once (kill switch) without touching the tenants file."""
exchange_online_config = env('EXCHANGE_ONLINE_CONFIG', '/app/exchange-online/tenants.toml')
"""TOML file with the tenants (``[[tenant]]`` tables); no file = no Exchange Online import"""
exchange_online_state = env('EXCHANGE_ONLINE_STATE', '')
"""State file of the Exchange Online import (default ``<INSTANCE_PATH>/exchange_online_state.json``)"""
exchange_online_interval = env_int('EXCHANGE_ONLINE_INTERVAL', 5)
"""Minutes between two reads of the message trace (Microsoft allows 100 requests per 5 minutes per tenant)"""
exchange_online_overlap_minutes = env_int('EXCHANGE_ONLINE_OVERLAP_MINUTES', 60)
"""Each read goes back this far before the end of the previous one (statuses change, records arrive late)"""
exchange_online_initial_days = float(env('EXCHANGE_ONLINE_INITIAL_DAYS', '1') or 1)
"""How far back the first read of a tenant goes (days, at most 90)"""
exchange_online_max_details = env_int('EXCHANGE_ONLINE_MAX_DETAILS', 20)
"""Detail requests (processing events of one recipient) per tenant and run"""
exchange_online_max_headers = env_int('EXCHANGE_ONLINE_MAX_HEADERS', 20)
"""Header requests (a message's headers from a mailbox, tenants with ``headers = true``) per tenant and run"""
exchange_online_run_seconds = env_int('EXCHANGE_ONLINE_RUN_SECONDS', 120)
"""Time limit of one run for all tenants; the rest is read in the next run"""
exchange_online_revisit_minutes = env_int('EXCHANGE_ONLINE_REVISIT_MINUTES', 30)
"""Messages that are not final yet (pending, getting status, details missing) and older than the regular read are read
again at most this often, for two days"""
exchange_online_max_revisits = env_int('EXCHANGE_ONLINE_MAX_REVISITS', 20)
"""Narrow windows read again per tenant and run for such messages"""

resolve_client_names = env_bool('RESOLVE_CLIENT_NAMES', False)
"""Look up PTR names of clients logged as ``unknown`` (in ``RESOLVE_NETWORKS``) when importing; see :mod:`mlp.rdns`"""
resolve_networks = [n.strip() for n in env_csv('RESOLVE_NETWORKS', [
    '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '100.64.0.0/10', 'fc00::/7']) if n.strip()]
dns_servers = [s.strip() for s in env_csv('DNS_SERVERS', []) if s.strip()]
"""DNS servers for the PTR lookups (empty = the system resolver of the container / host)"""
dns_timeout = float(env('DNS_TIMEOUT', '2') or 2)
dns_cache_hours = max(1, env_int('DNS_CACHE_HOURS', 24))
dns_max_lookups = max(0, env_int('DNS_MAX_LOOKUPS', 200))
dns_lookup_budget = max(1.0, float(env('DNS_LOOKUP_BUDGET', '30') or 30))

decode_srs = env_bool('DECODE_SRS', True)
"""Show the original sender of SRS-rewritten envelope senders (``SRS0=...``) in ``mail_from``; the rewritten address is kept in ``srs_from``"""

merge_milter_handoff = env_bool('MERGE_MILTER_HANDOFF', True)
"""Merge a reception discarded by a milter (``milter-discard``) into the copy the milter injected again from the local
host (e.g. MailScanner in milter mode), see mlp.handoff"""

import_batch_size = max(1, env_int('IMPORT_BATCH_SIZE', 500))
"""Number of messages per RethinkDB ``insert(..., conflict='update')`` call when importing"""

parse_remember_position = env_bool('PARSE_REMEMBER_POSITION', False)
"""
Incremental import (postfix only): remember how far every log file was read and read only the new lines on the next
run; unfinished messages are carried over in :attr:`.parse_state_file`. See :mod:`mlp.incremental`.
"""
parse_state_file = path.abspath(env('PARSE_STATE_FILE', '') or path.join(instance_path, 'parse_state.json'))
"""JSON file with the read positions and the unfinished messages (``PARSE_REMEMBER_POSITION``)"""
parse_pending_days = env_int('PARSE_PENDING_DAYS', 7)
"""Unfinished messages whose last log line is older than this (days, relative to the newest line read) are forgotten"""

lock_file = path.abspath(env('LOCK_FILE', path.join(path.dirname(path.abspath(path.dirname(__file__))), 'processing.lock')))
"""Lock file created while the importer runs (the web UI reports \"processing\" while it exists)"""

#admin_pass = env('ADMIN_PASS', 'SetThis!InYourEnv')
secret_key = env('SECRET_KEY', 'SetThis!InYourEnv')

# add prefix var from env
path_prefix = env('PATH_PREFIX', '')

# add housekeeping_days var from env ('' / unset = disabled; values <= 0 are treated as disabled too)
housekeeping_days = env_int('HOUSEKEEPING_DAYS', '')

# add datetime_format var from env
datetime_format = env('DATETIME_FORMAT', 'HH:mm:ss, DD.MM.YYYY')

# add datetime_input_length var from env
datetime_input_length = env_int('DATETIME_INPUT_LENGTH', 20)

# MAIL_LOG_TIMESTAMP_CONVERT (1.x) stored the log line times as text in DATETIME_FORMAT (in UTC). It is ignored since
# 2.5.2: it made the import several hundred times slower, and the web UI formats every time itself in the chosen zone.
mail_log_timestamp_convert_requested = env_bool('MAIL_LOG_TIMESTAMP_CONVERT', False)
mail_log_timestamp_convert = False

# add gui_refresh_block var from env
gui_refresh_block = env_bool('GUI_REFRESH_BLOCK', True)

# add gui_max_log_period var from env
gui_max_log_period = env_int('GUI_MAX_LOG_PERIOD', 4320)

# add mta var from env
mta = env('MTA', '').strip().lower() or 'postfix'

# Columns the web UI must not offer (table, column chooser, export). Our column ids, plus upstream's names
# (mail_from, mail_to, id/queue_id, timestamp). Time and status always stay. Not an access control: the message
# details and the API still show every field.
_COLUMN_ALIASES = {'mail_from': 'from', 'sender': 'from', 'mail_to': 'to', 'recipient': 'to', 'recipients': 'to',
                   'id': 'queue_id', 'timestamp': 'time', 'sasl_username': 'sasl', 'status.message': 'status_message'}
exclude_gui_columns = []
for _c in env_csv('EXCLUDE_GUI_COLUMNS', []):
    _c = _COLUMN_ALIASES.get(_c.strip().lower(), _c.strip().lower())
    if _c and _c not in ('time', 'status') and _c not in exclude_gui_columns:
        exclude_gui_columns.append(_c)

# add exclude from top senders
exclude_from_top_senders = env('EXCLUDE_FROM_TOP_SENDERS', '')

# add exclude from top recipients
exclude_from_top_recipients = env('EXCLUDE_FROM_TOP_RECIPIENTS', '')

def detect_log_timezone(environ=None, timezone_file='/etc/timezone', localtime='/etc/localtime'):
    """
    Timezone of log timestamps that carry no offset (BSD syslog "Oct 26 06:28:47"): ``LOG_TIMEZONE``, else the
    machine's own zone - ``TZ``, ``/etc/timezone`` or the ``/etc/localtime`` link - else UTC. Mail servers log in
    their local time, so the host's zone is a better default than UTC; RFC 3339 timestamps carry their offset and are
    not affected.
    """
    get = (lambda k: (environ or {}).get(k, '')) if environ is not None else (lambda k: env(k, ''))
    candidates = [get('LOG_TIMEZONE'), get('TZ')]
    try:
        with open(timezone_file, encoding='utf-8') as fh:
            candidates.append(fh.read().strip())
    except OSError:
        pass
    try:
        target = path.realpath(localtime)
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


log_timezone = detect_log_timezone()
"""
If your mail.log isn't in UTC, set the LOG_TIMEZONE env var to a pytz compatible timezone
"""

ignore_domains = env_csv('IGNORE_DOMAINS', ['localhost', '127.0.0.1'])

default_limit = env_int('DEFAULT_LIMIT', 50)
max_limit = env_int('MAX_LIMIT', 1000)

AppError = namedtuple('AppError', 'code message status', defaults=['', 500])
_ERRORS: List[AppError] = [
    AppError('UNKNOWN_ERROR', "An unknown error has occurred. Please contact the administrator of this site.", 500),
    AppError('NOT_FOUND', "The requested resource or URL was not found. You may wish to check the URL for typos.", 404),
    AppError('METHOD_NOT_ALLOWED', "This API endpoint does not allow the requested HTTP method (GET/POST/PUT etc.)", 405),
]
ERRORS: Dict[str, AppError] = {err.code: err for err in _ERRORS}
DEFAULT_ERR: AppError = ERRORS['UNKNOWN_ERROR']

parser_regex_overrides = {
    f: env(f'PARSER_{f.upper()}_REGEX', '')
    for f in ('to', 'from', 'subject', 'size', 'client', 'relay', 'status', 'message_id')
}
"""
``PARSER_TO_REGEX``, ``PARSER_FROM_REGEX``, ``PARSER_SUBJECT_REGEX``, ``PARSER_SIZE_REGEX``, ``PARSER_CLIENT_REGEX``,
``PARSER_RELAY_REGEX``, ``PARSER_STATUS_REGEX``, ``PARSER_MESSAGE_ID_REGEX``: replace the built-in pattern of one field
for the configured MTA (empty = built-in). An override must compile and have as many capture groups as the pattern it
replaces, otherwise it is ignored with an error in the log. See :func:`mlp.parser.set_regex_overrides`.
"""
