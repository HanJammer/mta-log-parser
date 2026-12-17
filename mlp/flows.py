"""
``GET /api/flows``: the log sources (mail servers, email-oauth2-proxy instances, Exchange Online tenants) as nodes and
the mail between them as edges, for the *Flows* view (DESIGN-v2.md, "Flows").

The documents chosen by the filters are read through :func:`mlp.queries.apply_filters` as small arrays; threads (the
documents of one ``message_key``) are put together in Python. The time window is capped (settings ``FLOWS_MAX_DAYS``,
``FLOWS_MAX_DOCS``, read newest first) and answers are cached for a few seconds per login, query and caps.
"""
import asyncio
import time
from collections import Counter, OrderedDict, defaultdict
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from rethinkdb import r

from mlp import settings
from mlp.core import run
from mlp.exchange_online import SERVICE as EXO_SERVICE
from mlp.oauthproxy import SERVICE as PROXY_SERVICE, _ACCOUNT_ERRORS
from mlp.queries import DATE_FIELDS, Filters, _arr, _s, apply_filters, escape_re2, parse_datetime, split_key

BISECT_STEPS = 12
"""Counts at most to find where the newest ``FLOWS_MAX_DOCS`` documents start"""
MAX_HOPS = 20
"""Sources per thread at most (a reused Message-ID can gather many documents)"""
CACHE_SECONDS = 15
CACHE_SIZE = 32

REFUSALS = frozenset({'reject', 'quarantined'})
"""Statuses of a source that refused the message: they colour the edge that leads to it"""
CLIENT_SERVICES = frozenset({'submission', 'submissions', 'smtps', 'pickup', 'sendmail'})
KIND_RANK = {'server': 0, 'proxy': 1, 'tenant': 2}
"""Order of documents of one thread logged in the same instant"""

# The first stored line of a proxy document: a connection, client data, a marker, a session line or an account error
PROXY_LINE_RE = '^(?:Accepting new connection |--> |<-- |\\[ |(?:SMTP|IMAP|POP) \\(|' \
                + '|'.join(escape_re2(x) for x in _ACCOUNT_ERRORS) + ')'

# one row: [message_id, host, service, epoch, status code, has SASL user, delivered locally,
#           first line looks like a proxy line, id]
_MID, _HOST, _SVC, _TS, _CODE, _SASL, _LOCAL, _PROXY, _ID = range(9)


def caps() -> Tuple[int, int]:
    """``(days, documents)``: the live values of ``FLOWS_MAX_DAYS`` and ``FLOWS_MAX_DOCS`` (panel settings)."""
    return max(1, int(settings.flows_max_days)), max(1, int(settings.flows_max_docs))


def _local_delivery(relay):
    """ReQL: the representative relay is a local mailbox (LMTP, local/virtual transports, a pipe like relay=dovecot)."""
    host, ip, port = _s(relay['host']), _s(relay['ip']), _s(relay['port'])
    return (port.eq('24') | ip.match('^(?:private/|public/|/|unix:)').ne(None) | r.expr(['local', 'virtual']).contains(host)
            | (host.ne('') & host.ne('none') & ip.eq('') & host.match('[.:]').eq(None)))


def _row(row):
    relay = row['relay'].default({})
    relay = r.branch(relay.type_of().eq('OBJECT'), relay, {})
    lines = _arr(row['lines'])
    first = r.branch(lines.is_empty(), '', _s(lines.nth(0).default({})['message']))
    return [
        _s(row['message_id']), _s(row['host']), _s(row['service']), row['timestamp'].to_epoch_time().default(0),
        _s(row['status']['code']), _s(row['sasl_username']).ne(''), _local_delivery(relay),
        first.match(PROXY_LINE_RE).ne(None), _s(row['id']),
    ]


def _key(message_id: str) -> str:
    """:func:`mlp.core.message_key` without a regular expression (it is called for every row)"""
    if message_id[:1] == '<':
        message_id = message_id[1:]
    if message_id[-1:] == '>':
        message_id = message_id[:-1]
    return message_id.lower()


def _proxy_name(service: str) -> str:
    for suffix in ('/imap', '/pop'):
        if service.endswith(suffix):
            return service[:-len(suffix)]
    return service


