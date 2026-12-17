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

from os import getenv as env, path as path
from dotenv import load_dotenv
from privex.helpers import env_bool

from mlp import settings_registry as _reg
from mlp.settings_registry import detect_log_timezone  # noqa: F401  (public, used by tests and older code)

load_dotenv()

# Every setting is described in mlp/settings_registry.py (type, default, group, whether the administration panel may
# change it). The values below are the env value or the default; values stored in the panel are applied on top by
# mlp.config_store (web app: within seconds; import: at the start of every run) through ``apply_value``. Read them as
# ``settings.<name>`` at the time of use, never copy them at import time.
_v = _reg.initial

# --- bootstrap (env only: needed before the database can be read, or deployment layout) ----------------------------
DEBUG = _v('DEBUG')

vue_debug = env_bool('VUE_DEBUG', False)
"""Legacy (1.x Vue UI), unused"""

rethink_host = env('RETHINK_HOST', 'localhost')
rethink_port = _v('RETHINK_PORT')
rethink_db = env('RETHINK_DB', 'maildata')
# Optional RethinkDB account (RethinkDB's default "admin" user has no password).
rethink_user = env('RETHINK_USER', '')
rethink_password = env('RETHINK_PASSWORD', '')

rethink_tables = [
    ('sent_mail', 'auth', ['status_code', 'mail_from', 'mail_to', 'mail_to_alias', 'timestamp', 'first_attempt', 'last_attempt', 'host']),
]

# SECRET_KEY values that must never be used: when SECRET_KEY is empty or one of these, a random
# key is generated once and persisted in ``<instance_path>/secret_key`` (see mlp/security.py).
insecure_secret_keys = ('', 'SetThis!InYourEnv', 'ChangeMe', 'changeme', 'secret')
instance_path = env('INSTANCE_PATH', '') or path.join(path.dirname(path.dirname(path.abspath(__file__))), 'instance')
secret_key = env('SECRET_KEY', 'SetThis!InYourEnv')
path_prefix = env('PATH_PREFIX', '')

mail_log_path = env('MAIL_LOG_PATH', '/var/log')

lock_file = path.abspath(env('LOCK_FILE', '') or path.join(path.dirname(path.abspath(path.dirname(__file__))), 'processing.lock'))
"""Lock file created while the importer runs (the web UI reports \"processing\" while it exists)"""

parse_state_file = path.abspath(env('PARSE_STATE_FILE', '') or path.join(instance_path, 'parse_state.json'))
"""JSON file with the read positions and the unfinished messages (``PARSE_REMEMBER_POSITION``)"""

exchange_online_config = env('EXCHANGE_ONLINE_CONFIG', '/app/exchange-online/tenants.toml')
"""Legacy TOML file with tenants (``[[tenant]]`` tables, optional): the tenants are managed in the administration panel
(mlp.exo_tenants); a name in both places is taken from the panel"""
exchange_online_state = env('EXCHANGE_ONLINE_STATE', '')
"""State file of the Exchange Online import (default ``<INSTANCE_PATH>/exchange_online_state.json``)"""

# --- web UI ---------------------------------------------------------------------------------------------------------
mail_domain = _v('MAIL_DOMAIN')
datetime_format = _v('DATETIME_FORMAT')
gui_max_log_period = _v('GUI_MAX_LOG_PERIOD')
gui_refresh_block = _v('GUI_REFRESH_BLOCK')
default_limit = _v('DEFAULT_LIMIT')
max_limit = _v('MAX_LIMIT')
exclude_gui_columns = _v('EXCLUDE_GUI_COLUMNS')
"""Columns the web UI must not offer (table, column chooser, export); not an access control"""
exclude_from_top_senders = _v('EXCLUDE_FROM_TOP_SENDERS')
"""Comma separated addresses (text, as in 2.7)"""
exclude_from_top_recipients = _v('EXCLUDE_FROM_TOP_RECIPIENTS')
query_timeout = _v('QUERY_TIMEOUT')
"""Client-side timeout (seconds) of one API query; 0 disables it."""
rethink_arr_limit = _v('RETHINK_ARR_LIMIT')
flows_max_days = _v('FLOWS_MAX_DAYS')
"""Flows view: the longest time window read (days)"""
flows_max_docs = _v('FLOWS_MAX_DOCS')
"""Flows view: documents read at most (newest first)"""

