"""
Messages that a milter takes over and injects again (e.g. MailScanner in milter mode), ``MERGE_MILTER_HANDOFF``.

Postfix receives the message from the client under queue id A; the milter takes it, answers DISCARD (Postfix logs
``milter-discard:``) and later injects it again from the local host (MailScanner: QMQP), where Postfix queues and
delivers it under a new queue id B. Without merging the log shows two entries for one mail: A with the real client and
no delivery, and B with the delivery and ``localhost`` as the client.

B (the delivered entry) takes over from A: the client, SASL login, TLS flag and service of the reception, the earlier
time, missing envelope values and A's log lines; ``handoff_queue_id`` holds A's queue id. A is moved from ``sent_mail``
into the table ``handoff_stubs`` (``merged_into`` = B's id), so that B is merged again whenever it is rebuilt - the
incremental import rebuilds a deferred message from its own lines on every retry. A discarded message that is never
injected again (e.g. a virus) stays in ``sent_mail`` with its ``milter-discard`` status.

A and B are paired only on the same host, when A has a ``milter-discard`` status and no delivery and B comes from a
loopback address. Signals, strongest first (each A is used once):

1. a logged Received header of B names A's queue id (``by mx (MailScanner Milter) with SMTP id <A>``; needs
   header_checks that log Received headers);
2. an earlier pairing (``handoff_stubs.merged_into``);
3. the same Message-ID, B arriving at most :data:`WINDOW` after A, the earliest A first.
"""
import ipaddress
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Tuple

log = logging.getLogger(__name__)

STUB_TABLE = 'handoff_stubs'
STUB_INDEXES = ['merged_into', 'timestamp']
WINDOW = timedelta(hours=1)
# a reception named in a Received header is accepted at most this long before the message injected again (short queue
# ids are reused, and stored receptions are kept until housekeeping)
LINK_WINDOW = timedelta(days=1)
_SAME_TIME = timedelta(milliseconds=1)   # RethinkDB keeps times in milliseconds
_DISCARD = 'milter-discard:'
# "... with SMTP id 4jdSQG1vy5zBZyBF ..."; a folded header is logged with "?" for the line break
_RECEIVED_ID = re.compile(r'\bwith[\s?]+[A-Za-z0-9-]+[\s?]+id[\s?]+([0-9A-Za-z]{8,30})(?![0-9A-Za-z])')


def is_stub(d: dict) -> bool:
    """A message a milter discarded before it was queued (no delivery)."""
    msg = str((d.get('status') or {}).get('message') or '')
    return msg.startswith(_DISCARD) and not d.get('recipients')


def _loopback(client) -> bool:
    if not isinstance(client, dict):
        return False
    try:
        return ipaddress.ip_address(str(client.get('ip') or '').removeprefix('IPv6:').strip()).is_loopback
    except ValueError:
        return str(client.get('host') or '').lower() == 'localhost'


def is_reinjected(d: dict) -> bool:
    """A message that may be the injected-again copy: received from the local host and not a discard itself."""
    return _loopback(d.get('client')) and not is_stub(d)


def _key(host: str, qid: str) -> str:
    return f'{host}:{qid}' if host else qid


def linked_ids(d: dict) -> List[str]:
    """Document ids of the queue ids named in the logged Received headers of ``d`` (other than its own)."""
    out = []
    for line in d.get('lines') or ():
        text = str(line.get('message') or '') if isinstance(line, dict) else ''
        if 'header Received:' not in text:
            continue
        for qid in _RECEIVED_ID.findall(text):
            k = _key(d.get('host') or '', qid)
            if qid != d.get('queue_id') and k not in out:
                out.append(k)
    return out


def _time(d: dict, field: str) -> Optional[datetime]:
    v = d.get(field) or d.get('timestamp')
    return v if isinstance(v, datetime) else None


_NO_TIME = datetime.min.replace(tzinfo=timezone.utc)


def _order(d: dict):
    return _time(d, 'first_attempt') or _NO_TIME, d.get('id') or ''


def _in_window(stub: dict, b: dict) -> bool:
    s_first, s_last, b_first = _time(stub, 'first_attempt'), _time(stub, 'last_attempt'), _time(b, 'first_attempt')
    if s_first is None or b_first is None:
        return False
    return s_first <= b_first and b_first - (s_last or s_first) <= WINDOW


def _plausible(stub: dict, b: dict) -> bool:
    """Could ``stub`` (found by id) be the reception of ``b``: received before it and not long before."""
    s_first, s_last, b_first = _time(stub, 'first_attempt'), _time(stub, 'last_attempt'), _time(b, 'first_attempt')
    if s_first is None or b_first is None or s_first > b_first:
        return False
    if stub.get('message_id') and b.get('message_id') and stub['message_id'] != b['message_id']:
        return False
    return b_first - (s_last or s_first) <= (LINK_WINDOW if stub.get('id') in linked_ids(b) else WINDOW)


