"""
REST API ``/api/v1`` (2.10): read-only, API tokens only (``Authorization: Bearer mlp_…``), never the session cookie.
See docs/DESIGN-v2.md, "REST API and MCP".

:data:`ENDPOINTS` is the single source of truth: it registers the routes and generates ``openapi.json``. The
operations (``op_*``) take a ``MultiDict`` of query parameters and return plain JSON data; the MCP tools
(:mod:`mlp.mcp`) call the same operations.
"""
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from quart import Blueprint, current_app, g, jsonify, request
from werkzeug.datastructures import MultiDict

from mlp import api, config_store, flows, settings, stats, tokens
from mlp.security import client_ip
from mlp.queries import (BOOL_FIELDS, DATE_FIELDS, DATE_OPS, NO_SERVERS, ORDER_FIELDS, TEXT_FIELDS, FilterError,
                         Filters, parse_filters, set_host_scope, split_key)

log = logging.getLogger(__name__)

bp = Blueprint('mlp_api_v1', __name__)

BASE = '/api/v1'
REALM = 'Bearer realm="mlp"'
STATUS_CODES = ('sent', 'deferred', 'bounced', 'reject', 'quarantined', 'multiple', 'unknown')


class NotFound(Exception):
    def __init__(self, message: str = 'No message with this id.'):
        super().__init__(message)
        self.message = message


# --- time window ----------------------------------------------------------------------------------------------------

def with_window(args) -> Tuple[MultiDict, bool]:
    """
    ``args`` as a mutable copy; without any date filter a lower bound of ``GUI_MAX_LOG_PERIOD`` minutes before now is
    added (returns ``(args, defaulted)``).
    """
    a = MultiDict(args)
    has = any(split_key(k)[0] in DATE_FIELDS and split_key(k)[1] in DATE_OPS for k in a.keys())
    if has:
        return a, False
    minutes = max(int(settings.gui_max_log_period or 0), 1)
    a['timestamp__gt'] = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    return a, True


def window_of(flt: Filters, defaulted: bool) -> dict:
    name = 'timestamp' if 'timestamp' in flt.ranges else next(iter(flt.ranges), 'timestamp')
    lo, hi = flt.ranges.get(name, (None, None))
    return {'field': name, 'from': lo.isoformat() if lo else None, 'to': hi.isoformat() if hi else None,
            'defaulted': defaulted}


def _filters(args, ignore=()) -> Tuple[Filters, dict, MultiDict]:
    a, defaulted = with_window(args)
    flt = parse_filters(a, ignore=ignore)
    return flt, window_of(flt, defaulted), a


def _int(args, name: str, default: int, lo: int, hi: int) -> int:
    v = args.get(name)
    if v in (None, ''):
        return default
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise FilterError(f'{name} must be an integer.', 'INVALID_PARAMETER')
    return max(lo, min(n, hi))


def _list(args, name: str, default) -> List[str]:
    v = args.get(name)
    if v in (None, ''):
        return list(default)
    return [x.strip() for x in str(v).split(',') if x.strip()]


async def _table():
    from mlp.views import _emails_table
    return await _emails_table()


# --- operations (shared with MCP) -------------------------------------------------------------------------------------

def op_me(principal: 'tokens.Principal') -> dict:
    t = principal.token
    return {
        'login': principal.login, 'auth_mode': principal.mode, 'role': principal.role,
        'servers': principal.scope.hosts(),
        'token': {'id': t['id'], 'name': t.get('name'), 'prefix': t.get('prefix'), 'scopes': t.get('scopes'),
                  'servers': t.get('servers'), 'expires_at': t.get('expires_at')},
    }


async def op_servers(args=None) -> dict:
    from mlp.views import host_services
    hosts: Dict[str, set] = {}
    for h, s in await host_services():
        hosts.setdefault(h, set())
        if s:
            hosts[h].add(s)
    return {'items': [{'host': h, 'services': sorted(s)} for h, s in sorted(hosts.items())]}


async def op_facets(args=None) -> dict:
    from mlp.views import facets_data
    return await facets_data()


