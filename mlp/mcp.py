"""
MCP server ``/mcp`` (2.10): read-only tools over the parsed mail logs for AI agents. Hand-written Streamable HTTP
transport (JSON answers, no SSE, stateless), protocol 2026-07-28 plus the legacy 2025-11-25 / 2025-06-18 / 2025-03-26
(``initialize``). API tokens with the ``mcp`` scope only. See docs/DESIGN-v2.md, "REST API and MCP".

The tools call the operations of :mod:`mlp.api_v1`, so the REST API and MCP share filters, access rules and caps.
"""
import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from quart import Blueprint, Response, g, request
from rethinkdb.errors import ReqlResourceLimitError
from werkzeug.datastructures import MultiDict

from mlp import api, api_v1, config_store, settings, stats
from mlp.queries import BOOL_FIELDS, DATE_FIELDS, DATE_OPS, NO_SERVERS, ORDER_FIELDS, TEXT_FIELDS, FilterError, \
    set_host_scope, split_key

log = logging.getLogger(__name__)

bp = Blueprint('mlp_mcp', __name__)

MODERN = '2026-07-28'
LEGACY = ('2025-11-25', '2025-06-18', '2025-03-26')
SUPPORTED = (MODERN,) + LEGACY
LEGACY_DEFAULT = '2025-03-26'
"""Version of a legacy request without ``MCP-Protocol-Version`` (2025-11-25 transports)"""
META_VERSION = 'io.modelcontextprotocol/protocolVersion'
META_CAPS = 'io.modelcontextprotocol/clientCapabilities'
META_SERVER = 'io.modelcontextprotocol/serverInfo'
LIST_TTL_MS = 300000

MAX_MESSAGES = 50
MAX_LINES = 200
MAX_GROUPS = 100
MAX_TEXT = 24000
NARROW = ('The answer was cut. Narrow the query: a shorter time window (since/until), more filters '
          '(host__eq, mail_from, mail_to, status.code__eq) or a smaller limit.')

INSTRUCTIONS = (
    'MTA Log Parser holds parsed mail server logs (Postfix and others), email-oauth2-proxy logs and Exchange Online '
    'message traces. One entry = one message as one log source ("host": a mail server, a proxy or a tenant) saw it; '
    'the same mail on several sources shares its Message-ID and forms a "thread" (get_message_route). Status codes: '
    'sent, deferred (temporary failure, retried), bounced (permanent failure), reject (refused at SMTP time), '
    'quarantined, multiple (legacy), unknown. Message status = the worst recipient delivery; recipients[] hold each '
    'delivery with relay, DSN and the server answer. Filters (object "filters") use the web UI syntax: '
    '{"mail_to": "example.com"} contains, {"mail_from__not": "noreply"} does not contain, {"status.code__eq": '
    '"deferred,bounced"} exact (comma = OR for status.code and host), {"relay.host__eq": "mx.example.net"}. Time: '
    '"since"/"until" take ISO 8601 or a relative age like "2h", "3d"; without them the last GUI_MAX_LOG_PERIOD minutes '
    'apply (see whoami). Start with whoami and list_servers; keep windows small on busy servers. Everything is '
    'read-only; you only see the servers your token allows.')


# --- arguments --------------------------------------------------------------------------------------------------------

class ToolError(ValueError):
    """Bad tool arguments or nothing found: returned as a tool result with ``isError``."""


_REL = re.compile(r'^\s*(\d{1,6})\s*(m|min|h|d|w)\s*$', re.IGNORECASE)
_UNITS = {'m': 60, 'min': 60, 'h': 3600, 'd': 86400, 'w': 604800}


def _time(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ToolError(f'{name}: ISO 8601 (2026-10-26T06:00:00Z) or a relative age such as "2h", "3d"')
    m = _REL.match(value)
    if m:
        secs = int(m.group(1)) * _UNITS[m.group(2).lower()]
        return (datetime.now(timezone.utc) - timedelta(seconds=secs)).isoformat()
    return value.strip()


FILTER_KEYS_HELP = ('Allowed fields: ' + ', '.join(TEXT_FIELDS + BOOL_FIELDS) +
                    '; operators: <field> contains, <field>__not, <field>__eq; dates via since/until or '
                    'timestamp__gt / timestamp__lt; unique=true = one entry per mail.')


def build_args(a: dict, extra: Optional[Dict[str, Any]] = None) -> MultiDict:
    """Query parameters of an operation from tool arguments ``filters``, ``since``, ``until`` (+ ``extra``)."""
    out = MultiDict()
    filters = a.get('filters') or {}
    if not isinstance(filters, dict):
        raise ToolError('filters must be an object such as {"mail_to": "example.com"}')
    for k, v in filters.items():
        fname, op = split_key(str(k))
        ok = (fname in TEXT_FIELDS and op in ('', 'not', 'eq')) or (fname in DATE_FIELDS and op in DATE_OPS) \
            or (fname in BOOL_FIELDS and op in ('', 'eq')) or k == 'unique'
        if not ok:
            raise ToolError(f'Unknown filter {k!r}. {FILTER_KEYS_HELP}')
        for x in (v if isinstance(v, list) else [v]):
            if isinstance(x, bool):
                x = 'true' if x else 'false'
            if not isinstance(x, (str, int, float)):
                raise ToolError(f'filter {k!r}: values must be text (or a list of texts)')
            out.add(k, str(x))
    if a.get('since') is not None:
        out.add('timestamp__gt', _time(a['since'], 'since'))
    if a.get('until') is not None:
        out.add('timestamp__lt', _time(a['until'], 'until'))
    for k, v in (extra or {}).items():
        if v is not None:
            out[k] = str(v)
    return out


def _int_arg(a: dict, name: str, default: int, lo: int, hi: int) -> int:
    v = a.get(name, default)
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, (int, float)) or int(v) != v:
        raise ToolError(f'{name} must be a whole number from {lo} to {hi}')
    return max(lo, min(int(v), hi))


