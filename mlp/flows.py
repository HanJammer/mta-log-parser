"""
``GET /api/flows``: the log sources (mail servers, email-oauth2-proxy instances, Exchange Online tenants) as nodes and
the mail between them as edges, for the *Flows* view (DESIGN-v2.md, "Flows").

The documents chosen by the filters are read through :func:`mlp.queries.apply_filters` as small arrays; threads (the
documents of one ``message_key``) are put together in Python. The time window is capped (``MAX_DAYS``, ``MAX_DOCS``,
read from the newest end) and answers are cached for a few seconds per login and query.
"""
import time
from collections import Counter, OrderedDict, defaultdict
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from rethinkdb import r

from mlp.core import run
from mlp.exchange_online import SERVICE as EXO_SERVICE
from mlp.oauthproxy import SERVICE as PROXY_SERVICE, _ACCOUNT_ERRORS
from mlp.queries import DATE_FIELDS, Filters, _arr, _s, apply_filters, escape_re2, parse_datetime, split_key

MAX_DAYS = 31
"""Longest time window read, counted back from its end"""
MAX_DOCS = 200_000
"""Documents read at most (newest first)"""
MAX_HOPS = 20
"""Sources per thread at most (a reused Message-ID can gather many documents)"""
SLICES = 4
"""The window is read in this many slices, newest first, so that a capped answer keeps the newest documents"""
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

# one row: [message_id, host, service, epoch, status code, has SASL user, relay host, relay ip, relay port,
#           first line looks like a proxy line, id]
_MID, _HOST, _SVC, _TS, _CODE, _SASL, _RHOST, _RIP, _RPORT, _PROXY, _ID = range(11)


def _row(row):
    relay = row['relay'].default({})
    relay = r.branch(relay.type_of().eq('OBJECT'), relay, {})
    lines = _arr(row['lines'])
    first = r.branch(lines.is_empty(), '', _s(lines.nth(0).default({})['message']))
    return [
        _s(row['message_id']), _s(row['host']), _s(row['service']), row['timestamp'].to_epoch_time().default(0),
        _s(row['status']['code']), _s(row['sasl_username']).ne(''),
        _s(relay['host']), _s(relay['ip']), _s(relay['port']),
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


def _destination(host: str, ip: str, port: str) -> str:
    """``out:local`` for a delivery to a local mailbox (LMTP, local/virtual/pipe transports), else ``out:remote``."""
    if port == '24' or ip.startswith(('private/', 'public/', '/', 'unix:')) or host in ('local', 'virtual'):
        return 'out:local'
    if host and host != 'none' and not ip and '.' not in host and ':' not in host:
        return 'out:local'      # a pipe transport (relay=dovecot)
    return 'out:remote'


# --- reading ---------------------------------------------------------------------------------------------------

def _utc(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, timezone.utc)


async def _window(table, conn, flt: Filters, now: datetime) -> Tuple[Optional[datetime], datetime, bool]:
    lo, hi = flt.ranges.get('timestamp', [None, None])
    hi = hi or now
    if lo is None:
        oldest = await run(table.order_by(index='timestamp').limit(1).pluck('timestamp'), conn)
        lo = oldest[0].get('timestamp') if oldest else None
        if lo is None:
            return None, hi, False
    floor = hi - timedelta(days=MAX_DAYS)
    if lo < floor:
        return floor, hi, True
    return lo, hi, False


async def read_rows(table, conn, flt: Filters, indexes, now: datetime):
    """``(rows, from, to, capped)``: the rows of :func:`_row` of the filtered documents of the window, newest first."""
    lo, hi, capped = await _window(table, conn, flt, now)
    if lo is None or lo > hi:
        return [], None, hi, capped
    rows, seen = [], set()
    span = (hi - lo) / SLICES
    first = lo
    for i in range(SLICES):
        s_hi = hi - span * i
        s_lo = lo if i == SLICES - 1 else hi - span * (i + 1)
        sliced = replace(flt, ranges={**flt.ranges, 'timestamp': [s_lo, s_hi]})
        q, _ = apply_filters(table, sliced, indexes, range_index='timestamp')
        room = MAX_DOCS - len(rows)
        got = await run(q.map(_row).limit(room + 1), conn)
        for x in got:
            if x[_ID] not in seen:      # slices share their bounds
                seen.add(x[_ID])
                rows.append(x)
        if len(rows) > MAX_DOCS:
            rows = rows[:MAX_DOCS]
            capped = True
            first = _utc(min(x[_TS] for x in rows))
            break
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
            edge(hops[-1][0], _destination(last[_RHOST], last[_RIP], last[_RPORT]), last[_CODE])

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
    """Per login and query; time bounds rounded to ``CACHE_SECONDS`` (the UI resolves "last 24 h" to "now")."""
    items = []
    for k, v in args.items(multi=True):
        fname, op = split_key(k)
        if fname in DATE_FIELDS and op in ('gt', 'lt'):
            try:
                v = int(parse_datetime(v).timestamp() // CACHE_SECONDS)
            except ValueError:
                pass
        items.append((k, str(v)))
    return login or '', tuple(sorted(items))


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
        **build_graph(rows),
    }
    _cache[key] = (mono + CACHE_SECONDS, out)
    while len(_cache) > CACHE_SIZE:
        _cache.popitem(last=False)
    return out