async def op_messages(args) -> dict:
    from mlp.views import list_page
    flt, window, a = _filters(args)
    res = await list_page(a, flt)
    return {'items': res['docs'], 'page': res['offset'] // res['limit'] + 1, 'limit': res['limit'],
            'total': res['count'], 'total_pages': res['total_pages'], 'window': window}


async def op_message(args, id: str) -> dict:
    from mlp.views import get_message
    doc = await get_message(id)
    if doc is None:
        raise NotFound()
    return doc


async def op_thread(args, id: str) -> dict:
    from mlp.views import thread_of
    res = await thread_of(id, include_self=True)
    if res is None:
        raise NotFound()
    rows, total = res
    return {'items': rows, 'total': total}


async def op_summary(args) -> dict:
    flt, window, _ = _filters(args)
    table, conn, indexes = await _table()
    return {**await stats.summary(table, conn, flt, indexes), 'window': window}


async def op_timeline(args) -> dict:
    flt, window, a = _filters(args, ignore=('bucket', 'tz'))
    table, conn, indexes = await _table()
    return {'items': await stats.timeline(table, conn, flt, indexes, a), 'window': window}


def _top(fn, value_key: str):
    async def op(args) -> dict:
        flt, window, a = _filters(args, ignore=('limit',))
        table, conn, indexes = await _table()
        rows = await fn(table, conn, flt, indexes, a)
        return {'items': [{'value': x[value_key], 'count': x['count']} for x in rows], 'window': window}
    return op


op_top_senders = _top(stats.top_senders, 'mail_from')
op_top_recipients = _top(stats.top_recipients, 'mail_to')
op_top_relays = _top(stats.top_relays, 'relay')


async def op_by_host(args) -> dict:
    flt, window, a = _filters(args)
    table, conn, indexes = await _table()
    return {'items': await stats.by_host(table, conn, flt, indexes, a), 'window': window}


async def op_delivery_problems(args) -> dict:
    flt, window, a = _filters(args, ignore=('group_by', 'statuses', 'limit'))
    table, conn, indexes = await _table()
    items = await stats.delivery_problems(table, conn, flt, indexes, str(a.get('group_by') or 'relay'),
                                          _list(a, 'statuses', ('deferred', 'bounced')), _int(a, 'limit', 20, 1, 100))
    return {'items': items, 'window': window}


async def op_campaigns(args) -> dict:
    flt, window, a = _filters(args, ignore=('group_by', 'min_count', 'limit'))
    table, conn, indexes = await _table()
    items = await stats.campaigns(table, conn, flt, indexes, _list(a, 'group_by', stats.CAMPAIGN_DEFAULT),
                                  _int(a, 'min_count', 5, 1, 1000000), _int(a, 'limit', 20, 1, 100))
    return {'items': items, 'window': window}


async def op_flows(args, cache_owner: str = '') -> dict:
    flt, window, a = _filters(args)
    table, conn, indexes = await _table()
    out = await flows.flows(table, conn, flt, indexes, flows.cache_key(cache_owner, a))
    return {**out, 'window': window}


# --- endpoint table / OpenAPI ----------------------------------------------------------------------------------------

@dataclass
class Param:
    name: str
    schema: dict
    description: str
    where: str = 'query'
    required: bool = False
    filter: bool = False
    example: Any = None

    def spec(self) -> dict:
        out = {'name': self.name, 'in': self.where, 'description': self.description, 'required': self.required
               or self.where == 'path', 'schema': self.schema}
        if self.example is not None:
            out['example'] = self.example
        if self.filter:
            out['x-mlp-filter'] = True
        return out


@dataclass
class Endpoint:
    path: str
    op_id: str
    tag: str
    summary: str
    description: str
    response: dict
    handler: Callable[..., Awaitable[dict]]
    params: List[Param] = field(default_factory=list)
    auth: bool = True

    @property
    def rule(self) -> str:
        """Werkzeug rule of :attr:`path` (``{id}`` -> ``<id>``)."""
        return BASE + self.path.replace('{', '<').replace('}', '>')


FILTER_HELP = {
    '': 'contains (case-insensitive)', 'not': 'does not contain', 'eq': 'exact match (case-insensitive)',
}