def _enum(a: dict, name: str, choices, default):
    v = a.get(name, default)
    if v not in choices:
        raise ToolError(f'{name} must be one of: {", ".join(choices)}')
    return v


# --- compact renderings ---------------------------------------------------------------------------------------------

def _hp(x) -> str:
    if not isinstance(x, dict):
        return str(x or '')
    host, ip, port = x.get('host') or '', x.get('ip') or '', x.get('port')
    return f'{host}[{ip}]' + (f':{port}' if port not in (None, '') else '') if ip else str(host)


def _cut(s: Any, n: int = 160) -> str:
    s = '' if s is None else str(s)
    return s if len(s) <= n else s[:n - 1] + '…'


def _iso(t) -> Optional[str]:
    if isinstance(t, datetime):
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return t.astimezone(timezone.utc).isoformat()
    return t


def compact(doc: dict) -> dict:
    """The fields an agent needs from one entry."""
    rcpts = doc.get('recipients') if isinstance(doc.get('recipients'), list) else []
    status = doc.get('status') or {}
    out = {
        'id': doc.get('id'), 'time': _iso(doc.get('timestamp')), 'host': doc.get('host') or '',
        'service': doc.get('service') or '', 'from': doc.get('mail_from') or '',
        'to': [r.get('to') for r in rcpts[:20] if isinstance(r, dict)] if rcpts else doc.get('mail_to') or '',
        'subject': _cut(doc.get('subject'), 200), 'status': status.get('code') or '',
        'status_message': _cut(status.get('message'), 300), 'relay': _hp(doc.get('relay')),
        'client': _hp(doc.get('client')), 'message_id': doc.get('message_id') or '',
    }
    if doc.get('sasl_username'):
        out['sasl_username'] = doc['sasl_username']
    if doc.get('dsn'):
        out['dsn'] = doc['dsn']
    if (doc.get('thread_size') or 1) > 1:
        out['thread_size'] = doc['thread_size']
    if rcpts:
        out['recipients'] = [{'to': r.get('to'), 'status': (r.get('status') or {}).get('code'),
                              'message': _cut((r.get('status') or {}).get('message'), 200),
                              'relay': _hp(r.get('relay')), 'dsn': r.get('dsn')}
                             for r in rcpts[:20] if isinstance(r, dict)]
        if len(rcpts) > 20:
            out['recipients_total'] = len(rcpts)
    return out


def _line(m: dict) -> str:
    to = ', '.join(x for x in m['to'] if x) if isinstance(m['to'], list) else m['to']
    return (f"- {m['time']} {m['host']}/{m['service'] or '-'} id={m['id']} {m['status'].upper()} "
            f"from=<{m['from']}> to=<{_cut(to, 200)}> subject={json.dumps(m['subject'], ensure_ascii=False)} "
            f"relay={m['relay'] or '-'} client={m['client'] or '-'}"
            + (f" msgid={m['message_id']}" if m['message_id'] else '')
            + (f" ({m['status_message']})" if m['status_message'] else ''))


def _window_text(w: Optional[dict]) -> str:
    if not w:
        return ''
    note = ' (default window)' if w.get('defaulted') else ''
    return f"Window {w.get('from') or 'start'} .. {w.get('to') or 'now'}{note}."


# --- tools -----------------------------------------------------------------------------------------------------------

