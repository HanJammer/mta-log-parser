"""
``/api/stats`` modes. Every mode accepts the ``/api/emails`` filters (see :mod:`mlp.queries`).
"""
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import List

from rethinkdb import r

from mlp import settings
from mlp.core import run
from mlp.queries import FilterError, Filters, _arr, _hostip, _s, apply_filters, parse_json_list

TOP_N = 10
STATUS_COLUMNS = ('sent', 'deferred', 'bounced', 'reject')
COLUMN_OF = {'quarantined': 'reject'}
"""Statuses counted in the column of another one (an Exchange Online quarantine is a kind of rejection)"""
#: Query parameters consumed by the stats modes themselves (not filters).
STATS_PARAMS = frozenset({
    'statuses', 'top_senders', 'top_recipients', 'top_relays', 'by_host', 'timeline', 'bucket', 'tz', 'limit',
    'filtered_top_senders_excluded', 'filtered_top_recipients_excluded',
})
_TZ_RE = re.compile(r'^[+-](\d\d):(\d\d)$')


def _excludes(args, param: str, configured: str) -> List[str]:
    excl = parse_json_list(args.get(param), param)
    if configured:
        excl += [x.strip() for x in configured.split(',')]
    if '' in excl:
        excl.append('<>')       # exim's null sender
    return excl


def _top_n(args) -> int:
    try:
        n = int(args.get('limit', TOP_N))
    except ValueError:
        raise FilterError('limit must be an integer.')
    return max(1, min(n, 100))


async def status_count(table, conn, flt: Filters, indexes, code: str) -> dict:
    if flt.empty:
        cnt = await run(table.get_all(code, index='status_code').count(), conn)
    else:
        q, _ = apply_filters(table, flt, indexes)
        cnt = await run(q.filter(lambda row: row['status']['code'].default('') == code).count(), conn)
    return {code: cnt}


async def top_senders(table, conn, flt: Filters, indexes, args) -> list:
    excl = _excludes(args, 'filtered_top_senders_excluded', settings.exclude_from_top_senders)
    q, _ = apply_filters(table, flt, indexes)
    if excl:
        q = q.filter(lambda row: r.expr(excl).contains(_s(row['mail_from'])).not_())
    # no sender: bounces (from=<>) and failed SASL logins - not a sender to rank
    q = q.filter(lambda row: _s(row['mail_from']).ne(''))
    res = await run(q.group(lambda row: _s(row['mail_from'])).count().ungroup()
                    .order_by(r.desc('reduction'), 'group').limit(_top_n(args)), conn)
    return [{'mail_from': x['group'], 'count': x['reduction']} for x in res]


def _legacy_recipients(mail_to: str) -> List[str]:
    """1.x stored several recipients as a JSON list (strings or ``{mail_to, mail_to_alias}``)."""
    try:
        items = json.loads(mail_to)
    except ValueError:
        items = mail_to.strip('[]').split(',')
    if not isinstance(items, list):
        items = [items]
    out = []
    for it in items:
        if isinstance(it, dict):
            v = it.get('mail_to')
        else:
            v = str(it).strip().strip('"')
        if v and v not in out:
            out.append(v)
    return out


def _counted_recipients(row):
    """``recipients`` without the ones flagged ``hidden`` (HIDDEN_RECIPIENTS), unless nothing else is left."""
    # do() binds the values: ReQL evaluates a repeated expression again at every use. has_fields: default() on a
    # missing field is handled as an error inside RethinkDB, several times the cost of the rest.
    return _arr(row['recipients']).do(
        lambda rc: rc.filter(lambda x: x.has_fields('hidden').not_() | x['hidden'].ne(True)).do(
            lambda visible: r.branch(visible.is_empty(), rc, visible)))