# --- access (2.8) ---------------------------------------------------------------------------------------------------
admin_only_servers = _v('ADMIN_ONLY_SERVERS')
default_server_access = _v('DEFAULT_SERVER_ACCESS')

# --- REST API and MCP (2.10) ---------------------------------------------------------------------------------------
api_enabled = _v('API_ENABLED')
mcp_enabled = _v('MCP_ENABLED')
api_operators_may_create_tokens = _v('API_OPERATORS_MAY_CREATE_TOKENS')
api_token_max_days = _v('API_TOKEN_MAX_DAYS')
api_rate_limit = _v('API_RATE_LIMIT')
mcp_include_log_lines = _v('MCP_INCLUDE_LOG_LINES')
mcp_allowed_origins = _v('MCP_ALLOWED_ORIGINS')
"""Lower case, without a trailing slash"""

# --- sessions -------------------------------------------------------------------------------------------------------
session_cookie_secure = _v('SESSION_COOKIE_SECURE')
session_lifetime_hours = _v('SESSION_LIFETIME_HOURS')
# Login throttling (in memory, per worker): failures allowed per (IP, login) and per IP in the window.
login_max_failures = _v('LOGIN_MAX_FAILURES')
login_max_failures_ip = _v('LOGIN_MAX_FAILURES_IP')
login_throttle_window = _v('LOGIN_THROTTLE_WINDOW')
role_recheck_minutes = _v('ROLE_RECHECK_MINUTES')
auth_mode = _v('AUTH_MODE')
"""auto | local | ldap | entra (see mlp.auth.auth_mode)"""
trusted_proxies = _v('TRUSTED_PROXIES')

# --- LDAP -----------------------------------------------------------------------------------------------------------
ldap_connect = _v('LDAP_CONNECT')
ldap_version = _v('LDAP_VERSION')
ldap_bind_dn = _v('LDAP_BIND_DN')
ldap_bind_dn_pwd = _v('LDAP_BIND_DN_PWD')
ldap_searchbase = _v('LDAP_SEARCHBASE')
ldap_searchfilter = _v('LDAP_SEARCHFILTER')
ldap_username_attr = _v('LDAP_USERNAME_ATTR')
ldap_username_domain_part = _v('LDAP_USERNAME_DOMAIN_PART')
ldap_timeout = _v('LDAP_TIMEOUT')
"""Network / operation timeout (seconds) for LDAP calls."""
ldap_admin_group = _v('LDAP_ADMIN_GROUP')
ldap_operator_group = _v('LDAP_OPERATOR_GROUP')
ldap_group_membership = _v('LDAP_GROUP_MEMBERSHIP')
ldap_group_searchbase = _v('LDAP_GROUP_SEARCHBASE')
ldap_default_role = _v('LDAP_DEFAULT_ROLE')

# --- Microsoft Entra ID sign-in (2.11) ------------------------------------------------------------------------------
entra_tenant_id = _v('ENTRA_TENANT_ID')
entra_client_id = _v('ENTRA_CLIENT_ID')
entra_client_secret = _v('ENTRA_CLIENT_SECRET')
entra_redirect_uri = _v('ENTRA_REDIRECT_URI')
entra_admin_group = _v('ENTRA_ADMIN_GROUP')
entra_operator_group = _v('ENTRA_OPERATOR_GROUP')
entra_default_role = _v('ENTRA_DEFAULT_ROLE')

# --- import ---------------------------------------------------------------------------------------------------------
mta = _v('MTA')

mail_log_filename = _v('MAIL_LOG_FILENAME')


def _split_filenames(value: str) -> List[str]:
    return [f.strip() for f in (value or '').split(',') if f.strip()]


mail_log_filenames = _split_filenames(mail_log_filename)
"""
``MAIL_LOG_FILENAME`` may be a comma separated list of file names and/or glob patterns (``mail.log,mail.log.1``,
``hosts/*/mail.log``), relative to ``MAIL_LOG_PATH`` (absolute paths are used as they are). Matching files are
parsed oldest first (by modification time); ``.gz`` files are read transparently.
"""

mail_log = mail_log_path+'/'+mail_log_filename
"""Legacy: the single log file path (only meaningful when ``MAIL_LOG_FILENAME`` is one plain file name)"""