# --- reading ---------------------------------------------------------------------------------------------------

def _without_window(flt: Filters, lo: Optional[datetime], hi: Optional[datetime]) -> Filters:
    """``flt`` with the timestamp range replaced (``None`` for both: removed)."""
    ranges = {k: v for k, v in flt.ranges.items() if k != 'timestamp'}
    if lo is not None or hi is not None:
        ranges['timestamp'] = [lo, hi]
    return replace(flt, ranges=ranges)


async def read_rows(table, conn, flt: Filters, indexes, now: datetime):
    """
    ``(rows, from, to, capped)``: the rows of :func:`_row` of the filtered documents of the window, newest first.

    The window ends at the filter's upper bound (default: now) and starts at its lower bound, at most
    ``FLOWS_MAX_DAYS`` earlier. The filters are applied through ``apply_filters`` to that range of the ``timestamp``
    index. When more than ``FLOWS_MAX_DOCS`` documents match, the start is moved forward (bisection with counts) to keep
    the newest of them.
    """
    max_days, max_docs = caps()
    lo, hi = flt.ranges.get('timestamp', [None, None])
    hi = hi or now
    floor = hi - timedelta(days=max_days)
    capped = False
    if lo is None or lo < floor:
        # is anything (that the filters let through) older than the floor?
        older, _ = apply_filters(table, _without_window(flt, lo, floor), indexes, range_index='timestamp')
        capped = bool(await run(older.filter(lambda row: row['timestamp'] < floor).limit(1).count(), conn))
        lo = floor
    if lo > hi:
        return [], None, hi, capped
    rest = _without_window(flt, None, None)

    def filtered(a: datetime, b: datetime):
        q, _ = apply_filters(table.between(a, b, index='timestamp', left_bound='closed', right_bound='closed'), rest,
                             indexes, range_index='timestamp')
        return q

    first = lo
    if await run(filtered(lo, hi).count(), conn) > max_docs:
        # too many: find the start of the newest max_docs documents by bisection (counts are cheap, an ordered read of
        # the index is not)
        capped = True
        a, b = lo, hi
        for _ in range(BISECT_STEPS):
            mid = a + (b - a) / 2
            n = await run(filtered(mid, hi).count(), conn)
            if n > max_docs:
                a = mid
            else:
                b = mid
                if n >= max_docs * 0.95:
                    break
        first = b
    rows = await run(filtered(first, hi).limit(max_docs).map(_row), conn)
    return rows, first, hi, capped


# --- graph -----------------------------------------------------------------------------------------------------