FILTERS_SCHEMA = {
    'type': 'object',
    'description': 'Filters in the web UI syntax, AND-ed. Keys: <field> (contains), <field>__not, <field>__eq (exact; '
                   'comma = OR for status.code and host). Examples: {"mail_to": "example.com"}, '
                   '{"status.code__eq": "deferred,bounced", "host__eq": "mx08"}, {"client.ip__eq": "192.0.2.7"}, '
                   '{"relay.host": "outlook"}, {"log_lines": "TLS"} (needs a window). ' + FILTER_KEYS_HELP,
    'additionalProperties': {'anyOf': [{'type': 'string'}, {'type': 'array', 'items': {'type': 'string'}},
                                       {'type': 'boolean'}]},
}
TIME = {
    'since': {'type': 'string', 'description': 'Start: ISO 8601 or an age such as "30m", "6h", "2d". Default: the last '
                                               'GUI_MAX_LOG_PERIOD minutes.'},
    'until': {'type': 'string', 'description': 'End: ISO 8601 or an age such as "1h" (default now).'},
}
ID = {'id': {'type': 'string', 'description': 'Entry id from search results, e.g. "mx08:25CF61E7BCF".'}}


def _obj(props: dict, required: Tuple[str, ...] = ()) -> dict:
    out = {'type': 'object', 'properties': props, 'additionalProperties': False}
    if required:
        out['required'] = list(required)
    return out


async def t_whoami(a: dict, principal) -> Tuple[dict, str]:
    me = api_v1.op_me(principal)
    me['limits'] = {'default_window_minutes': max(int(settings.gui_max_log_period or 0), 1),
                    'max_messages': MAX_MESSAGES, 'log_lines': bool(settings.mcp_include_log_lines),
                    'flows_max_days': int(settings.flows_max_days)}
    servers = 'every server' if me['servers'] is None else (', '.join(me['servers']) or 'no server')
    text = (f"{me['login']} ({me['role']}, {me['auth_mode']}), token {me['token']['name']} "
            f"({me['token']['prefix']}…). Servers: {servers}. Default window: "
            f"{me['limits']['default_window_minutes']} minutes. Log lines: "
            f"{'available' if me['limits']['log_lines'] else 'disabled by the administrator'}.")
    return me, text


async def t_list_servers(a: dict, principal) -> Tuple[dict, str]:
    res = await api_v1.op_servers()
    lines = [f"- {x['host'] or '(no host: legacy entries)'}: {', '.join(x['services']) or '-'}" for x in res['items']]
    return res, f"{len(res['items'])} server(s) (host: services):\n" + '\n'.join(lines)


async def t_search_messages(a: dict, principal) -> Tuple[dict, str]:
    limit = _int_arg(a, 'limit', 20, 1, MAX_MESSAGES)
    args = build_args(a, {'limit': limit, 'page': _int_arg(a, 'page', 1, 1, 100000),
                          'order': _enum(a, 'order', ORDER_FIELDS, 'last_attempt'),
                          'order_dir': _enum(a, 'order_dir', ('asc', 'desc'), 'desc')})
    res = await api_v1.op_messages(args)
    items = [compact(d) for d in res['items']]
    out = {'items': items, 'page': res['page'], 'total': res['total'], 'total_pages': res['total_pages'],
           'window': res['window']}
    head = f"{res['total']} match(es), page {res['page']}/{res['total_pages']}. {_window_text(res['window'])}"
    return out, head + '\n' + '\n'.join(_line(m) for m in items)


async def t_get_message(a: dict, principal) -> Tuple[dict, str]:
    if not isinstance(a.get('id'), str) or not a['id']:
        raise ToolError('id is required (an entry id from search_messages)')
    try:
        doc = await api_v1.op_message(None, a['id'])
    except api_v1.NotFound:
        raise ToolError(f'No entry with id {a["id"]!r} (or it is on a server you may not see).')
    out = compact(doc)
    for k in ('first_attempt', 'last_attempt'):
        out[k] = _iso(doc.get(k))
    for k in ('size', 'delay', 'nrcpt', 'srs_from', 'sasl_method', 'tls', 'dkim', 'auth', 'queue_id', 'handoff_queue_id'):
        if doc.get(k) not in (None, '', [], {}):
            out[k] = doc[k]
    want = a.get('include_lines', True) is not False
    lines = doc.get('lines') if isinstance(doc.get('lines'), list) else []
    text_lines = []
    if not settings.mcp_include_log_lines:
        out['lines_omitted'] = 'disabled by the administrator (MCP_INCLUDE_LOG_LINES)'
    elif want:
        n = _int_arg(a, 'max_lines', 100, 1, MAX_LINES)
        out['lines'] = [{'time': _iso(x.get('timestamp')), 'message': _cut(x.get('message'), 1000)}
                        for x in lines[:n] if isinstance(x, dict)]
        if len(lines) > n:
            out['lines_total'] = len(lines)
        text_lines = [f"  {x['time']} {x['message']}" for x in out['lines']]
    text = _line(out)
    if out.get('recipients'):
        text += '\nRecipients:\n' + '\n'.join(
            f"  - {r['to']}: {r['status']} {r['dsn'] or ''} via {r['relay'] or '-'} {r['message'] or ''}".rstrip()
            for r in out['recipients'])
    if text_lines:
        text += '\nLog lines:\n' + '\n'.join(text_lines)
    elif 'lines_omitted' in out:
        text += '\nLog lines: ' + out['lines_omitted']
    return out, text