def _same_reception(stored: dict, current: dict) -> bool:
    """A stored stub with this id is the same reception (not an older one whose queue id was reused)."""
    a, b = _time(stored, 'timestamp'), _time(current, 'timestamp')
    return a is not None and b is not None and abs(a - b) < _SAME_TIME         and (stored.get('message_id') or '') == (current.get('message_id') or '')


def _earliest(*values):
    vals = [v for v in values if isinstance(v, datetime)]
    return min(vals) if vals else values[0]


def _latest(*values):
    vals = [v for v in values if isinstance(v, datetime)]
    return max(vals) if vals else values[0]


def merge_into(b: dict, a: dict):
    """Give the injected-again message ``b`` what the discarded reception ``a`` knows."""
    lines = list(a.get('lines') or []) + list(b.get('lines') or [])
    if all(isinstance(line, dict) and isinstance(line.get('timestamp'), datetime) for line in lines):
        lines.sort(key=lambda line: line['timestamp'])
    b['lines'] = lines
    b['timestamp'] = _earliest(a.get('timestamp'), b.get('timestamp'))
    b['first_attempt'] = _earliest(a.get('first_attempt'), b.get('first_attempt'))
    b['last_attempt'] = _latest(b.get('last_attempt'), a.get('last_attempt'))
    if isinstance(a.get('client'), dict) and a['client'].get('ip'):
        b['client'] = dict(a['client'])
    # how the message was received is known only from the reception
    for k in ('service', 'sasl_method', 'sasl_username'):
        if a.get(k):
            b[k] = a[k]
    if a.get('tls') is not None:
        b['tls'] = a['tls']
    if not b.get('mail_from') and a.get('mail_from'):
        b['mail_from'] = a['mail_from']
        if a.get('srs_from'):
            b['srs_from'] = a['srs_from']
    for k in ('subject', 'message_id', 'dkim'):
        if not b.get(k) and a.get(k):
            b[k] = a[k]
    b['handoff_queue_id'] = a.get('queue_id') or ''


class Lookup:
    """Where earlier runs left stubs (``sent_mail``) and pairings (``handoff_stubs``). The default asks RethinkDB."""

    async def previous(self, b_ids: List[str]) -> Dict[str, dict]:
        """Stubs merged before into these messages: ``{b_id: stub}``."""
        from mlp.core import get_rethink, run
        db, conn, _ = await get_rethink()
        rows = await run(db.table(STUB_TABLE).get_all(*b_ids, index='merged_into'), conn)
        out = {}
        for row in sorted(rows, key=lambda x: str(x.get('id'))):
            out.setdefault(row.get('merged_into'), row)
        return out

    async def merged(self, ids: List[str]) -> Dict[str, dict]:
        """Stored stubs with these ids (merged into a message before): ``{id: {id, timestamp, message_id}}``."""
        from mlp.core import get_rethink, run
        db, conn, _ = await get_rethink()
        rows = await run(db.table(STUB_TABLE).get_all(*ids).pluck('id', 'timestamp', 'message_id'), conn)
        return {row['id']: row for row in rows}

    async def stubs(self, ids: List[str], message_ids: List[str], start: Optional[datetime],
                    end: Optional[datetime]) -> List[dict]:
        """Unmerged stubs in ``sent_mail``: by id, and by Message-ID received between ``start`` and ``end``."""
        from mlp.core import get_rethink, run
        db, conn, r = await get_rethink()
        table = db.table('sent_mail')
        rows = []
        if ids:
            rows += await run(table.get_all(*ids), conn)
        if message_ids and start is not None and end is not None:
            wanted = r.expr(sorted(set(message_ids)))
            # the cheap status test first: most messages in the window are not discards
            q = table.between(start, end, index='timestamp', right_bound='closed').filter(
                lambda d: d['status']['message'].default('').coerce_to('string').match('^' + _DISCARD)
                & wanted.contains(d['message_id'].default('')))
            rows += await run(q, conn)
        return rows