def filter_params() -> List[Param]:
    """Every filter of ``/api/emails`` (mlp.queries), documented one by one."""
    out = []
    for f in DATE_FIELDS:
        out.append(Param(f'{f}__gt', {'type': 'string', 'format': 'date-time'},
                         f'{f} at or after this time (ISO 8601). Without any date filter the last GUI_MAX_LOG_PERIOD '
                         f'minutes apply.', filter=True, example='2026-10-26T00:00:00Z' if f == 'timestamp' else None))
        out.append(Param(f'{f}__lt', {'type': 'string', 'format': 'date-time'}, f'{f} at or before this time (ISO 8601).',
                         filter=True))
    for f in TEXT_FIELDS:
        for op in ('', 'not', 'eq'):
            name = f if not op else f'{f}__{op}'
            desc = f'{f}: {FILTER_HELP[op]}.'
            if op == 'eq' and f in ('status.code', 'host'):
                desc += ' A comma-separated list means OR.'
            if f == 'log_lines':
                desc += ' Searches raw log lines; needs a time window.'
            out.append(Param(name, {'type': 'string'}, desc, filter=True))
    for f in BOOL_FIELDS:
        out.append(Param(f, {'type': 'boolean'}, 'More than one recipient.', filter=True))
    out.append(Param('unique', {'type': 'boolean'}, 'One entry per mail (the first entry of each thread).', filter=True))
    return out


WINDOW = {'type': 'object', 'description': 'The time window that applied.', 'properties': {
    'field': {'type': 'string'}, 'from': {'type': ['string', 'null'], 'format': 'date-time'},
    'to': {'type': ['string', 'null'], 'format': 'date-time'},
    'defaulted': {'type': 'boolean', 'description': 'No date filter was given: the last GUI_MAX_LOG_PERIOD minutes.'}}}


def _ref(name: str) -> dict:
    return {'$ref': f'#/components/schemas/{name}'}


def _items(item: dict, extra: Optional[dict] = None, window: bool = True) -> dict:
    props = {'items': {'type': 'array', 'items': item}, **(extra or {})}
    if window:
        props['window'] = _ref('Window')
    return {'type': 'object', 'properties': props, 'required': list(props)}


STATUS_PROPS = {c: {'type': 'integer'} for c in ('sent', 'deferred', 'bounced', 'reject')}
LIMIT_TOP = Param('limit', {'type': 'integer', 'minimum': 1, 'maximum': 100, 'default': 10}, 'Entries at most.')