async def t_get_message_route(a: dict, principal) -> Tuple[dict, str]:
    if not isinstance(a.get('id'), str) or not a['id']:
        raise ToolError('id is required (an entry id from search_messages)')
    try:
        res = await api_v1.op_thread(None, a['id'])
    except api_v1.NotFound:
        raise ToolError(f'No entry with id {a["id"]!r} (or it is on a server you may not see).')
    items = [compact(d) for d in res['items']]
    out = {'items': items, 'total': res['total']}
    text = f"{res['total']} entr{'y' if res['total'] == 1 else 'ies'} of this mail in time order:\n" + \
        '\n'.join(_line(m) for m in items)
    return out, text


async def t_delivery_problems(a: dict, principal) -> Tuple[dict, str]:
    statuses = a.get('statuses') or ['deferred', 'bounced']
    if not isinstance(statuses, list) or not all(isinstance(x, str) for x in statuses):
        raise ToolError('statuses must be a list such as ["deferred", "bounced"]')
    args = build_args(a, {'group_by': _enum(a, 'group_by', stats.PROBLEM_GROUPS, 'relay'),
                          'statuses': ','.join(statuses), 'limit': _int_arg(a, 'limit', 20, 1, MAX_GROUPS)})
    res = await api_v1.op_delivery_problems(args)
    lines = [f"- {x['key'] or '(empty)'}: {x['count']} ({', '.join(f'{k} {v}' for k, v in x['statuses'].items())}) "
             f"e.g. id={x['example_id']}" for x in res['items']]
    return res, (f"Failed/delayed deliveries by {args['group_by']}. {_window_text(res['window'])}\n" +
                 ('\n'.join(lines) or 'None.'))


async def t_top_talkers(a: dict, principal) -> Tuple[dict, str]:
    kind = _enum(a, 'kind', ('senders', 'recipients', 'relays'), 'senders')
    fn = {'senders': api_v1.op_top_senders, 'recipients': api_v1.op_top_recipients, 'relays': api_v1.op_top_relays}[kind]
    res = await fn(build_args(a, {'limit': _int_arg(a, 'limit', 10, 1, MAX_GROUPS)}))
    lines = [f"- {x['value']}: {x['count']}" for x in res['items']]
    return {'kind': kind, **res}, f"Top {kind}. {_window_text(res['window'])}\n" + ('\n'.join(lines) or 'None.')


async def t_traffic_stats(a: dict, principal) -> Tuple[dict, str]:
    bucket = _enum(a, 'bucket', ('none', 'hour', 'day'), 'none')
    args = build_args(a)
    summary = await api_v1.op_summary(args)
    by_host = await api_v1.op_by_host(args)
    out = {'total': summary['total'], 'by_status': summary['by_status'], 'by_host': by_host['items'][:MAX_GROUPS],
           'window': summary['window']}
    text = [f"{summary['total']} entries. {_window_text(summary['window'])}",
            'By status: ' + (', '.join(f'{k} {v}' for k, v in summary['by_status'].items()) or '-'),
            'By server:'] + [f"- {h['host'] or '(none)'}: {h['count']} (sent {h['sent']}, deferred {h['deferred']}, "
                             f"bounced {h['bounced']}, reject {h['reject']})" for h in out['by_host']]
    if bucket != 'none':
        args['bucket'] = bucket
        if isinstance(a.get('tz'), str):
            args['tz'] = a['tz']
        tl = (await api_v1.op_timeline(args))['items']
        out['timeline'] = tl[-200:]
        text.append(f'Timeline per {bucket} (t: sent/deferred/bounced/reject/other):')
        text += [f"- {x['t']}: {x['sent']}/{x['deferred']}/{x['bounced']}/{x['reject']}/{x['other']}"
                 for x in out['timeline']]
    return out, '\n'.join(text)


async def t_spam_campaigns(a: dict, principal) -> Tuple[dict, str]:
    fields = a.get('group_by') or list(stats.CAMPAIGN_DEFAULT)
    if not isinstance(fields, list) or not all(isinstance(x, str) for x in fields):
        raise ToolError(f'group_by must be a list of {", ".join(stats.CAMPAIGN_FIELDS)}')
    args = build_args(a, {'group_by': ','.join(fields), 'min_count': _int_arg(a, 'min_count', 5, 1, 1000000),
                          'limit': _int_arg(a, 'limit', 20, 1, MAX_GROUPS)})
    res = await api_v1.op_campaigns(args)
    lines = []
    for x in res['items']:
        key = ' '.join(f'{f}={json.dumps(_cut(x[f], 120), ensure_ascii=False)}' for f in stats.CAMPAIGN_FIELDS if f in x)
        lines.append(f"- {x['count']} msg / {x['recipients']} rcpt {key} statuses="
                     f"{','.join(f'{k}:{v}' for k, v in x['statuses'].items())} {_iso(x['first'])}..{_iso(x['last'])} "
                     f"e.g. id={x['example_id']}")
    return res, (f"Groups of at least {args['min_count']} message(s) by {args['group_by']}. "
                 f"{_window_text(res['window'])}\n" + ('\n'.join(lines) or 'None.'))