async def merge_milter_handoffs(docs: List[dict], lookup: Optional[Lookup] = None) -> Tuple[List[dict], Dict[str, int]]:
    """
    Merge discarded receptions into the messages injected again, in place. The merged stubs (and stubs merged in an
    earlier run) are removed from ``docs``. Returns the stubs to keep in ``handoff_stubs`` (with ``merged_into``) and
    counters. ``lookup=None`` pairs within ``docs`` only.
    """
    stats = {'merged': 0, 'from_earlier_runs': 0}
    mem_stubs = {d['id']: d for d in docs if is_stub(d)}
    cands = sorted((d for d in docs if is_reinjected(d)), key=_order)
    pairs: Dict[str, dict] = {}
    used: Dict[str, str] = {}

    def take(b, s):
        pairs[b['id']] = s
        used[s['id']] = b['id']

    def unpaired():
        return [b for b in cands if b['id'] not in pairs]

    # 1. a Received header names the discarded queue id (both in this run)
    for b in cands:
        for sid in linked_ids(b):
            s = mem_stubs.get(sid)
            if s is not None and sid not in used and _plausible(s, b):
                take(b, s)
                break

    db_stubs: Dict[str, dict] = {}
    if lookup is not None and unpaired():
        # 2. paired in an earlier run
        prev = await lookup.previous([b['id'] for b in unpaired()])
        for b in unpaired():
            s = prev.get(b['id'])
            if s is not None and s['id'] in mem_stubs:
                s = mem_stubs[s['id']]   # read again in this run
            if s is not None and s['id'] not in used and _plausible(s, b):
                take(b, s)
                if s['id'] not in mem_stubs:
                    stats['from_earlier_runs'] += 1
        rest = unpaired()
        if rest:
            ids = [sid for b in rest for sid in linked_ids(b) if sid not in mem_stubs]
            with_mid = [b for b in rest if b.get('message_id') and _time(b, 'first_attempt')]
            start = min(_time(b, 'first_attempt') for b in with_mid) - WINDOW if with_mid else None
            end = max(_time(b, 'first_attempt') for b in with_mid) if with_mid else None
            found = await lookup.stubs(ids, [b['message_id'] for b in with_mid], start, end)
            db_stubs = {s['id']: s for s in found if is_stub(s) and s['id'] not in mem_stubs}
            # 3. a Received header names a stub saved in an earlier run
            for b in rest:
                for sid in linked_ids(b):
                    s = db_stubs.get(sid)
                    if s is not None and sid not in used and _plausible(s, b):
                        take(b, s)
                        stats['from_earlier_runs'] += 1
                        break

    # 4. the same Message-ID on the same host shortly before, the earliest reception first
    by_mid: Dict[Tuple[str, str], List[dict]] = {}
    for s in list(mem_stubs.values()) + list(db_stubs.values()):
        if s.get('message_id'):
            by_mid.setdefault((s.get('host') or '', s['message_id']), []).append(s)
    for group in by_mid.values():
        group.sort(key=_order)
    for b in unpaired():
        for s in by_mid.get((b.get('host') or '', b.get('message_id') or ''), ()):
            if s['id'] not in used and _in_window(s, b):
                take(b, s)
                if s['id'] not in mem_stubs:
                    stats['from_earlier_runs'] += 1
                break

    by_id = {b['id']: b for b in cands}
    stubs = []
    for b_id, s in pairs.items():
        merge_into(by_id[b_id], s)
        stubs.append(dict(s, merged_into=b_id))
    stats['merged'] = len(pairs)

    drop = set(used)
    if lookup is not None:
        # a stub read again on its own (its message was merged in an earlier run) must not show up again
        rest = [sid for sid in mem_stubs if sid not in used]
        if rest:
            stored = await lookup.merged(rest)
            drop |= {sid for sid, row in stored.items() if _same_reception(row, mem_stubs[sid])}
    if drop:
        docs[:] = [d for d in docs if d['id'] not in drop]
    return stubs, stats


async def store_stubs(stubs: List[dict]):
    """Keep the merged stubs in ``handoff_stubs`` and remove them from ``sent_mail``."""
    if not stubs:
        return
    from mlp.core import get_rethink, run
    from mlp.main import documents_as_reql_json
    db, conn, r = await get_rethink()
    # a stub read back from sent_mail carries its thread fields (mlp.threads): it is in no thread any more
    stubs = [{k: v for k, v in s.items() if k not in ('thread_size', 'thread_first')} for s in stubs]
    for i in range(0, len(stubs), 500):
        chunk = stubs[i:i + 500]
        try:
            data = r.json(documents_as_reql_json(chunk))
        except (TypeError, ValueError):
            data = chunk
        await run(db.table(STUB_TABLE).insert(data, conflict='replace'), conn)
        # also an older, unfinished version saved before the discard line was read
        await run(db.table('sent_mail').get_all(*[s['id'] for s in chunk]).delete(), conn)
    # the thread of each message lost its discarded reception (mlp.threads)
    from mlp.core import message_key
    from mlp.threads import refresh
    await refresh(message_key(s.get('message_id')) for s in stubs)
