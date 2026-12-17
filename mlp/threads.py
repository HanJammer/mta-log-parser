"""
Threads (2.8): the entries of one mail in several sources - a Postfix relay, an email-oauth2-proxy, an Exchange Online
tenant, ... - share the Message-ID (index ``message_key``). Every ``sent_mail`` document stores

* ``thread_size``: the number of documents with its message key (1 without a Message-ID),
* ``thread_first``: it opens the thread (earliest ``timestamp``, ties by ``id``),

so ``/api/emails?unique=1`` lists each mail once through the sparse index ``thread_timestamp`` and counts it cheaply.

The importer is the only writer (one run at a time): after every save or delete it recomputes the threads of the
message keys it touched (:func:`refresh`). Documents with a Message-ID are saved without both fields (the insert drops
stored values, :func:`conflict`), so a run that dies before the refresh leaves them in the sparse index
``thread_pending``, which :func:`backfill` works through at the end of each run - also all documents of a database
imported before 2.8. See ``docs/DESIGN-v2.md`` ("Threads").
"""
import logging
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Set, Tuple

from rethinkdb import r

from mlp.core import MESSAGE_KEY_RE, get_rethink, message_key, run

log = logging.getLogger(__name__)

TABLE = 'sent_mail'
#: Sparse index: ``timestamp`` of the documents that open their thread (``thread_first`` true or missing).
FIRST_INDEX = 'thread_timestamp'
#: Sparse index: ``id`` of the documents whose thread is not computed yet (no ``thread_size``).
PENDING_INDEX = 'thread_pending'
FIELDS = ('thread_size', 'thread_first')

KEY_CHUNK = 500
UPDATE_CHUNK = 1000
BACKFILL_BATCH = 2000
#: Time the backfill may take per import run (seconds); the next run goes on where it stopped.
BACKFILL_SECONDS = 300

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def first_index(doc):
    """Index function of :data:`FIRST_INDEX` (documents that do not open their thread are left out)."""
    return r.branch(doc['thread_first'].default(True).eq(False), r.error('not the first entry of its thread'),
                    doc['timestamp'])


def pending_index(doc):
    """Index function of :data:`PENDING_INDEX` (documents with a computed thread are left out)."""
    return r.branch(doc.has_fields('thread_size'), r.error('thread computed'), doc['id'])


def key_expr(doc):
    """ReQL of the message key, ``''`` without a Message-ID: the value of the ``message_key`` index."""
    m = doc['message_id'].default('').coerce_to('string').match(MESSAGE_KEY_RE)
    return r.branch(m.eq(None), '', m['groups'][0]['str'].default('').downcase())


def is_first(row):
    """ReQL predicate of ``unique=1``: the document opens its thread (not computed yet counts as first)."""
    return row['thread_first'].default(True).ne(False)


def conflict(_id, old, new):
    """
    ``insert(conflict=...)``: like ``conflict='update'``; when the time or the Message-ID changes (the order of the
    thread may change) the stored thread fields are dropped, so the document waits in :data:`PENDING_INDEX` until
    :func:`refresh` (right after the save, or the backfill of the next run if the import dies in between). A document
    saved again unchanged stays unchanged.
    """
    same = old['timestamp'].default(None).eq(new['timestamp'].default(None)) & key_expr(old).eq(key_expr(new))
    return r.branch(same, old.merge(new), old.without(*FIELDS).merge(new))


def prepare(docs: List[dict]) -> Set[str]:
    """Set the thread fields of documents without a Message-ID (their own thread) and drop them from the others;
    returns the message keys of the documents."""
    keys = set()
    for d in docs:
        k = message_key(d.get('message_id'))
        if k:
            keys.add(k)
            for f in FIELDS:
                d.pop(f, None)
        else:
            d['thread_size'] = 1
            d['thread_first'] = True
    return keys


async def stored_keys(ids: List[str]) -> Set[str]:
    """Message keys the documents with these ids have in the database (before they are replaced or deleted)."""
    if not ids:
        return set()
    db, conn, _ = await get_rethink()
    keys = await run(db.table(TABLE).get_all(*ids).map(key_expr).filter(lambda k: k.ne('')).distinct(), conn)
    return set(keys)