async def t_mail_flows(a: dict, principal) -> Tuple[dict, str]:
    res = await api_v1.op_flows(build_args(a), 'token:' + principal.token['id'])
    nodes, edges = res.get('nodes') or [], res.get('edges') or []
    out = {k: v for k, v in res.items() if k not in ('nodes', 'edges', 'error')}
    out['nodes'], out['edges'] = nodes[:MAX_GROUPS], edges[:MAX_GROUPS * 2]
    text = [f"{res.get('docs', 0)} entries read{' (capped)' if res.get('capped') else ''}. {_window_text(res['window'])}",
            'Edges (from -> to: count):']
    for e in out['edges']:
        sts = ', '.join(f'{k} {v}' for k, v in (e.get('statuses') or {}).items())
        text.append(f"- {e.get('source')} -> {e.get('target')}: {e.get('count', 0)}" + (f' ({sts})' if sts else ''))
    return out, '\n'.join(text)


RO = {'readOnlyHint': True, 'idempotentHint': True, 'openWorldHint': False, 'destructiveHint': False}
LIMIT = {'type': 'integer', 'minimum': 1, 'maximum': MAX_GROUPS}

TOOLS: List[dict] = [
    {'name': 'whoami', 'title': 'Who am I', 'fn': t_whoami, 'input': _obj({}),
     'description': 'The token owner, role, the servers you may read and the limits (default time window, whether log '
                    'lines are available). Call it first.'},
    {'name': 'list_servers', 'title': 'Servers', 'fn': t_list_servers, 'input': _obj({}),
     'description': 'Log sources you may read (mail servers, email-oauth2-proxy instances, Exchange Online tenants) '
                    'with their services (smtpd, submission, pickup, ...). Use the names in host__eq filters.'},
    {'name': 'search_messages', 'title': 'Search messages', 'fn': t_search_messages,
     'input': _obj({'filters': FILTERS_SCHEMA, **TIME,
                    'order': {'type': 'string', 'enum': list(ORDER_FIELDS), 'default': 'last_attempt'},
                    'order_dir': {'type': 'string', 'enum': ['asc', 'desc'], 'default': 'desc'},
                    'limit': {'type': 'integer', 'minimum': 1, 'maximum': MAX_MESSAGES, 'default': 20},
                    'page': {'type': 'integer', 'minimum': 1, 'default': 1}}),
     'description': 'Find messages (entries) by filters and time window, newest first. Returns id, time, host, '
                    'status, sender, recipients, subject, relay, client and Message-ID per entry. Example: '
                    '{"filters": {"mail_to": "example.org", "status.code__eq": "deferred"}, "since": "6h"}.'},
    {'name': 'get_message', 'title': 'Message details', 'fn': t_get_message,
     'input': _obj({**ID, 'include_lines': {'type': 'boolean', 'default': True},
                    'max_lines': {'type': 'integer', 'minimum': 1, 'maximum': MAX_LINES, 'default': 100}}, ('id',)),
     'description': 'Everything about one entry: per-recipient delivery (relay, DSN, server answer), SASL user, '
                    'TLS, DKIM/SPF results and the raw log lines (unless the administrator disabled them).'},
    {'name': 'get_message_route', 'title': 'Route of a mail', 'fn': t_get_message_route, 'input': _obj(ID, ('id',)),
     'description': 'The same mail on every log source you may see (same Message-ID): e.g. client -> proxy -> '
                    'relay server -> mailbox server, in time order. Use it to follow routing and find where a mail '
                    'stopped.'},
    {'name': 'delivery_problems', 'title': 'Delivery problems', 'fn': t_delivery_problems,
     'input': _obj({**TIME, 'filters': FILTERS_SCHEMA,
                    'group_by': {'type': 'string', 'enum': list(stats.PROBLEM_GROUPS), 'default': 'relay'},
                    'statuses': {'type': 'array', 'items': {'type': 'string', 'enum': list(stats.PROBLEM_STATUSES)},
                                 'default': ['deferred', 'bounced']},
                    'limit': {**LIMIT, 'default': 20}}),
     'description': 'Deferred and bounced deliveries (per recipient) grouped by relay, DSN, server answer '
                    '(status_message), recipient or sender domain, or server, with counts and an example id. Good '
                    'first step for "mail to X does not arrive" or a growing queue. Example: {"group_by": '
                    '"recipient_domain", "since": "24h"}.'},
    {'name': 'top_talkers', 'title': 'Top senders, recipients, relays', 'fn': t_top_talkers,
     'input': _obj({'kind': {'type': 'string', 'enum': ['senders', 'recipients', 'relays'], 'default': 'senders'},
                    **TIME, 'filters': FILTERS_SCHEMA, 'limit': {**LIMIT, 'default': 10}}),
     'description': 'The busiest senders, recipients or next-hop relays in a window, optionally filtered (e.g. '
                    '{"kind": "senders", "filters": {"status.code__eq": "reject"}}).'},
    {'name': 'traffic_stats', 'title': 'Traffic statistics', 'fn': t_traffic_stats,
     'input': _obj({**TIME, 'filters': FILTERS_SCHEMA,
                    'bucket': {'type': 'string', 'enum': ['none', 'hour', 'day'], 'default': 'none'},
                    'tz': {'type': 'string', 'description': 'Offset of the buckets, e.g. +01:00'}}),
     'description': 'Counts by status and per server, optionally as a timeline per hour or day. Use it to spot '
                    'spikes (a campaign, a stuck queue) and compare servers.'},
    {'name': 'spam_campaigns', 'title': 'Possible spam campaigns', 'fn': t_spam_campaigns,
     'input': _obj({**TIME, 'filters': FILTERS_SCHEMA,
                    'group_by': {'type': 'array', 'items': {'type': 'string', 'enum': list(stats.CAMPAIGN_FIELDS)},
                                 'default': list(stats.CAMPAIGN_DEFAULT)},
                    'min_count': {'type': 'integer', 'minimum': 1, 'default': 5},
                    'limit': {**LIMIT, 'default': 20}}),
     'description': 'Messages grouped by sender, subject and client IP (choose with group_by) with message and '
                    'recipient counts, statuses and first/last time: candidates for spam, phishing or a compromised '
                    'account. Try group_by ["sender_domain", "subject"] for rotating senders, ["client_ip"] for one '
                    'source.'},
    {'name': 'mail_flows', 'title': 'Mail flows', 'fn': t_mail_flows,
     'input': _obj({**TIME, 'filters': FILTERS_SCHEMA}),
     'description': 'Log sources as nodes and the mail between them as edges (client -> proxy -> server -> tenant) '
                    'with counts and statuses. FLOWS_MAX_DAYS / FLOWS_MAX_DOCS cap the window.'},
]
TOOLS_BY_NAME = {t['name']: t for t in TOOLS}


