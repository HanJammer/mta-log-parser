"""
Incremental import (``PARSE_REMEMBER_POSITION=true``, postfix only).

Every run remembers, per log file, how far it was read, and the next run reads only the complete lines added since.
State is kept in a JSON file (``PARSE_STATE_FILE``, default ``<instance>/parse_state.json``) that is written only
after the documents were saved, so a failed run is simply repeated from the old positions.

Files are recognised by their content, not their name (log rotation renames them): a file is identified by the SHA-1
of its first ``n`` bytes (``n = min(size, 4096)`` when it was read; ``.gz`` files are compared decompressed, and all
offsets are offsets in the decompressed content). A configured file whose beginning matches a remembered file is read
from the remembered offset (from 0 if it is now shorter, i.e. it was truncated); any other file is read completely,
which is what a full import does anyway. The partial last line of a growing (not ``.gz``) file is left for the next run.

A message whose lines span several runs must still be saved from all of its lines (saving replaces the ``lines`` and
``recipients`` arrays). The raw lines of every message that is not finished yet (no qmgr ``removed`` line) are kept
in the state ("pending") and replayed when the next line of that message arrives. Values that depend on lines of other
messages (the TLS flag, the legacy multiple-recipients detection) are carried with them, and the open TLS sessions and
the legacy detection state at the end of each file are kept too, so the documents are the same as from a full import.
Pending messages whose last line is older than ``PARSE_PENDING_DAYS`` (relative to the newest line read) are dropped.

Settings that change how lines are parsed or how documents are built are part of the state's signature: when one of
them (or the application version) changes, the state is discarded and the next run reads everything again.
"""
import hashlib
import json
import logging
import os
import tempfile
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from mlp import settings
from mlp.main import VERSION, LogImporter, _open_log

log = logging.getLogger(__name__)

STATE_VERSION = 1
FINGERPRINT_BYTES = 4096
MAX_TLS_SESSIONS = 10000
"""Open TLS sessions carried to the next run (sessions whose ``disconnect`` line was never seen are dropped oldest first)"""
MAX_PENDING_LINES = 200000
"""Upper bound of raw lines kept for unfinished messages (some 50 MB of state); the oldest messages are dropped beyond it"""
CLOCK_SLACK = timedelta(days=1)
"""Log timestamps later than now + this do not advance the expiry clock (a host with a wrong clock)"""

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _signature() -> dict:
    """Everything that changes the documents built from the same lines; a different value discards the state."""
    return dict(
        state=STATE_VERSION, app=VERSION, mta=settings.mta, host_name=settings.mail_host_name,
        timezone=str(settings.log_timezone), sasl=bool(settings.import_sasl_failures),
        hidden=list(settings.hidden_recipients), srs=bool(settings.decode_srs),
        legacy_multiple=bool(settings.legacy_multiple_status), ignore=sorted(settings.ignore_domains or []),
        handoff=bool(settings.merge_milter_handoff), oauth2_proxy=bool(settings.import_oauth2_proxy), input_length=settings.datetime_input_length, convert_time=bool(settings.mail_log_timestamp_convert),
        datetime_format=settings.datetime_format if settings.mail_log_timestamp_convert else None,
    )


def _pending_days(value=None) -> int:
    value = settings.parse_pending_days if value is None else value
    try:
        days = int(value)
    except (TypeError, ValueError):
        days = 0
    if days <= 0:
        log.warning('Invalid PARSE_PENDING_DAYS value %r - using 7', value)
        return 7
    return days


def _sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _empty_state() -> dict:
    return dict(signature=_signature(), files=[], pending={}, tls=[], newest=None)