ENDPOINTS: List[Endpoint] = [
    Endpoint('/openapi.json', 'openapi', 'meta', 'This OpenAPI document',
             'The OpenAPI 3.1 description of the REST API. No token is needed.', {'type': 'object'},
             handler=None, auth=False),  # type: ignore[arg-type]
    Endpoint('/me', 'me', 'meta', 'Who the token belongs to',
             'The owner of the token, the role and the servers it may read now (re-evaluated on every request).',
             _ref('Me'), handler=None),  # type: ignore[arg-type]
    Endpoint('/servers', 'servers', 'meta', 'Visible servers',
             'Servers (log sources: mail servers, proxies, tenants) the token may read, with their services.',
             _items({'type': 'object', 'properties': {'host': {'type': 'string'},
                                                       'services': {'type': 'array', 'items': {'type': 'string'}}}},
                    window=False), op_servers),
    Endpoint('/facets', 'facets', 'meta', 'Filter values', 'Hosts, status codes and services for filters.',
             {'type': 'object', 'properties': {k: {'type': 'array', 'items': {'type': 'string'}}
                                               for k in ('hosts', 'statuses', 'services')}}, op_facets),
    Endpoint('/messages', 'listMessages', 'messages', 'Search messages',
             'Messages matching the filters, without log lines, one page at a time.',
             _items(_ref('Message'), {'page': {'type': 'integer'}, 'limit': {'type': 'integer'},
                                      'total': {'type': 'integer'}, 'total_pages': {'type': 'integer'}}),
             op_messages, [
                 Param('page', {'type': 'integer', 'minimum': 1, 'default': 1}, 'Page (1-based).'),
                 Param('limit', {'type': 'integer', 'minimum': 1}, 'Page size (at most MAX_LIMIT, default DEFAULT_LIMIT).'),
                 Param('order', {'type': 'string', 'enum': list(ORDER_FIELDS), 'default': 'last_attempt'}, 'Order by.'),
                 Param('order_dir', {'type': 'string', 'enum': ['asc', 'desc'], 'default': 'desc'}, 'Direction.'),
             ] + filter_params()),
    Endpoint('/messages/{id}', 'getMessage', 'messages', 'One message',
             'The whole document of one entry, with its log lines.', _ref('Message'), op_message,
             [Param('id', {'type': 'string'}, 'Document id, e.g. mx08:25CF61E7BCF (URL-encoded).', where='path')]),
    Endpoint('/messages/{id}/thread', 'getThread', 'messages', 'The route of a mail',
             'Every entry of the same mail (same Message-ID) the token may see: other servers, proxies, tenants. '
             'The requested entry is included; ordered by time; at most 50.',
             _items(_ref('Message'), {'total': {'type': 'integer'}}, window=False), op_thread,
             [Param('id', {'type': 'string'}, 'Document id (URL-encoded).', where='path')]),
    Endpoint('/stats/summary', 'statsSummary', 'stats', 'Counts by status', 'Number of entries per status code.',
             {'type': 'object', 'properties': {'total': {'type': 'integer'},
                                               'by_status': {'type': 'object', 'additionalProperties': {'type': 'integer'}},
                                               'window': _ref('Window')}}, op_summary, filter_params()),
    Endpoint('/stats/timeline', 'statsTimeline', 'stats', 'Timeline', 'Entries per hour or day and status.',
             _items({'type': 'object', 'properties': {'t': {'type': 'string', 'format': 'date-time'}, **STATUS_PROPS,
                                                       'other': {'type': 'integer'}}}),
             op_timeline, [Param('bucket', {'type': 'string', 'enum': ['hour', 'day'], 'default': 'hour'}, 'Bucket size.'),
                           Param('tz', {'type': 'string', 'default': '+00:00'}, 'Offset of the bucket boundaries, e.g. +02:00.')]
             + filter_params()),
    Endpoint('/stats/top-senders', 'statsTopSenders', 'stats', 'Top senders',
             'Senders with the most entries (EXCLUDE_FROM_TOP_SENDERS left out).', _items(_ref('Count')),
             op_top_senders, [LIMIT_TOP] + filter_params()),
    Endpoint('/stats/top-recipients', 'statsTopRecipients', 'stats', 'Top recipients',
             'Recipients with the most entries (hidden recipients and EXCLUDE_FROM_TOP_RECIPIENTS left out).',
             _items(_ref('Count')), op_top_recipients, [LIMIT_TOP] + filter_params()),
    Endpoint('/stats/top-relays', 'statsTopRelays', 'stats', 'Top relays',
             'Next hops (host[ip]:port) with the most entries.', _items(_ref('Count')), op_top_relays,
             [LIMIT_TOP] + filter_params()),
    Endpoint('/stats/by-host', 'statsByHost', 'stats', 'Per server', 'Entries per server and status.',
             _items({'type': 'object', 'properties': {'host': {'type': 'string'}, 'count': {'type': 'integer'},
                                                       **STATUS_PROPS}}), op_by_host, filter_params()),
    Endpoint('/stats/delivery-problems', 'statsDeliveryProblems', 'stats', 'Delivery problems',
             'Failed or delayed deliveries (per recipient) grouped by relay, DSN, status text, domain or server.',
             _items({'type': 'object', 'properties': {
                 'key': {'type': 'string'}, 'count': {'type': 'integer'},
                 'statuses': {'type': 'object', 'additionalProperties': {'type': 'integer'}},
                 'example_id': {'type': 'string'}}}),
             op_delivery_problems, [
                 Param('group_by', {'type': 'string', 'enum': list(stats.PROBLEM_GROUPS), 'default': 'relay'},
                       'What to group by.'),
                 Param('statuses', {'type': 'string', 'default': 'deferred,bounced'},
                       f'Comma list of {", ".join(stats.PROBLEM_STATUSES)}.'),
                 Param('limit', {'type': 'integer', 'minimum': 1, 'maximum': 100, 'default': 20}, 'Groups at most.'),
             ] + filter_params()),
    Endpoint('/stats/campaigns', 'statsCampaigns', 'stats', 'Possible campaigns',
             'Messages grouped by sender, subject and client IP with counts: candidates for a spam or phishing '
             'campaign.',
             _items({'type': 'object', 'properties': {
                 **{f: {'type': 'string'} for f in stats.CAMPAIGN_FIELDS},
                 'count': {'type': 'integer'}, 'recipients': {'type': 'integer'},
                 'statuses': {'type': 'object', 'additionalProperties': {'type': 'integer'}},
                 'first': {'type': ['string', 'null'], 'format': 'date-time'},
                 'last': {'type': ['string', 'null'], 'format': 'date-time'}, 'example_id': {'type': 'string'}}}),
             op_campaigns, [
                 Param('group_by', {'type': 'string', 'default': ','.join(stats.CAMPAIGN_DEFAULT)},
                       f'Comma list of {", ".join(stats.CAMPAIGN_FIELDS)}.'),
                 Param('min_count', {'type': 'integer', 'minimum': 1, 'default': 5}, 'Smallest group shown.'),
                 Param('limit', {'type': 'integer', 'minimum': 1, 'maximum': 100, 'default': 20}, 'Groups at most.'),
             ] + filter_params()),
    Endpoint('/flows', 'flows', 'flows', 'Mail flows',
             'Log sources as nodes and the mail between them as edges (FLOWS_MAX_DAYS / FLOWS_MAX_DOCS apply).',
             {'type': 'object', 'properties': {'nodes': {'type': 'array', 'items': {'type': 'object'}},
                                               'edges': {'type': 'array', 'items': {'type': 'object'}},
                                               'capped': {'type': 'boolean'}, 'docs': {'type': 'integer'},
                                               'window': _ref('Window')}},
             op_flows, filter_params()),
]