def tool_list() -> List[dict]:
    return [{'name': t['name'], 'title': t['title'], 'description': t['description'], 'inputSchema': t['input'],
             'annotations': {'title': t['title'], **RO}} for t in TOOLS]


PROMPTS = [
    {'name': 'debug_delivery', 'title': 'Debug delivery to a domain',
     'description': 'Find out why mail to a domain is delayed or bounced.',
     'arguments': [{'name': 'domain', 'description': 'Recipient domain, e.g. example.org', 'required': True},
                   {'name': 'since', 'description': 'Window, e.g. 24h (default)', 'required': False}],
     'text': 'Mail to {domain} is reported as delayed or not arriving. Using the MTA Log Parser tools: (1) whoami and '
             'list_servers; (2) delivery_problems with {{"filters": {{"mail_to": "{domain}"}}, "since": "{since}", '
             '"group_by": "status_message"}} and again grouped by relay; (3) search_messages for a few failed ones and '
             'get_message / get_message_route on one or two to read the server answers and the route; (4) explain the '
             'cause (DNS, TLS, greylisting, blocklist, quota, wrong relay, ...), how many messages and recipients are '
             'affected since when, and what to check or change. Quote ids and server answers.'},
    {'name': 'investigate_spam', 'title': 'Investigate a possible spam campaign',
     'description': 'Look for outgoing or incoming spam, phishing or a compromised account.',
     'arguments': [{'name': 'since', 'description': 'Window, e.g. 6h (default 24h)', 'required': False}],
     'text': 'Check whether a spam or phishing campaign is going through our mail servers. Using the MTA Log Parser '
             'tools with "since": "{since}": (1) traffic_stats with bucket "hour" to find spikes; (2) spam_campaigns '
             'with the default grouping, then with group_by ["sender_domain", "subject"] and ["client_ip"]; (3) '
             'top_talkers for senders and for rejected mail (filters {{"status.code__eq": "reject"}}); (4) for '
             'suspicious groups look at sasl_username and client IPs with search_messages / get_message. Report: is it '
             'a campaign, incoming or outgoing, which account or IP, how many messages and recipients, since when, '
             'what was delivered, and recommended actions.'},
    {'name': 'explain_bounce', 'title': 'Explain why a message bounced',
     'description': 'Explain a bounced or rejected message in plain words.',
     'arguments': [{'name': 'message', 'description': 'Entry id, Message-ID or a sender/recipient address',
                    'required': True}],
     'text': 'Explain why this message bounced or was rejected: {message}. If it is not an entry id, find it with '
             'search_messages (filters message_id, mail_from or mail_to; widen "since" if needed). Then use '
             'get_message and get_message_route: which server refused it, at which hop, with which DSN and server '
             'answer, what that means, and what the sender or the administrator should do.'},
]


# --- JSON-RPC --------------------------------------------------------------------------------------------------------