def build_graph(rows: List[list]) -> dict:
    """Nodes and edges from rows of :func:`_row` (pure; the API tests and the benchmarks call it directly)."""
    proxies = {(x[_HOST], _proxy_name(x[_SVC])) for x in rows
               if x[_SVC] != EXO_SERVICE and (x[_PROXY] or x[_SVC].startswith(PROXY_SERVICE))}
    nodes: Dict[str, dict] = {}
    node_of: Dict[Tuple[str, str], Tuple[str, str]] = {}

    def node(host: str, service: str) -> Tuple[str, str]:
        key = (host, service)
        found = node_of.get(key)
        if found is None:
            if service == EXO_SERVICE:
                found = (f'tenant:{host}', 'tenant')
                name = service
            elif (host, _proxy_name(service)) in proxies:
                name = _proxy_name(service)
                found = (f'proxy:{host}/{name}', 'proxy')
            else:
                found = (f'server:{host}', 'server')
                name = ''
            node_of[key] = found
            if found[0] not in nodes:
                nodes[found[0]] = {'id': found[0], 'kind': found[1], 'host': host, 'service': name, 'count': 0,
                                   'statuses': Counter(), 'services': Counter()}
        return found

    edges: Dict[Tuple[str, str], dict] = {}

    def edge(a: str, b: str, code: str):
        e = edges.get((a, b))
        if e is None:
            e = edges[(a, b)] = {'source': a, 'target': b, 'count': 0, 'statuses': Counter()}
        e['count'] += 1
        e['statuses'][code or 'unknown'] += 1

    threads: Dict[str, list] = defaultdict(list)
    singles = []
    for x in rows:
        nid, kind = node(x[_HOST], x[_SVC])
        n = nodes[nid]
        n['count'] += 1
        n['statuses'][x[_CODE] or 'unknown'] += 1
        if x[_SVC]:
            n['services'][x[_SVC]] += 1
        hop = (x[_TS], KIND_RANK[kind], x[_ID], nid, x)
        key = _key(x[_MID])
        if key:
            threads[key].append(hop)
        else:
            singles.append([hop])

    multi = 0
    for docs in list(threads.values()) + singles:
        docs.sort(key=lambda h: h[:3])
        hops: List[list] = []           # [node id, first document, last document]
        for _, _, _, nid, x in docs:
            if hops and hops[-1][0] == nid:
                hops[-1][2] = x
            else:
                hops.append([nid, x, x])
        hops = hops[:MAX_HOPS]
        if len(hops) > 1:
            multi += 1
        first = hops[0][1]
        origin = 'in:clients' if first[_SASL] or first[_SVC] in CLIENT_SERVICES else 'in:other'
        edge(origin, hops[0][0], first[_CODE] if first[_CODE] in REFUSALS else 'sent')
        for (a, _, a_last), (b, b_first, _) in zip(hops, hops[1:]):
            edge(a, b, b_first[_CODE] if b_first[_CODE] in REFUSALS else a_last[_CODE])
        last = hops[-1][2]
        if last[_CODE] not in REFUSALS:
            edge(hops[-1][0], 'out:local' if last[_LOCAL] else 'out:remote', last[_CODE])

    pseudo = {'in:clients': 'origin', 'in:other': 'origin', 'out:local': 'destination', 'out:remote': 'destination'}
    for e in edges.values():
        for end in (e['source'], e['target']):
            kind = pseudo.get(end)
            if kind is None:
                continue
            n = nodes.get(end)
            if n is None:
                n = nodes[end] = {'id': end, 'kind': kind, 'host': '', 'service': '', 'count': 0,
                                  'statuses': Counter(), 'services': Counter()}
            n['count'] += e['count']
            n['statuses'].update(e['statuses'])
    return {
        'threads': multi,
        'nodes': [{**n, 'statuses': dict(n['statuses']), 'services': dict(n['services'])}
                  for n in sorted(nodes.values(), key=lambda n: n['id'])],
        'edges': [{**e, 'statuses': dict(e['statuses'])} for e in sorted(edges.values(),
                                                                          key=lambda e: (e['source'], e['target']))],
    }


# --- cache -----------------------------------------------------------------------------------------------------

_cache: 'OrderedDict[tuple, Tuple[float, dict]]' = OrderedDict()


def cache_key(login: Optional[str], args) -> tuple:
    """Per login, query and caps (a changed setting applies at once); time bounds rounded to ``CACHE_SECONDS`` (the UI
    resolves "last 24 h" to "now")."""
    items = []
    for k, v in args.items(multi=True):
        fname, op = split_key(k)
        if fname in DATE_FIELDS and op in ('gt', 'lt'):
            try:
                v = int(parse_datetime(v).timestamp() // CACHE_SECONDS)
            except ValueError:
                pass
        items.append((k, str(v)))
    return login or '', tuple(sorted(items)), caps()


def clear_cache():
    _cache.clear()


async def flows(table, conn, flt: Filters, indexes, key: tuple, now: Optional[datetime] = None) -> dict:
    hit = _cache.get(key)
    mono = time.monotonic()
    if hit and hit[0] > mono:
        _cache.move_to_end(key)
        return hit[1]
    rows, first, last, capped = await read_rows(table, conn, flt, indexes, now or datetime.now(timezone.utc))
    out = {
        'error': False, 'capped': capped, 'docs': len(rows),
        'range': {'from': first.isoformat() if first else None, 'to': last.isoformat()},
        # up to about a second at the limit: off the event loop, other requests go on meanwhile
        **(await asyncio.get_running_loop().run_in_executor(None, build_graph, rows)),
    }
    _cache[key] = (mono + CACHE_SECONDS, out)
    while len(_cache) > CACHE_SIZE:
        _cache.popitem(last=False)
    return out