MESSAGE_SCHEMA = {
    'type': 'object', 'additionalProperties': True,
    'description': 'One entry: a message as one log source (mail server, proxy, tenant) saw it.',
    'properties': {
        'id': {'type': 'string', 'description': 'host:queue_id (legacy 1.x documents: the queue id)'},
        'host': {'type': 'string', 'description': 'Log source (mail server, proxy name, tenant name)'},
        'service': {'type': 'string'}, 'queue_id': {'type': 'string'},
        'timestamp': {'type': 'string', 'format': 'date-time'},
        'first_attempt': {'type': 'string', 'format': 'date-time'},
        'last_attempt': {'type': 'string', 'format': 'date-time'},
        'mail_from': {'type': 'string'}, 'mail_to': {'type': 'string', 'description': 'First recipient (legacy: a JSON list)'},
        'subject': {'type': 'string'}, 'message_id': {'type': 'string'}, 'size': {'type': ['number', 'string']},
        'status': {'type': 'object', 'properties': {'code': {'type': 'string', 'enum': list(STATUS_CODES)},
                                                    'message': {'type': 'string'}},
                   'description': 'Worst recipient delivery'},
        'recipients': {'type': 'array', 'items': {'type': 'object', 'properties': {
            'to': {'type': 'string'}, 'orig_to': {'type': 'string'}, 'status': {'type': 'object'},
            'relay': {'type': 'object'}, 'dsn': {'type': 'string'}, 'delay': {'type': 'number'}}}},
        'relay': {'type': 'object', 'properties': {'host': {'type': 'string'}, 'ip': {'type': 'string'},
                                                   'port': {'type': ['integer', 'string']}}},
        'client': {'type': 'object', 'properties': {'host': {'type': 'string'}, 'ip': {'type': 'string'},
                                                    'name': {'type': 'string'}}},
        'sasl_username': {'type': 'string'}, 'dsn': {'type': 'string'}, 'delay': {'type': 'number'},
        'multiple': {'type': 'boolean'}, 'thread_size': {'type': 'integer'}, 'thread_first': {'type': 'boolean'},
        'lines': {'type': 'array', 'description': 'Raw log lines (single message only)',
                  'items': {'type': 'object', 'properties': {'timestamp': {'type': 'string', 'format': 'date-time'},
                                                             'queue_id': {'type': 'string'},
                                                             'message': {'type': 'string'}}}},
    },
}