class IncrementalImport:
    """
    One incremental run: ``out = inc.run(files)`` parses the new lines (``out`` has the shape of
    :func:`mlp.main.import_log`'s result) and ``inc.commit()`` stores the new state after the documents were saved.
    """

    def __init__(self, state_file: str = None, pending_days: int = None, importer: LogImporter = None,
                 now: datetime = None):
        self.state_file = state_file or settings.parse_state_file
        self.pending_days = _pending_days(pending_days)
        self.now = now
        self.importer = importer or LogImporter()
        self.state = self.load()
        self.new_state: Optional[dict] = None

    # ------------------------------------------------------------------------------------------------------------
    def load(self) -> dict:
        try:
            with open(self.state_file, 'r', encoding='utf-8') as f:
                state = json.load(f)
        except FileNotFoundError:
            log.info('No parse state in %s yet - reading all log files completely', self.state_file)
            return _empty_state()
        except (OSError, ValueError) as e:
            log.warning('Cannot read the parse state %s (%s) - reading all log files completely', self.state_file, e)
            return _empty_state()
        if not isinstance(state, dict) or state.get('signature') != _signature():
            log.warning('The parse state %s was written by another version or with other parse settings - '
                        'reading all log files completely', self.state_file)
            return _empty_state()
        state.setdefault('files', [])
        state.setdefault('pending', {})
        state.setdefault('tls', [])
        return state

    def commit(self):
        """Write the new state atomically (temporary file + rename)."""
        if self.new_state is None:
            return
        folder = os.path.dirname(self.state_file) or '.'
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix='.parse_state.', suffix='.tmp', dir=folder)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(self.new_state, f, separators=(',', ':'))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.state_file)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        self.state = self.new_state

    # ------------------------------------------------------------------------------------------------------------
    def run(self, files: List[str]) -> dict:
        imp = self.importer
        imp.enable_tracking(self.state.get('pending'), {tuple(t[:3]): t[3] for t in self.state.get('tls') or []})
        stored = list(self.state.get('files') or [])
        claimed = set()
        new_files = []
        for path in files:
            entry = self._read_file(path, stored, claimed)
            if entry is not None:
                new_files.append(entry)

        out = imp.result()
        pending = imp.export_pending()
        newest = self._newest(pending)
        dropped = self._expire(pending, newest)
        self.new_state = dict(
            signature=_signature(), files=new_files, pending=pending,
            tls=[[*k, v] for k, v in imp.export_tls(MAX_TLS_SESSIONS).items()],
            newest=newest.isoformat() if newest is not None else None,
        )
        st = out['stats']
        log.info('Incremental import: %d new line(s) from %d file(s) (%d file(s) unchanged), %d message(s), '
                 '%d unfinished message(s) continued, %d unfinished now, %d expired',
                 st.get('lines', 0), st.get('files', 0), st.get('files_unchanged', 0), len(out['messages']),
                 st.get('replayed_messages', 0), len(pending), dropped)
        if st.get('duplicate_lines'):
            log.info('Skipped %d line(s) that were read before (a file was read from its start again)', st['duplicate_lines'])
        return out

    def _newest(self, pending: dict) -> Optional[datetime]:
        """
        Timestamp of the newest message line seen so far: the clock for expiring unfinished messages (log time, so
        that importing old logs does not expire everything). Timestamps in the future are ignored.
        """
        limit = (self.now or datetime.now(timezone.utc)) + CLOCK_SLACK
        newest = None
        if self.state.get('newest'):
            try:
                newest = datetime.fromisoformat(self.state['newest'])
            except (TypeError, ValueError):
                newest = None
            if newest is not None and (newest.tzinfo is None or newest > limit):
                newest = None
        for m in self.importer.messages.values():
            ts = m.last_attempt
            if ts is not None and ts <= limit and (newest is None or ts > newest):
                newest = ts
        return newest

    def _expire(self, pending: dict, newest: Optional[datetime]) -> int:
        """Drop unfinished messages that are too old, and the oldest ones beyond :data:`MAX_PENDING_LINES`."""
        if not pending:
            return 0
        def _last(e):
            try:
                return datetime.fromisoformat(e.get('last'))
            except (TypeError, ValueError):
                return None
        lasts = {k: _last(e) for k, e in pending.items()}
        expired = []
        if newest is not None:
            limit = newest - timedelta(days=self.pending_days)
            expired = [k for k, ts in lasts.items() if ts is None or ts < limit]
        for k in expired:
            del pending[k]
        if expired:
            log.info('Forgot %d unfinished message(s) without a new line for %d day(s)', len(expired), self.pending_days)
        total = sum(len(e.get('lines') or ()) for e in pending.values())
        if total > MAX_PENDING_LINES:
            over = 0
            for k in sorted(pending, key=lambda k: lasts[k] or _EPOCH):
                total -= len(pending[k].get('lines') or ())
                del pending[k]
                over += 1
                if total <= MAX_PENDING_LINES:
                    break
            log.warning('Too many lines of unfinished messages - forgot the %d oldest message(s)', over)
            expired += [None] * over
        return len(expired)

    # ------------------------------------------------------------------------------------------------------------
    @staticmethod
    def _match(head: bytes, stored: List[dict], claimed: set, path: str) -> Optional[int]:
        """Index of the remembered file whose fingerprint matches ``head`` (longest fingerprint, then same path)."""
        hashes = {}
        best = None
        for i, e in enumerate(stored):
            n = e.get('n') or 0
            if i in claimed or n <= 0 or n > len(head):
                continue
            h = hashes.get(n)
            if h is None:
                h = hashes[n] = _sha1(head[:n])
            if h != e.get('sha1'):
                continue
            rank = (n, e.get('path') == path)
            if best is None or rank > best[0]:
                best = (rank, i)
        return best[1] if best is not None else None

    def _read_file(self, path: str, stored: List[dict], claimed: set) -> Optional[dict]:
        """Feed the new complete lines of one file; return its new state entry (None: nothing to remember)."""
        imp = self.importer
        gz = path.endswith('.gz')
        try:
            st = os.stat(path)
        except OSError as e:
            log.warning('Cannot read log file %s (%s) - skipping it', path, e)
            return None
        stat = [st.st_size, st.st_mtime_ns]
        if gz:
            # a compressed (rotated) file read to its end and not modified since: no need to decompress it again
            for i, e in enumerate(stored):
                if i not in claimed and e.get('done') and e.get('path') == path and e.get('stat') == stat:
                    claimed.add(i)
                    imp.stats['files_unchanged'] += 1
                    return dict(e)

        log.info('Opening log file %s', path)
        pos = start = 0
        streak = None
        head = b''
        done = False
        try:
            with _open_log(path) as f:
                head = f.read(FINGERPRINT_BYTES)
                if not head:
                    return None
                idx = self._match(head, stored, claimed, path)
                if idx is not None:
                    claimed.add(idx)
                    e = stored[idx]
                    start = int(e.get('offset') or 0)
                    if start > 0:
                        if not gz and os.fstat(f.fileno()).st_size < start:
                            log.info('Log file %s is shorter than before (truncated) - reading it from the start', path)
                            start = 0
                        else:
                            f.seek(start)
                            if f.tell() != start:
                                log.info('Log file %s is shorter than before - reading it from the start', path)
                                start = 0
                    if start == int(e.get('offset') or 0):
                        streak = e.get('streak')
                if start == 0:
                    f.seek(0)
                pos = start
                tail = None
                for raw in f:
                    if not raw.endswith(b'\n'):
                        # a partial last line: wait for the rest (a .gz file is complete, see below)
                        tail = raw
                        break
                    if streak is not None:
                        imp.same_qid, imp.counter = streak[0], int(streak[1])
                        streak = None
                    imp.feed_line(raw.decode(errors='replace'))
                    pos += len(raw)
                if tail is not None and gz:
                    imp.feed_line(tail.decode(errors='replace'))
                    pos += len(tail)
                done = gz
        except Exception as e:
            # keep what was read so far (as a full import does); the next run continues from there
            log.warning('Cannot read log file %s (%s) - skipping the rest of it', path, e)
        finally:
            if streak is None:
                # legacy multiple-recipients detection state at the end of this file (continued by its next lines)
                streak = [imp.same_qid, imp.counter] if (imp.same_qid or imp.counter) else None
            imp._flush_multiple()
        if not head:
            return None
        imp.stats['files'] += 1
        entry = dict(path=path, n=len(head), sha1=_sha1(head), offset=pos)
        if streak:
            entry['streak'] = streak
        if done:
            entry['done'] = True
            entry['stat'] = stat
        log.info('Finished parsing log file %s (from byte %d to %d)', path, start, pos)
        return entry