async def keys_of(selection, shared_only: bool = True) -> Set[str]:
    """Message keys of a selection of ``sent_mail`` (before deleting it). ``shared_only``: only documents that share
    their thread with others (a document alone in its thread leaves nothing to update)."""
    db, conn, _ = await get_rethink()
    if shared_only:
        selection = selection.filter(lambda d: d['thread_size'].default(2).ne(1))
    keys = await run(selection.map(key_expr).filter(lambda k: k.ne('')), conn)
    return set(keys)


def _order(row: dict) -> Tuple:
    t = row.get('t')
    if not isinstance(t, datetime):
        return (1, _EPOCH, str(row['id']))
    return (0, t, str(row['id']))


def plan(rows: Iterable[dict]) -> Dict[Tuple[int, bool], List[str]]:
    """Group ``{id, k, t, s, f}`` rows into threads; ``{(thread_size, thread_first): [ids to update]}`` for the rows
    whose stored values differ."""
    groups = defaultdict(list)
    for row in rows:
        groups[row['k']].append(row)
    changes = defaultdict(list)
    for members in groups.values():
        members.sort(key=_order)
        n = len(members)
        for i, row in enumerate(members):
            s, f = row.get('s'), row.get('f')
            same_size = isinstance(s, (int, float)) and not isinstance(s, bool) and s == n
            if not (same_size and isinstance(f, bool) and f == (i == 0)):
                changes[(n, i == 0)].append(row['id'])
    return changes


async def _write(table, conn, changes: Dict[Tuple[int, bool], List[str]]) -> int:
    n = 0
    for (size, first), ids in changes.items():
        for i in range(0, len(ids), UPDATE_CHUNK):
            chunk = ids[i:i + UPDATE_CHUNK]
            await run(table.get_all(*chunk).update({'thread_size': size, 'thread_first': first}), conn)
            n += len(chunk)
    return n


async def refresh(keys: Iterable[str]) -> Counter:
    """Recompute ``thread_size``/``thread_first`` of all documents with these message keys."""
    keys = sorted({k for k in keys if k})
    stats = Counter()
    if not keys:
        return stats
    db, conn, _ = await get_rethink()
    table = db.table(TABLE)
    for i in range(0, len(keys), KEY_CHUNK):
        chunk = keys[i:i + KEY_CHUNK]
        rows = await run(table.get_all(*chunk, index='message_key').map(lambda d: {
            'id': d['id'], 'k': key_expr(d), 't': d['timestamp'].default(None),
            's': d['thread_size'].default(None), 'f': d['thread_first'].default(None)}), conn)
        stats['keys'] += len(chunk)
        stats['documents'] += len(rows)
        stats['updated'] += await _write(table, conn, plan(rows))
    return stats


async def backfill(batch: int = BACKFILL_BATCH, budget: float = BACKFILL_SECONDS) -> Counter:
    """Compute the threads of the documents in :data:`PENDING_INDEX` (all documents after the upgrade to 2.8, else
    what an interrupted run left). Idempotent; stops after ``budget`` seconds (the next run goes on)."""
    stats = Counter()
    db, conn, _ = await get_rethink()
    table = db.table(TABLE)
    pending = table.between(r.minval, r.maxval, index=PENDING_INDEX)
    if not await run(pending.limit(1).count(), conn):
        return stats
    total = await run(pending.count(), conn)
    log.info('Threads: computing thread_size/thread_first of %d message entries (once after the upgrade to 2.8, or '
             'left over by an interrupted run)', total)
    started = time.monotonic()
    last = None
    while True:
        rows = await run(pending.limit(batch).map(lambda d: {'id': d['id'], 'k': key_expr(d)}), conn)
        if not rows:
            break
        ids = sorted(row['id'] for row in rows)
        if ids == last:     # pragma: no cover - nothing changed (should not happen): do not loop
            log.warning('Threads: %d entries could not be computed, e.g. %s', len(ids), ids[0])
            break
        last = ids
        solo = [row['id'] for row in rows if not row['k']]
        if solo:
            stats['updated'] += await _write(table, conn, {(1, True): solo})
        st = await refresh(row['k'] for row in rows if row['k'])
        stats['updated'] += st['updated']
        stats['entries'] += len(rows)
        elapsed = time.monotonic() - started
        log.info('Threads: %d of %d entries computed (%.0f s)', min(stats['entries'], total), total, elapsed)
        if elapsed > budget:
            left = await run(pending.count(), conn)
            if left:
                log.info('Threads: %d entries left, the next import run goes on', left)
                stats['left'] = left
            break
    return stats