async def top_recipients(table, conn, flt: Filters, indexes, args) -> list:
    excl = set(_excludes(args, 'filtered_top_recipients_excluded', settings.exclude_from_top_recipients))
    q, _ = apply_filters(table, flt, indexes)

    def has_rc(row):
        return _arr(row['recipients']).is_empty().not_()

    def is_legacy_list(row):
        return has_rc(row).not_() & _s(row['mail_to']).match(r'^\[')

    def per_doc(row):
        return _counted_recipients(row).do(lambda rc: r.branch(
            rc.is_empty().not_(), rc.map(lambda x: _s(x['to'])).distinct(),
            is_legacy_list(row), [],
            [_s(row['mail_to'])],
        ))

    grouped = await run(q.concat_map(per_doc).group(lambda x: x).count().ungroup(), conn)
    counts = Counter({x['group']: x['reduction'] for x in grouped})
    legacy = await run(q.filter(is_legacy_list).pluck('mail_to'), conn)
    for doc in legacy:
        for rc in _legacy_recipients(doc.get('mail_to', '')):
            counts[rc] += 1
    rows = [(k, v) for k, v in counts.items() if k not in excl and k != '']
    rows.sort(key=lambda kv: (-kv[1], kv[0]))
    return [{'mail_to': k, 'count': v} for k, v in rows[:_top_n(args)]]


async def top_relays(table, conn, flt: Filters, indexes, args) -> list:
    q, _ = apply_filters(table, flt, indexes)

    def per_doc(row):
        return _counted_recipients(row).do(lambda rc: r.branch(
            rc.is_empty().not_(), rc.map(lambda x: _hostip(x['relay'], True)).distinct(),
            [_hostip(row['relay'], True)]))

    res = await run(q.concat_map(per_doc).filter(lambda x: x.ne('')).group(lambda x: x).count().ungroup()
                    .order_by(r.desc('reduction'), 'group').limit(_top_n(args)), conn)
    return [{'relay': x['group'], 'count': x['reduction']} for x in res]


async def by_host(table, conn, flt: Filters, indexes, args) -> list:
    q, _ = apply_filters(table, flt, indexes)
    res = await run(q.group(lambda row: [_s(row['host']), _s(row['status']['code'])]).count().ungroup(), conn)
    hosts = defaultdict(lambda: {'count': 0, **{c: 0 for c in STATUS_COLUMNS}})
    for x in res:
        host, code = x['group']
        h = hosts[host]
        h['count'] += x['reduction']
        code = COLUMN_OF.get(code, code)
        if code in STATUS_COLUMNS:
            h[code] += x['reduction']
    out = [{'host': k, **v} for k, v in hosts.items()]
    out.sort(key=lambda d: (-d['count'], d['host']))
    return out


def _parse_tz(value: str):
    """``tz=+02:00`` (default ``+00:00``) -> (ReQL timezone string, tzinfo)."""
    value = (value or '+00:00').strip()
    if value in ('Z', 'UTC'):
        value = '+00:00'
    m = _TZ_RE.match(value)
    if not m or int(m.group(1)) > 14 or int(m.group(2)) > 59:
        raise FilterError("tz must look like '+02:00'.")
    delta = timedelta(hours=int(m.group(1)), minutes=int(m.group(2)))
    return value, timezone(-delta if value[0] == '-' else delta)


async def timeline(table, conn, flt: Filters, indexes, args) -> list:
    bucket = str(args.get('bucket', 'hour')).lower()
    if bucket not in ('hour', 'day'):
        raise FilterError("bucket must be 'hour' or 'day'.")
    tz_str, tzinfo = _parse_tz(args.get('tz'))
    q, _ = apply_filters(table, flt, indexes)

    def key(row):
        t = row['timestamp'].in_timezone(tz_str)
        parts = [t.year(), t.month(), t.day()]
        if bucket == 'hour':
            parts.append(t.hours())
        return r.expr(parts).append(_s(row['status']['code']))

    q = q.filter(lambda row: row['timestamp'].default(None).type_of().eq('PTYPE<TIME>'))
    res = await run(q.group(key).count().ungroup(), conn)
    buckets = defaultdict(lambda: {**{c: 0 for c in STATUS_COLUMNS}, 'other': 0})
    for x in res:
        *parts, code = x['group']
        t = datetime(*parts, tzinfo=tzinfo) if bucket == 'hour' else datetime(*parts[:3], tzinfo=tzinfo)
        b = buckets[t]
        code = COLUMN_OF.get(code, code)
        b[code if code in STATUS_COLUMNS else 'other'] += x['reduction']
    return [{'t': t.isoformat(), **v} for t, v in sorted(buckets.items())]