ERRORS = {
    '400': ('BadRequest', 'Invalid filter or parameter (INVALID_FILTER, INVALID_DATE, INVALID_ORDER, INVALID_PARAMETER).'),
    '401': ('Unauthorized', 'No token, or the token is invalid, expired or revoked (UNAUTHORIZED, INVALID_TOKEN).'),
    '403': ('Forbidden', 'The token lacks the api scope (INSUFFICIENT_SCOPE).'),
    '404': ('NotFound', 'Not found (NOT_FOUND).'),
    '429': ('TooManyRequests', 'Rate limit of the token reached (RATE_LIMITED); see Retry-After.'),
    '504': ('Timeout', 'The query took too long (QUERY_TIMEOUT); narrow the window or the filters.'),
}


def openapi(prefix: str, version: str) -> dict:
    paths = {}
    for ep in ENDPOINTS:
        responses = {'200': {'description': 'OK', 'content': {'application/json': {'schema': ep.response}}}}
        if ep.auth:
            for code in ('400', '401', '403', '404', '429', '504'):
                if code == '404' and '{id}' not in ep.path:
                    continue
                responses[code] = {'$ref': f'#/components/responses/{ERRORS[code][0]}'}
        op = {'operationId': ep.op_id, 'tags': [ep.tag], 'summary': ep.summary, 'description': ep.description,
              'parameters': [p.spec() for p in ep.params], 'responses': responses}
        if not ep.auth:
            op['security'] = []
        paths[BASE + ep.path] = {'get': op}
    error = {'type': 'object', 'required': ['error', 'error_code', 'message'], 'properties': {
        'error': {'type': 'boolean', 'const': True}, 'error_code': {'type': 'string'}, 'message': {'type': 'string'}}}
    return {
        'openapi': '3.1.0',
        'info': {
            'title': 'MTA Log Parser REST API', 'version': version,
            'description': 'Read-only access to parsed mail logs and statistics. Authenticate with an API token '
                           '(user menu -> API tokens): `Authorization: Bearer mlp_...`. The session cookie is not '
                           'accepted. Filters use the syntax of the web UI: `<field>` contains, `<field>__not` does '
                           'not contain, `<field>__eq` exact match, `<date>__gt` / `<date>__lt` time bounds. Without a '
                           'date filter list and statistics requests cover the last GUI_MAX_LOG_PERIOD minutes.',
            'license': {'name': 'AGPL-3.0', 'identifier': 'AGPL-3.0-only'},
        },
        'servers': [{'url': prefix or '/'}],
        'tags': [{'name': 'meta', 'description': 'The token, servers and filter values'},
                 {'name': 'messages', 'description': 'Search and read messages'},
                 {'name': 'stats', 'description': 'Statistics and analyses'},
                 {'name': 'flows', 'description': 'Mail between log sources'}],
        'security': [{'bearer': []}],
        'paths': paths,
        'components': {
            'securitySchemes': {'bearer': {'type': 'http', 'scheme': 'bearer', 'bearerFormat': 'mlp_<43 characters>'}},
            'schemas': {
                'Error': error, 'Message': MESSAGE_SCHEMA, 'Window': WINDOW,
                'Count': {'type': 'object', 'properties': {'value': {'type': 'string'}, 'count': {'type': 'integer'}}},
                'Me': {'type': 'object', 'properties': {
                    'login': {'type': 'string'}, 'auth_mode': {'type': 'string', 'enum': ['local', 'ldap', 'entra']},
                    'role': {'type': 'string', 'enum': ['admin', 'operator']},
                    'servers': {'type': ['array', 'null'], 'items': {'type': 'string'},
                                'description': 'null = every server'},
                    'token': {'type': 'object', 'properties': {
                        'id': {'type': 'string'}, 'name': {'type': 'string'}, 'prefix': {'type': 'string'},
                        'scopes': {'type': 'array', 'items': {'type': 'string', 'enum': ['api', 'mcp']}},
                        'servers': {'type': ['array', 'null'], 'items': {'type': 'string'}},
                        'expires_at': {'type': ['string', 'null'], 'format': 'date-time'}}}}},
            },
            'responses': {name: {'description': desc, 'content': {'application/json': {'schema': _ref('Error')}}}
                          for name, desc in ERRORS.values()},
        },
    }