class RpcError(Exception):
    def __init__(self, code: int, message: str, status: Optional[int] = None, data: Any = None):
        super().__init__(message)
        self.code, self.message, self.status, self.data = code, message, status, data


def _server_info() -> dict:
    return {'name': 'mta-log-parser', 'title': 'MTA Log Parser', 'version': api_v1._version(),
            'description': 'Read-only access to parsed mail logs: messages, routes, delivery problems, statistics.'}


CAPABILITIES = {'tools': {'listChanged': False}, 'prompts': {'listChanged': False}}


def _rpc(msg_id, result=None, error: Optional[RpcError] = None) -> dict:
    out = {'jsonrpc': '2.0', 'id': msg_id}
    if error is not None:
        out['error'] = {'code': error.code, 'message': error.message}
        if error.data is not None:
            out['error']['data'] = error.data
    else:
        out['result'] = result
    return out


def _json(body: dict, status: int = 200, headers: Optional[dict] = None) -> Response:
    resp = Response(json.dumps(body, ensure_ascii=False, default=_iso_default), status=status,
                    mimetype='application/json')
    for k, v in (headers or {}).items():
        resp.headers[k] = v
    return resp


def _iso_default(o):
    if isinstance(o, datetime):
        return _iso(o)
    return str(o)


async def _call_tool(params: dict, principal) -> dict:
    name = params.get('name')
    tool = TOOLS_BY_NAME.get(name) if isinstance(name, str) else None
    if tool is None:
        raise RpcError(-32602, f'Unknown tool: {name}')
    args = params.get('arguments')
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise RpcError(-32602, 'arguments must be an object')
    allowed = set(tool['input'].get('properties', {}))
    unknown = sorted(set(args) - allowed)
    try:
        if unknown:
            raise ToolError(f'Unknown argument(s): {", ".join(unknown)}. Allowed: {", ".join(sorted(allowed)) or "none"}')
        structured, text = await tool['fn'](args, principal)
    except (ToolError, FilterError) as e:
        return {'content': [{'type': 'text', 'text': f'Error: {getattr(e, "message", None) or e}'}], 'isError': True}
    except asyncio.TimeoutError:
        return {'content': [{'type': 'text', 'text': 'Error: the query took too long. ' + NARROW}], 'isError': True}
    except ReqlResourceLimitError:
        return {'content': [{'type': 'text', 'text': 'Error: the result is too large. ' + NARROW}], 'isError': True}
    structured = json.loads(json.dumps(structured, default=_iso_default))
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT] + '\n…\n' + NARROW
        structured['truncated'] = True
    elif isinstance(structured.get('total'), int) and isinstance(structured.get('items'), list) \
            and structured['total'] > len(structured['items']) and name == 'search_messages':
        text += f"\n({len(structured['items'])} of {structured['total']} shown: use page, or narrow the filters.)"
    log.info('MCP tool %s called with token %s of %s', name, principal.token.get('prefix'), principal.token.get('owner'))
    return {'content': [{'type': 'text', 'text': text}], 'structuredContent': structured, 'isError': False}


def _get_prompt(params: dict) -> dict:
    name = params.get('name')
    prompt = next((p for p in PROMPTS if p['name'] == name), None)
    if prompt is None:
        raise RpcError(-32602, f'Unknown prompt: {name}')
    args = params.get('arguments') or {}
    if not isinstance(args, dict):
        raise RpcError(-32602, 'arguments must be an object')
    values = {}
    for arg in prompt['arguments']:
        v = args.get(arg['name'])
        if v is None or (isinstance(v, str) and not v.strip()):
            if arg['required']:
                raise RpcError(-32602, f'Missing required argument: {arg["name"]}')
            v = '24h'
        values[arg['name']] = _cut(str(v).strip(), 200)
    return {'description': prompt['description'],
            'messages': [{'role': 'user', 'content': {'type': 'text', 'text': prompt['text'].format(**values)}}]}


def _prompt_list() -> List[dict]:
    return [{k: p[k] for k in ('name', 'title', 'description', 'arguments')} for p in PROMPTS]


async def _dispatch(method: str, params: dict, modern: bool, principal) -> dict:
    if method == 'initialize':
        requested = params.get('protocolVersion')
        version = requested if requested in LEGACY else LEGACY[0]
        return {'protocolVersion': version, 'capabilities': CAPABILITIES, 'serverInfo': _server_info(),
                'instructions': INSTRUCTIONS}
    if method == 'ping':
        return {}
    if method == 'server/discover':
        return {'supportedVersions': list(SUPPORTED), 'capabilities': CAPABILITIES, 'instructions': INSTRUCTIONS,
                'ttlMs': LIST_TTL_MS, 'cacheScope': 'private'}
    if method == 'tools/list':
        out = {'tools': tool_list()}
    elif method == 'prompts/list':
        out = {'prompts': _prompt_list()}
    elif method == 'tools/call':
        return await _call_tool(params, principal)
    elif method == 'prompts/get':
        return _get_prompt(params)
    else:
        raise RpcError(-32601, f'Method not found: {method}', status=404 if modern else 200)
    if modern:
        out.update(ttlMs=LIST_TTL_MS, cacheScope='private')
    return out