# --- REST API / MCP analyses (2.10) ---------------------------------------------------------------------------------

async def summary(table, conn, flt: Filters, indexes) -> dict:
    """``{total, by_status: {code: n}}`` of the filtered documents."""
    q, _ = apply_filters(table, flt, indexes)
    res = await run(q.group(lambda row: _s(row['status']['code'])).count().ungroup(), conn)
    by = {}
    for x in res:
        code = x['group'] or 'unknown'
        by[code] = by.get(code, 0) + x['reduction']
    return {'total': sum(by.values()), 'by_status': dict(sorted(by.items(), key=lambda kv: (-kv[1], kv[0])))}


PROBLEM_GROUPS = ('relay', 'dsn', 'status_message', 'recipient_domain', 'sender_domain', 'host')
PROBLEM_STATUSES = ('deferred', 'bounced', 'reject', 'quarantined', 'unknown')
MESSAGE_KEY_LEN = 200
"""Longest status message used as a group key (longer ones are cut)"""


def _domain(expr):
    s = expr.downcase()
    return r.branch(s.match('@'), s.split('@').nth(-1), s)


def _cut(expr):
    return r.branch(expr.count().gt(MESSAGE_KEY_LEN), expr.slice(0, MESSAGE_KEY_LEN), expr)


def _problem_key(group_by: str, row, rc=None):
    """Group key of one failed delivery: ``rc`` = a recipient entry, None = the document itself (no recipients)."""
    src = row if rc is None else rc
    if group_by == 'relay':
        return _hostip(src['relay'], True)
    if group_by == 'dsn':
        return _s(src['dsn'])
    if group_by == 'status_message':
        return _cut(_s(src['status']['message']))
    if group_by == 'recipient_domain':
        return _domain(_s(row['mail_to']) if rc is None else _s(rc['to']))
    if group_by == 'sender_domain':
        return _domain(_s(row['mail_from']))
    return _s(row['host'])


async def delivery_problems(table, conn, flt: Filters, indexes, group_by: str, statuses: List[str],
                            limit: int) -> list:
    """
    Failed or delayed deliveries grouped by ``group_by``: per recipient (``recipients[]``; documents without recipients
    count once with their own status). ``[{key, count, statuses: {code: n}, example_id}]``, largest first.
    """
    if group_by not in PROBLEM_GROUPS:
        raise FilterError(f'group_by must be one of {", ".join(PROBLEM_GROUPS)}.', 'INVALID_PARAMETER')
    bad = [s for s in statuses if s not in PROBLEM_STATUSES + ('sent', 'multiple')]
    if not statuses or bad:
        raise FilterError(f'statuses: a comma list of {", ".join(PROBLEM_STATUSES)}.', 'INVALID_PARAMETER')
    st = r.expr(list(statuses))
    q, _ = apply_filters(table, flt, indexes)

    def per_doc(row):
        own = _s(row['status']['code'])
        return _counted_recipients(row).do(lambda rc: r.branch(
            rc.is_empty().not_(), rc.filter(lambda x: st.contains(_s(x['status']['code']))).map(
                lambda x: [_problem_key(group_by, row, x), _s(x['status']['code']), row['id']]),
            st.contains(own), [[_problem_key(group_by, row), own, row['id']]],
            []))

    res = await run(q.concat_map(per_doc).group(lambda x: [x.nth(0), x.nth(1)])
                    .map(lambda x: {'n': 1, 'id': x.nth(2)})
                    .reduce(lambda a, b: {'n': a['n'] + b['n'], 'id': r.branch(a['id'].lt(b['id']), a['id'], b['id'])})
                    .ungroup(), conn)
    groups = {}
    for x in res:
        key, code = x['group']
        g = groups.setdefault(key, {'key': key, 'count': 0, 'statuses': {}, 'example_id': x['reduction']['id']})
        g['count'] += x['reduction']['n']
        g['statuses'][code] = g['statuses'].get(code, 0) + x['reduction']['n']
        g['example_id'] = min(g['example_id'], x['reduction']['id'])
    out = sorted(groups.values(), key=lambda d: (-d['count'], d['key']))
    return out[:max(1, min(limit, 100))]