# --- request handling ------------------------------------------------------------------------------------------------

def _version() -> str:
    from mlp.views import _version as v
    return v()


def _err(code: str, msg: str, status: int, headers: Optional[dict] = None):
    return api.error(code, msg, status, headers=headers)


def token_error(e: 'tokens.TokenError'):
    if e.status == 401:
        return _err(e.error_code, e.message, 401, {'WWW-Authenticate': f'{REALM}, error="invalid_token"'})
    if e.status == 403:
        return _err(e.error_code, e.message, 403,
                    {'WWW-Authenticate': f'Bearer error="insufficient_scope", scope="{e.scope}"'})
    return _err(e.error_code, e.message, e.status)


async def resolve_token(scope: str):
    """``(principal, None)`` or ``(None, error response)`` for the bearer token of this request; sets the host scope.
    The session cookie is never looked at."""
    value = tokens.bearer(request.headers)
    if not value:
        return None, _err('UNAUTHORIZED', 'An API token is required: Authorization: Bearer <token>.', 401,
                          {'WWW-Authenticate': REALM})
    try:
        ip = client_ip(request.remote_addr, request.headers.get('X-Forwarded-For'))
        principal = await tokens.authenticate(value, scope, ip)
    except tokens.TokenError as e:
        return None, token_error(e)
    wait = tokens.rate_limiter.hit(principal.token['id'], int(settings.api_rate_limit or 0))
    if wait:
        log.info('API token %s of %s: rate limit reached', principal.token.get('prefix'), principal.token.get('owner'))
        return None, _err('RATE_LIMITED', 'Too many requests for this token. Try again later.', 429,
                          {'Retry-After': str(wait)})
    set_host_scope(principal.scope)
    g.mlp_principal = principal
    return principal, None


@bp.before_request
async def _guard():
    set_host_scope(NO_SERVERS)         # fail closed until the token is resolved
    await config_store.refresh_quietly()
    if not settings.api_enabled:
        return _err('NOT_FOUND', 'Unknown API endpoint.', 404)
    if request.method not in ('GET', 'HEAD'):
        resp = _err('METHOD_NOT_ALLOWED', 'The REST API is read-only.', 405)
        resp.headers['Allow'] = 'GET, HEAD'
        return resp
    if request.endpoint == f'{bp.name}.openapi':
        return None
    _, error = await resolve_token('api')
    return error


@bp.errorhandler(NotFound)
async def _not_found(e: NotFound):
    return _err('NOT_FOUND', e.message, 404)


_spec_cache: Dict[Tuple[str, str], dict] = {}


def _view(ep: Endpoint):
    if ep.op_id == 'openapi':
        async def view():
            key = (current_app.config.get('MLP_PATH_PREFIX', ''), _version())
            if key not in _spec_cache:
                _spec_cache[key] = openapi(*key)
            resp = jsonify(_spec_cache[key])
            resp.headers['Cache-Control'] = 'no-cache'
            return resp
    elif ep.op_id == 'me':
        async def view():
            return jsonify(op_me(g.mlp_principal))
    elif ep.op_id == 'flows':
        async def view():
            return jsonify(await op_flows(request.args, 'token:' + g.mlp_principal.token['id']))
    else:
        async def view(**kw):
            return jsonify(await ep.handler(request.args, **kw))
    view.__name__ = ep.op_id
    return view


for _ep in ENDPOINTS:
    bp.add_url_rule(_ep.rule, _ep.op_id, _view(_ep), methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE'])


def routes(app) -> List[str]:
    """OpenAPI-style paths of the rules registered under ``/api/v1`` (for the consistency test)."""
    out = []
    for rule in app.url_map.iter_rules():
        if rule.endpoint.startswith(bp.name + '.'):
            path = rule.rule
            prefix = app.config.get('MLP_PATH_PREFIX', '')
            if prefix and path.startswith(prefix):
                path = path[len(prefix):]
            out.append(path.replace('<', '{').replace('>', '}'))
    return sorted(out)