mail_host_name = _v('MAIL_HOST_NAME')
"""Host name stored for lines without a syslog hostname field (e.g. a log written without a syslog header)"""

log_timezone = _v('LOG_TIMEZONE')
"""Timezone of log times without an offset (``LOG_TIMEZONE``, else the machine's zone, else UTC)"""

datetime_input_length = _v('DATETIME_INPUT_LENGTH')
housekeeping_days = _v('HOUSEKEEPING_DAYS')
"""Days to keep (``None`` = keep everything)"""
import_batch_size = _v('IMPORT_BATCH_SIZE')
"""Number of messages per RethinkDB ``insert(..., conflict='update')`` call when importing"""
parse_remember_position = _v('PARSE_REMEMBER_POSITION')
"""
Incremental import (postfix only): remember how far every log file was read and read only the new lines on the next
run; unfinished messages are carried over in :attr:`.parse_state_file`. See :mod:`mlp.incremental`.
"""
parse_pending_days = _v('PARSE_PENDING_DAYS')
"""Unfinished messages whose last log line is older than this (days, relative to the newest line read) are forgotten"""

# MAIL_LOG_TIMESTAMP_CONVERT (1.x) stored the log line times as text in DATETIME_FORMAT (in UTC). It is ignored since
# 2.5.2: it made the import several hundred times slower, and the web UI formats every time itself in the chosen zone.
mail_log_timestamp_convert_requested = env_bool('MAIL_LOG_TIMESTAMP_CONVERT', False)
mail_log_timestamp_convert = False

# --- messages -------------------------------------------------------------------------------------------------------
legacy_multiple_status = _v('LEGACY_MULTIPLE_STATUS')
"""If True, messages with several recipients get the 1.x catch-all status ``multiple`` instead of their worst delivery status"""
hidden_recipients = _v('HIDDEN_RECIPIENTS')
"""
Recipients the server adds to (nearly) every message, e.g. an ``always_bcc`` archive copy: addresses or shell patterns
(``backup@archive.example.com``, ``*@archive.example.com``), case-insensitive. Their deliveries stay in ``recipients`` (flagged
``hidden``) but do not count for ``mail_to``, ``multiple``, the message status or the relay - unless a message has no
other recipient.
"""
ignore_domains = _v('IGNORE_DOMAINS')
decode_srs = _v('DECODE_SRS')
"""Show the original sender of SRS-rewritten envelope senders (``SRS0=...``) in ``mail_from``; the rewritten address is kept in ``srs_from``"""
import_sasl_failures = _v('IMPORT_SASL_FAILURES')
"""Import failed SASL logins of smtpd (no queue id) as ``reject`` records with the client and the SASL user name"""
merge_milter_handoff = _v('MERGE_MILTER_HANDOFF')
"""Merge a reception discarded by a milter (``milter-discard``) into the copy the milter injected again from the local
host (e.g. MailScanner in milter mode), see mlp.handoff"""

PARSER_REGEX_FIELDS = ('to', 'from', 'subject', 'size', 'client', 'relay', 'status', 'message_id')
parser_regex_overrides = {f: _v(f'PARSER_{f.upper()}_REGEX') for f in PARSER_REGEX_FIELDS}
"""
``PARSER_TO_REGEX``, ``PARSER_FROM_REGEX``, ``PARSER_SUBJECT_REGEX``, ``PARSER_SIZE_REGEX``, ``PARSER_CLIENT_REGEX``,
``PARSER_RELAY_REGEX``, ``PARSER_STATUS_REGEX``, ``PARSER_MESSAGE_ID_REGEX``: replace the built-in pattern of one field
for the configured MTA (empty = built-in). An override must compile and have as many capture groups as the pattern it
replaces, otherwise it is ignored with an error in the log. See :func:`mlp.parser.set_regex_overrides`.
"""

# --- email-oauth2-proxy ---------------------------------------------------------------------------------------------
import_oauth2_proxy = _v('IMPORT_OAUTH2_PROXY')
"""Read the logs of email-oauth2-proxy found among the mail logs (MTA=postfix): SMTP transactions sent through the proxy
and refused logins, see mlp.oauthproxy"""
oauth2_proxy_names = _v('OAUTH2_PROXY_NAMES')
"""
Service names of the proxies, by their syslog program name (the container's log tag): ``pattern=name`` entries, the
pattern a case-insensitive shell pattern, the first match wins, e.g. ``proxy-tenant-a-*=oauth-proxy-a``. A proxy without
a match is named by its program name (a trailing container id removed), a line without one ``oauth2-proxy``.
"""