CAMPAIGN_FIELDS = ('sender', 'sender_domain', 'subject', 'client_ip')
CAMPAIGN_DEFAULT = ('sender', 'subject', 'client_ip')


def _campaign_value(field: str, row):
    if field == 'sender':
        return _s(row['mail_from']).downcase()
    if field == 'sender_domain':
        return _domain(_s(row['mail_from']))
    if field == 'subject':
        return _cut(_s(row['subject']))
    ip = row['client'].default({})
    return r.branch(ip.type_of().eq('OBJECT'), _s(ip['ip']), '')


def _earlier(a, b):
    return r.branch(a.eq(None), b, b.eq(None), a, r.branch(a.lt(b), a, b))


def _later(a, b):
    return r.branch(a.eq(None), b, b.eq(None), a, r.branch(a.gt(b), a, b))


async def campaigns(table, conn, flt: Filters, indexes, fields: List[str], min_count: int, limit: int) -> list:
    """
    Messages grouped by ``fields`` (sender, sender_domain, subject, client_ip) with counts: candidates for a spam or
    phishing campaign. ``[{<field>: value, count, recipients, statuses, first, last, example_id}]``.
    """
    if not fields or any(f not in CAMPAIGN_FIELDS for f in fields):
        raise FilterError(f'group_by: a comma list of {", ".join(CAMPAIGN_FIELDS)}.', 'INVALID_PARAMETER')
    fields = [f for f in CAMPAIGN_FIELDS if f in fields]
    q, _ = apply_filters(table, flt, indexes)

    def key(row):
        return r.expr([_campaign_value(f, row) for f in fields]).append(_s(row['status']['code']))

    def one(row):
        rc = _counted_recipients(row).count()
        t = row['timestamp'].default(None)
        return {'n': 1, 'rc': r.branch(rc.gt(0), rc, 1), 'first': t, 'last': t, 'id': row['id']}

    res = await run(q.group(key).map(one).reduce(lambda a, b: {
        'n': a['n'] + b['n'], 'rc': a['rc'] + b['rc'], 'first': _earlier(a['first'], b['first']),
        'last': _later(a['last'], b['last']), 'id': r.branch(a['id'].lt(b['id']), a['id'], b['id'])}).ungroup(), conn)
    groups = {}
    for x in res:
        *vals, code = x['group']
        red = x['reduction']
        k = tuple(vals)
        g = groups.get(k)
        if g is None:
            g = groups[k] = {**dict(zip(fields, vals)), 'count': 0, 'recipients': 0, 'statuses': {},
                             'first': red['first'], 'last': red['last'], 'example_id': red['id']}
        g['count'] += red['n']
        g['recipients'] += red['rc']
        g['statuses'][code or 'unknown'] = g['statuses'].get(code or 'unknown', 0) + red['n']
        if red['first'] is not None and (g['first'] is None or red['first'] < g['first']):
            g['first'] = red['first']
        if red['last'] is not None and (g['last'] is None or red['last'] > g['last']):
            g['last'] = red['last']
        g['example_id'] = min(g['example_id'], red['id'])
    out = [g for g in groups.values() if g['count'] >= max(min_count, 1)]
    out.sort(key=lambda d: (-d['count'], -d['recipients'], [str(d[f]) for f in fields]))
    return out[:max(1, min(limit, 100))]