def _origin_ok() -> bool:
    origin = request.headers.get('Origin')
    if origin is None:
        return True          # not a browser (CLI agents, server-side clients)
    return origin.strip().lower().rstrip('/') in (settings.mcp_allowed_origins or [])


def _transport_error(code: int, message: str, status: int, msg_id=None, data=None) -> Response:
    return _json(_rpc(msg_id, error=RpcError(code, message, data=data)), status)


def _check_modern(msg: dict, method: str, params: dict, version: str) -> Optional[Response]:
    """Header and ``_meta`` rules of 2026-07-28; returns an error response or None."""
    msg_id = msg.get('id')
    if version not in (MODERN,):
        return _transport_error(-32022, 'Unsupported protocol version', 400, msg_id,
                                {'supported': list(SUPPORTED), 'requested': version})
    if request.headers.get('MCP-Protocol-Version') != version:
        return _transport_error(-32020, 'MCP-Protocol-Version header does not match the request', 400, msg_id)
    if request.headers.get('Mcp-Method') != method:
        return _transport_error(-32020, 'Mcp-Method header does not match the request', 400, msg_id)
    if method in ('tools/call', 'prompts/get') and request.headers.get('Mcp-Name') != params.get('name'):
        return _transport_error(-32020, 'Mcp-Name header does not match the request', 400, msg_id)
    if not isinstance(params['_meta'].get(META_CAPS), dict):
        return _transport_error(-32602, f'Missing _meta field {META_CAPS}', 400, msg_id)
    return None


@bp.route('/mcp', methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE'])
async def mcp_endpoint():
    set_host_scope(NO_SERVERS)         # fail closed until the token is resolved
    await config_store.refresh_quietly()
    if not settings.mcp_enabled:
        return api.error('NOT_FOUND', 'Unknown API endpoint.', 404)
    if request.method != 'POST':
        return _json({'jsonrpc': '2.0', 'id': None, 'error': {'code': -32000, 'message': 'Method not allowed: use POST'}},
                     405, {'Allow': 'POST'})
    if not _origin_ok():
        log.warning('MCP request from the origin %r refused', request.headers.get('Origin', '')[:200])
        return _transport_error(-32600, 'Origin not allowed', 403)
    principal, error = await api_v1.resolve_token('mcp')
    if error is not None:
        return error

    raw = await request.get_data(as_text=True)
    try:
        msg = json.loads(raw)
    except ValueError:
        return _transport_error(-32700, 'Parse error', 400)
    if isinstance(msg, list):
        return _transport_error(-32600, 'Batches are not supported: send one JSON-RPC message per request', 400)
    if not isinstance(msg, dict) or msg.get('jsonrpc') != '2.0':
        return _transport_error(-32600, 'Invalid Request', 400)
    if 'method' not in msg or 'id' not in msg:
        return Response('', status=202)        # a notification (e.g. notifications/initialized) or a response
    method, msg_id = msg.get('method'), msg.get('id')
    params = msg.get('params', {})
    if not isinstance(method, str) or not isinstance(params, dict) or isinstance(msg_id, bool) \
            or not isinstance(msg_id, (str, int)):
        return _transport_error(-32600, 'Invalid Request', 400, msg_id if isinstance(msg_id, (str, int)) else None)

    meta = params.get('_meta')
    modern_version = meta.get(META_VERSION) if isinstance(meta, dict) else None
    modern = method != 'initialize' and modern_version is not None
    if modern:
        bad = _check_modern(msg, method, params, modern_version)
        if bad is not None:
            return bad
    elif method != 'initialize':
        header = request.headers.get('MCP-Protocol-Version')
        if header == MODERN:
            return _transport_error(-32602, f'Missing _meta field {META_VERSION}', 400, msg_id)
        if header is not None and header not in LEGACY:
            return _transport_error(-32022, 'Unsupported protocol version', 400, msg_id,
                                    {'supported': list(SUPPORTED), 'requested': header})
    g.mcp_version = modern_version if modern else (request.headers.get('MCP-Protocol-Version') or LEGACY_DEFAULT)

    try:
        result = await _dispatch(method, params, modern, principal)
    except RpcError as e:
        status = e.status or (400 if modern else 200)
        return _json(_rpc(msg_id, error=e), status)
    except Exception:
        log.exception('MCP %s failed', method)
        return _json(_rpc(msg_id, error=RpcError(-32603, 'Internal error')), 500 if modern else 200)
    if modern:
        result = {'resultType': 'complete', **result,
                  '_meta': {**(result.get('_meta') or {}), META_SERVER: _server_info()}}
    return _json(_rpc(msg_id, result))