# --- Exchange Online ------------------------------------------------------------------------------------------------
import_exchange_online = _v('IMPORT_EXCHANGE_ONLINE')
"""Read the message trace of the Exchange Online tenants in ``EXCHANGE_ONLINE_CONFIG`` (see mlp.exchange_online).
``false`` turns it off at once (kill switch) without touching the tenants file."""
exchange_online_interval = _v('EXCHANGE_ONLINE_INTERVAL')
"""Minutes between two reads of the message trace (Microsoft allows 100 requests per 5 minutes per tenant)"""
exchange_online_overlap_minutes = _v('EXCHANGE_ONLINE_OVERLAP_MINUTES')
"""Each read goes back this far before the end of the previous one (statuses change, records arrive late)"""
exchange_online_initial_days = _v('EXCHANGE_ONLINE_INITIAL_DAYS')
"""How far back the first read of a tenant goes (days, at most 90)"""
exchange_online_max_details = _v('EXCHANGE_ONLINE_MAX_DETAILS')
exchange_online_max_headers = _v('EXCHANGE_ONLINE_MAX_HEADERS')
"""Detail requests (processing events of one recipient) per tenant and run"""
exchange_online_run_seconds = _v('EXCHANGE_ONLINE_RUN_SECONDS')
"""Time limit of one run for all tenants; the rest is read in the next run"""
exchange_online_revisit_minutes = _v('EXCHANGE_ONLINE_REVISIT_MINUTES')
"""Messages that are not final yet (pending, getting status, details missing) and older than the regular read are read
again at most this often, for two days"""
exchange_online_max_revisits = _v('EXCHANGE_ONLINE_MAX_REVISITS')
"""Narrow windows read again per tenant and run for such messages"""

# --- reverse DNS ----------------------------------------------------------------------------------------------------
resolve_client_names = _v('RESOLVE_CLIENT_NAMES')
"""Look up PTR names of clients logged as ``unknown`` (in ``RESOLVE_NETWORKS``) when importing; see :mod:`mlp.rdns`"""
resolve_networks = _v('RESOLVE_NETWORKS')
dns_servers = _v('DNS_SERVERS')
"""DNS servers for the PTR lookups (empty = the system resolver of the container / host)"""
dns_timeout = _v('DNS_TIMEOUT')
dns_cache_hours = _v('DNS_CACHE_HOURS')
dns_max_lookups = _v('DNS_MAX_LOOKUPS')
dns_lookup_budget = _v('DNS_LOOKUP_BUDGET')


def apply_value(key: str, typed) -> None:
    """
    Install the typed value of an editable setting (see :mod:`mlp.settings_registry`) as the module attribute(s);
    used by :mod:`mlp.config_store` for panel values and for going back to env / default.
    """
    s = _reg.BY_KEY[key]
    g = globals()
    if s.bootstrap:
        raise ValueError(f'{key} can only be set in the environment')
    if key.startswith('PARSER_') and key.endswith('_REGEX'):
        parser_regex_overrides[key[len('PARSER_'):-len('_REGEX')].lower()] = typed or ''
        return
    g[s.attr] = s.to_attr(typed)
    if key == 'MAIL_LOG_FILENAME':
        g['mail_log_filenames'] = _split_filenames(g['mail_log_filename'])
        g['mail_log'] = mail_log_path + '/' + g['mail_log_filename']


AppError = namedtuple('AppError', 'code message status', defaults=['', 500])
_ERRORS: List[AppError] = [
    AppError('UNKNOWN_ERROR', "An unknown error has occurred. Please contact the administrator of this site.", 500),
    AppError('NOT_FOUND', "The requested resource or URL was not found. You may wish to check the URL for typos.", 404),
    AppError('METHOD_NOT_ALLOWED', "This API endpoint does not allow the requested HTTP method (GET/POST/PUT etc.)", 405),
]
ERRORS: Dict[str, AppError] = {err.code: err for err in _ERRORS}
DEFAULT_ERR: AppError = ERRORS['UNKNOWN_ERROR']
