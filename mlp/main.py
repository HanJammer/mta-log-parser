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

Log importer: reads the configured log files, groups lines into messages and saves them into RethinkDB.
"""
import base64
import codecs
import fnmatch
from email.header import decode_header, make_header
import glob
import gzip
import hashlib
import json
import logging
import os
import quopri
import re
from collections import defaultdict, Counter
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Dict, Iterable, List, Optional, Union

import rethinkdb.query

from mlp import settings
from mlp.core import close_rethink, get_rethink, message_key
from mlp import threads
from mlp.objects import PostfixLog, PostfixMessage
from mlp import oauthproxy
from mlp.handoff import STUB_TABLE as HANDOFF_STUB_TABLE, Lookup, merge_milter_handoffs, store_stubs
from mlp.rdns import resolve_client_names
from mlp.parser import (
    TimestampParser, parse_message, parse_opendkim, parse_sasl_failure, service_from_program, split_syslog, tls_established,
)

log = logging.getLogger(__name__)

# !!! change version upon update !!!
global VERSION
VERSION = "2.11.0"

lockfile = settings.lock_file
"""Absolute path of the lock file that exists while the importer runs (read by the web UI)"""

# Queue ids: short (hex, e.g. 3BDF04001F) or, with enable_long_queue_ids=yes, long: 10 characters of time in base 52
# (digits and letters without vowels and "z"), "z", then the inode in base 51 (e.g. 4jdSQG1vy5zBZyBF).
_QID = r'(?:[0-9B-DF-HJ-NP-TV-Zb-df-hj-np-tv-y]{10}z[0-9B-DF-HJ-NP-TV-Zb-df-hj-np-tv-y]{1,12}|[A-Za-z0-9]{8,15}|NOQUEUE)'
# lines after which a queued message gets no more lines (it never reaches qmgr, so there is no "removed")
_FINAL_MILTER = ('milter-discard:', 'milter-reject: END-OF-MESSAGE')
postf_match = r'.*postfix.*\[.+\]\:[ \t](?!statistics|warning)(' + _QID + r')\:[ \t]+?(.*)'
"""Legacy regex (used when a line has no syslog header) to match the (1) Queue ID and the (2) Log Message"""

# exim regexp (for syslog and separate mainlog)
exim_match = r'([0-9A-Za-z]{6}-[0-9A-Za-z]{6,11}-[0-9A-Za-z]{2,4})\s(.+)'
"""Regex to match the (1) Message ID and the (2) Log Message"""

# sendmail regexp
sendm_match = r'.*\:\s([0-9A-Za-z]+)\:[ \t]+?(.*)'
"""Regex to match the (1) Queue ID and the (2) Log Message"""

# exchange regexp
exch_match = r'([^#]([^,]*,){12}.+)'
"""Regex to match the (2) message ID and the (1) Log Message"""

_MATCHES = {'postfix': postf_match, 'exim': exim_match, 'sendmail': sendm_match, 'exchange': exch_match}
_COMPILED_MATCHES = {k: re.compile(v) for k, v in _MATCHES.items()}


def line_match(mta: str = None) -> 're.Pattern':
    """Line pattern of ``mta`` (default: ``settings.mta``, which the administration panel may change between runs)."""
    return _COMPILED_MATCHES[mta or settings.mta]


match = line_match()
"""Legacy module-level name (pattern of the MTA at import time); use :func:`line_match`"""

_postf_qid = re.compile(r'(?!statistics|warning)(' + _QID + r'):[ \t]+(.*)')
"""Postfix: (1) queue id (2) message, applied to the text after ``program[pid]: ``"""
_postf_program = re.compile(r'(\S*postfix\S*?)\[([0-9]+)\]:')

_MAX_LOGGED_BAD_LINES = 10


class ObjectExists(BaseException):
    pass


class OnConflict(Enum):
    QUIET = "quiet"
    EXCEPT = "except"
    UPDATE = "update"


async def save_obj(table, data, primary=None, onconflict: OnConflict = OnConflict.EXCEPT):
    """Save a single object (kept for compatibility; the importer uses :func:`save_documents`)."""
    r, conn, _ = await get_rethink()
    _data = dict(data)
    if primary is not None:
        if 'id' not in _data: _data['id'] = _data[primary]
        g = await r.table(table).get(data[primary]).run(conn, array_limit=settings.rethink_arr_limit)

        if g is not None:
            if onconflict == OnConflict.QUIET:
                return None
            if onconflict == OnConflict.EXCEPT:
                raise ObjectExists(f"Table '{table}' entry with '{primary} = {data[primary]}' already exists!")
            if onconflict == OnConflict.UPDATE:
                return await r.table(table).get(data[primary]).update(_data).run(conn, array_limit=settings.rethink_arr_limit)
            raise AttributeError("'saveobj' onconflict must be either 'quiet', 'except', or 'update'")
    return await r.table(table).insert(_data).run(conn, array_limit=settings.rethink_arr_limit)


def _housekeeping_days(value=None) -> Optional[int]:
    """Return the configured housekeeping period in days, or ``None`` when housekeeping is disabled."""
    value = settings.housekeeping_days if value is None else value
    if value is None or value == '':
        return None
    try:
        days = int(value)
    except (TypeError, ValueError):
        log.warning('Invalid HOUSEKEEPING_DAYS value %r - housekeeping disabled', value)
        return None
    if days <= 0:
        log.warning('HOUSEKEEPING_DAYS=%d is <= 0 - housekeeping disabled (it would delete everything)', days)
        return None
    return days


""" samoilov housekeeping function"""
async def housekeeping(housekeeping_days):
    a = datetime.now(timezone.utc) - timedelta(days=housekeeping_days)
    log.info('According to the configured housekeeping days variable there will be deleted all logs before %s', a)
    result = {}
    log.info('Making DB cleanup query')
    r, conn, r_q = await get_rethink()
    r_q: rethinkdb.query
    # optimized cleanup query using between
    old = r.table('sent_mail').between(r_q.minval, a, right_bound='closed', index='timestamp')
    # threads that lose entries but go on (their later entries are younger than the limit)
    keys = await threads.keys_of(old)
    _sm = await old.delete().run(conn, array_limit=settings.rethink_arr_limit)
    result['deleted'] = _sm['deleted']
    if keys:
        await threads.refresh(keys)
    # receptions merged into a message injected again by a milter (mlp.handoff) go with it
    await r.table(HANDOFF_STUB_TABLE).between(r_q.minval, a, right_bound='closed', index='timestamp').delete().run(
        conn, array_limit=settings.rethink_arr_limit)
    result['status'] = 'true' if result['deleted'] != 0 else 'false'
    return result


########################################################################################################################
# Log files
########################################################################################################################

def _has_magic(pattern: str) -> bool:
    return any(c in pattern for c in '*?[')


def resolve_log_files(log_path: str = None, patterns: Iterable[str] = None) -> List[str]:
    """
    Expand ``MAIL_LOG_FILENAME`` (comma separated names / glob patterns, relative to ``MAIL_LOG_PATH``) into the list
    of existing files, oldest first (modification time), without duplicates.
    """
    log_path = settings.mail_log_path if log_path is None else log_path
    if patterns is None:
        patterns = settings.mail_log_filenames
    elif isinstance(patterns, str):
        patterns = [p.strip() for p in patterns.split(',') if p.strip()]
    found = []
    for pat in patterns:
        full = pat if os.path.isabs(pat) else os.path.join(log_path, pat)
        if _has_magic(full):
            matches = sorted(f for f in glob.glob(full) if os.path.isfile(f))
            if not matches:
                log.warning('No log files match %s', full)
        elif os.path.isfile(full):
            matches = [full]
        else:
            log.warning('Log file %s does not exist - skipping it', full)
            matches = []
        for f in matches:
            f = os.path.abspath(f)
            if f not in found:
                found.append(f)

    def _mtime(f):
        try:
            return os.path.getmtime(f)
        except OSError:
            return 0
    found.sort(key=_mtime)
    return found


def _open_log(path: str):
    if path.endswith('.gz'):
        return gzip.open(path, 'rb')
    return open(path, 'rb')


########################################################################################################################
# Import
########################################################################################################################

class LogImporter:
    """
    Groups log lines into :class:`.PostfixMessage` objects keyed by ``"<host>:<queue_id>"`` (``queue_id`` when the
    host is unknown). One instance can be fed several files; their messages are merged.
    """

    def __init__(self, mta: str = None, host_name: str = None, now: datetime = None, tz=None):
        self.mta = mta or settings.mta
        self.host_name = settings.mail_host_name if host_name is None else host_name
        self.ts = TimestampParser(tz=tz, now=now)
        self._match = line_match(self.mta)
        self.messages: Dict[str, PostfixMessage] = {}
        # legacy multiple recipients detection
        self.multiple_recipients_qids = []
        self.multiple_recipients = defaultdict(list)
        self.counter = 0
        self.same_qid = ''
        # (host, program, pid) -> peer ip of the last "TLS connection established" line
        self._tls = {}
        self.stats = Counter()
        # incremental import (PARSE_REMEMBER_POSITION, see mlp.incremental); all None/empty unless tracking is enabled
        self._pending: Optional[Dict[str, dict]] = None
        """Unfinished messages of the previous run: key -> raw lines and carried values; replayed on their next line"""
        self._raw: Optional[Dict[str, List[str]]] = None
        """Raw lines of the messages of this run that are not finished yet (qmgr ``removed`` drops them)"""
        self._replayed: Dict[str, set] = {}
        self._replaying = False
        # email-oauth2-proxy lines among the postfix logs (mlp.oauthproxy)
        self._proxy = oauthproxy.ProxyLogParser(self.messages, self.stats)             if self.mta == 'postfix' and settings.import_oauth2_proxy else None

    def enable_tracking(self, pending: Dict[str, dict] = None, tls: dict = None):
        """
        Keep the raw lines of unfinished messages (:meth:`export_pending`) and continue the messages in ``pending``
        (a previous :meth:`export_pending`) when a new line for them arrives. ``tls`` restores the TLS sessions open at
        the end of the previous run.
        """
        self._pending = dict(pending or {})
        self._raw = {}
        if tls:
            self._tls.update(tls)
        proxy_state = {k: self._pending.pop(k) for k in list(self._pending) if k.startswith(oauthproxy.KEY_PREFIX)}
        if self._proxy is not None:
            self._proxy.tracking = True
            self._proxy.restore(proxy_state, self._feed_postfix)

    def _track(self, key: str, line: str, msg: str) -> bool:
        """Remember a raw line of a queued message; False if it is a line replayed from the saved state already."""
        seen = self._replayed.get(key)
        if seen is not None and line in seen:
            # the same file was read from the start again (e.g. after its position was lost)
            self.stats['duplicate_lines'] += 1
            return False
        raw = self._raw.get(key)
        if raw is None:
            if key in self.messages:
                # a line after "removed" (the queue id was reused): only the lines from here on are carried over
                self.stats['reopened'] += 1
            raw = self._raw[key] = []
        raw.append(line)
        if msg.rstrip() == 'removed' or msg.lstrip().startswith(_FINAL_MILTER):
            # qmgr removed the message from the queue, or a milter dropped it before it was queued: it is complete
            del self._raw[key]
        return True

    def _replay(self, key: str) -> Optional[PostfixMessage]:
        """Rebuild an unfinished message of the previous run from its raw lines and restore its carried values."""
        entry = self._pending.pop(key)
        lines = entry.get('lines') or []
        self._replaying = True
        try:
            for line in lines:
                try:
                    self._feed_postfix(line)
                except Exception:
                    log.exception('Error while replaying a saved log line, skipping it: %r', line[:500])
        finally:
            self._replaying = False
        self.stats['replayed_lines'] += len(lines)
        self.stats['replayed_messages'] += 1
        message = self.messages.get(key)
        if message is not None:
            # values that depend on lines of other messages / sessions are carried, not recomputed
            message.tls = entry.get('tls')
            if 'legacy' in entry:
                self.multiple_recipients[key] = list(entry['legacy'])
            if entry.get('legacy_q'):
                self.multiple_recipients_qids.append(key)
        self._raw[key] = list(lines)
        self._replayed[key] = set(lines)
        return message

    def export_pending(self) -> Dict[str, dict]:
        """Unfinished messages of this run (raw lines + carried values) and the untouched ones of the previous run."""
        out = dict(self._pending or {})
        if self._raw is None:
            return out
        if self._proxy is not None:
            out.update(self._proxy.export())
        qids = set(self.multiple_recipients_qids)
        for key, lines in self._raw.items():
            message = self.messages.get(key)
            if message is None or not lines:
                continue
            e = dict(lines=lines, tls=message.tls, last=message.last_attempt.isoformat())
            if key in self.multiple_recipients:
                e['legacy'] = self.multiple_recipients[key]
            if key in qids:
                e['legacy_q'] = True
            out[key] = e
        return out

    def export_tls(self, limit: int = None) -> dict:
        """TLS sessions still open (``(host, program, pid) -> peer ip``), the most recent ``limit``"""
        items = list(self._tls.items())
        if limit is not None:
            items = items[-limit:]
        return dict(items)

    # ------------------------------------------------------------------------------------------------------------
    def feed_file(self, path: str) -> bool:
        log.info('Opening log file %s', path)
        try:
            with _open_log(path) as f:
                for raw in f:
                    self.feed_line(raw.decode(errors='replace'))
        except OSError as e:
            log.warning('Cannot read log file %s (%s) - skipping it', path, e)
            return False
        finally:
            self._flush_multiple()
        self.stats['files'] += 1
        log.info('Finished parsing log file %s', path)
        return True

    def feed_line(self, line: str):
        line = line.rstrip('\r\n')
        if not line:
            return
        self.stats['lines'] += 1
        try:
            if self.mta == 'postfix':
                self._feed_postfix(line)
            else:
                self._feed_other(line)
        except Exception:
            self.stats['errors'] += 1
            if self.stats['errors'] <= _MAX_LOGGED_BAD_LINES:
                log.exception('Error while parsing log line, skipping it: %r', line[:500])

    def _no_timestamp(self, line: str):
        self.stats['no_timestamp'] += 1
        if self.stats['no_timestamp'] <= _MAX_LOGGED_BAD_LINES:
            log.warning('No date/time found in log line, skipping it: %r', line[:200])

    # ------------------------------------------------------------------------------------------------------------
    def _feed_postfix(self, line: str):
        proxy = self._proxy
        if 'postfix' not in line and 'opendkim' not in line and (proxy is None or not oauthproxy.candidate(line)):
            return
        dtime, pos, kind = self.ts.parse(line)
        hdr = split_syslog(line, pos) if kind == 'iso' or kind == 'bsd' else None
        if hdr is not None:
            host, program, pid, rest = hdr
            is_dkim = program == 'opendkim'
            if proxy is not None and not is_dkim and 'postfix' not in program and proxy.feed(dtime, host, rest, line, program):
                return
            if not is_dkim and 'postfix' not in program:
                return
            m = _postf_qid.match(rest)
            if m is None:
                if not is_dkim:
                    if rest.startswith('warning: ') and self._sasl_failure(host, program, pid, dtime, line, rest):
                        return
                    self._track_tls(host, program, pid, rest)
                return
            qid, msg = m.groups()
        else:
            # no syslog header (or an unknown one): legacy regex, host from MAIL_HOST_NAME
            m = self._match.match(line)
            if m is None:
                return
            qid, msg = m.groups()
            pm = _postf_program.search(line)
            program, pid = pm.groups() if pm is not None else (None, None)
            host = self.host_name
            is_dkim = False
        if dtime is None:
            self._no_timestamp(line)
            return

        noqueue = qid == 'NOQUEUE'
        if noqueue:
            # process postfix NOQUEUE, generate new qid based on host, msg and timestamp
            qid = hashlib.md5(((host or '') + str(dtime) + msg).encode('utf-8')).hexdigest().upper()[0:11]
        key = f'{host}:{qid}' if host else qid
        message = self.messages.get(key)
        if self._raw is not None and not noqueue and not self._replaying:
            if message is None and key in self._pending:
                message = self._replay(key)
            if not self._track(key, line, msg):
                return
        if message is None:
            message = self.messages[key] = PostfixMessage(timestamp=dtime, queue_id=qid, host=host or '')

        if is_dkim:
            dkim = parse_opendkim(msg)
            if dkim is not None:
                message.dkim = dkim
            message.lines.append(PostfixLog(timestamp=dtime, queue_id=qid, message=msg))
            return

        lm = parse_message(msg, program)
        rcpt = lm.pop('_rcpt', None)
        message.merge(lm)
        if rcpt is not None:
            rcpt['timestamp'] = dtime
            message.add_recipient(rcpt)
        if not message.service and program and (noqueue or msg.startswith('client=') or msg.startswith('uid=')):
            message.service = service_from_program(program)
        if pid is not None and program and not self._replaying:
            self._message_tls(message, host, program, pid, msg, lm)

        if not noqueue and not self._replaying:
            self._legacy_multiple(key, message, msg)
        message.lines.append(PostfixLog(timestamp=dtime, queue_id=qid, message=msg))

    def _sasl_failure(self, host, program, pid, dtime, line: str, rest: str) -> bool:
        """A failed SASL login (smtpd warning without a queue id) becomes a ``reject`` record. True if handled."""
        if not settings.import_sasl_failures or not program or not program.endswith('smtpd'):
            return False
        lm = parse_sasl_failure(rest)
        if lm is None:
            return False
        if dtime is None:
            self._no_timestamp(line)
            return True
        # same synthetic id on every import of the same line (like NOQUEUE rejects)
        qid = hashlib.md5(((host or '') + str(dtime) + rest).encode('utf-8')).hexdigest().upper()[0:11]
        key = f'{host}:{qid}' if host else qid
        message = self.messages.get(key)
        if message is None:
            message = self.messages[key] = PostfixMessage(timestamp=dtime, queue_id=qid, host=host or '')
            message.merge(lm)
            message.service = service_from_program(program)
            if pid is not None:
                tls_peer = self._tls.get((host, program, pid))
                message.tls = tls_peer is not None and tls_peer == lm['client']['ip']
        message.lines.append(PostfixLog(timestamp=dtime, queue_id=qid, message=rest))
        return True

    def _track_tls(self, host, program, pid, rest: str):
        if pid is None:
            return
        if 'TLS connection established' in rest:
            m = tls_established.match(rest)
            if m is not None:
                self._tls[(host, program, pid)] = m.group(1)
        elif rest.startswith('disconnect from'):
            self._tls.pop((host, program, pid), None)

    def _message_tls(self, message: PostfixMessage, host, program, pid, msg: str, lm: dict):
        if msg.startswith('client='):
            peer = lm.get('client', {}).get('ip')
        elif msg.startswith('to=<') and program.rsplit('/', 1)[-1] == 'smtp':
            peer = lm.get('relay', {}).get('ip')
        else:
            return
        tls_peer = self._tls.get((host, program, pid))
        if tls_peer is not None and tls_peer == peer:
            message.tls = True
        elif message.tls is None:
            message.tls = False

    # ------------------------------------------------------------------------------------------------------------
    def _feed_other(self, line: str):
        mta = self.mta
        m = self._match.search(line) if mta == 'exim' else self._match.match(line)
        if not m:
            return
        dtime, pos, kind = self.ts.parse(line)
        if dtime is None:
            self._no_timestamp(line)
            return
        host = None
        if kind == 'iso' or kind == 'bsd':
            hdr = split_syslog(line, pos)
            if hdr is not None:
                host = hdr[0]
        if not host:
            host = self.host_name

        if mta == 'exchange':
            msg, qid = m.groups()
            qid = qid[:-1]
        else:
            qid, msg = m.groups()
        key = f'{host}:{qid}' if host else qid
        message = self.messages.get(key)
        if message is None:
            message = self.messages[key] = PostfixMessage(timestamp=dtime, queue_id=qid, host=host or '')
        lm = parse_message(msg)
        rcpt = lm.pop('_rcpt', None)
        message.merge(lm)
        if rcpt is not None:
            # exim delivery line
            rcpt['timestamp'] = dtime
            if rcpt['orig_to']:
                # a defer while routing an alias is logged under the alias itself: a delivery of its expansion
                # supersedes it
                message.recipients = [r for r in message.recipients if r.get('to') != rcpt['orig_to']
                                      or (r.get('status') or {}).get('code') != 'deferred']
            message.add_recipient(rcpt)
        # remove commas for ms exchange log
        if mta == 'exchange' and message.mail_to:
            message.mail_to = message.mail_to.replace(",", "")
        self._legacy_multiple(key, message, msg)
        message.lines.append(PostfixLog(timestamp=dtime, queue_id=qid, message=msg))

    # ------------------------------------------------------------------------------------------------------------
    def _legacy_multiple(self, key: str, message: PostfixMessage, msg: str):
        """
        Legacy detection of messages with several recipients (``mail_to`` becomes a JSON list, status ``multiple``),
        used for messages without per-recipient records (``recipients``: postfix and exim delivery lines have them).

        Collects the unique recipients of each message from its lines with a status that mention the current
        ``mail_to``; a message with more than one is "multiple". (1.x only counted runs of consecutive lines, so
        interleaved messages lost recipients and retries were listed twice.)
        """
        mail_to = message.mail_to
        if not mail_to or message.status.get('code') is None:
            return
        if mail_to not in msg and mail_to.split('@')[0] not in msg:
            return
        listed = self.multiple_recipients.get(key)
        if listed is None:
            listed = self.multiple_recipients[key] = []
        elif any((x.get('mail_to') if isinstance(x, dict) else x) == mail_to for x in listed):
            return
        alias = message.mail_to_alias.get(mail_to) if self.mta in ('postfix', 'exim') and message.mail_to_alias else None
        listed.append(dict(mail_to=mail_to, mail_to_alias=alias) if alias is not None else mail_to)

    def _flush_multiple(self):
        """Nothing to flush any more (the legacy detection no longer depends on line order); kept for callers."""

    def result(self) -> dict:
        if self._proxy is not None:
            self._proxy.finish()
        multiple_recipients = defaultdict(list, {k: v for k, v in self.multiple_recipients.items() if len(v) > 1})
        self.multiple_recipients_qids = list(multiple_recipients)
        return dict(
            messages=self.messages,
            multiple_recipients_qids=self.multiple_recipients_qids,
            multiple_recipients=multiple_recipients,
            stats=dict(self.stats),
        )


async def import_log(logfile: Union[str, Iterable[str]], **kwargs) -> dict:
    """
    Parse one log file or a list of log files.

    :return dict: ``messages`` (``{id: PostfixMessage}``), ``multiple_recipients_qids``, ``multiple_recipients``,
                  ``stats``
    """
    files = [logfile] if isinstance(logfile, str) else list(logfile)
    importer = LogImporter(**kwargs)
    for f in files:
        importer.feed_file(f)
    out = importer.result()
    st = out['stats']
    log.info('Parsed %d file(s), %d lines, %d messages (%d lines without timestamp, %d lines with errors)',
             st.get('files', 0), st.get('lines', 0), len(out['messages']), st.get('no_timestamp', 0), st.get('errors', 0))
    return out


""" samoilov subject decoder fixed"""
pat2 = re.compile(r'(([^=]*)=\?([^\?]*)\?([BbQq])\?([^\?]*)([^=]*))', re.IGNORECASE)


# Postfix logs a folded header's line break as "?" (newline + space -> "? ", newline + tab -> "??"); between two
# encoded words that junk would show up in the subject ("prze ? kazany").
_FOLD_RE = re.compile(r'(\?=)\?[? ]')
# Postfix logs at most about 200 characters of a header, so the last encoded word may be cut off anywhere:
# in the charset, after the encoding letter, in the text or between the final "?" and "=".
_CUT_WORD_RE = re.compile(r'=\?[A-Za-z0-9_.:*-]*(?:\?(?:[BbQq](?:\?[^?\s]*\??)?)?)?')
_CUT_TEXT_RE = re.compile(r'=\?([^?\s]+)\?([BbQq])\?([^?\s]*)\??')


def decodev2(a):
    """Decode RFC 2047 encoded words in a subject (``=?UTF-8?B?...?=``) as Postfix logs it."""
    if not a or '=?' not in a:
        return a
    a = _FOLD_RE.sub(r'\1 ', a)
    truncated = False
    i = a.rfind('=?')
    if _CUT_WORD_RE.fullmatch(a, i):
        m = _CUT_TEXT_RE.fullmatch(a, i)
        a = a[:i] + (_close_truncated_word(*m.groups()) if m is not None else '')
        truncated = True
    try:
        out = str(make_header(decode_header(a)))
    except Exception:
        # e.g. an unknown charset
        try:
            out = _decode_legacy(a)
        except Exception:
            return a
    return out.rstrip() + '\u2026' if truncated else out


def _close_truncated_word(charset: str, enc: str, text: str) -> str:
    """The complete part of an encoded word cut off by the MTA, as a well-formed encoded word (or '')."""
    try:
        if enc in 'Bb':
            text = text[:len(text) // 4 * 4]
            raw = base64.b64decode(text)
        else:
            raw = quopri.decodestring(re.sub(r'=[0-9A-Fa-f]?$', '', text).replace('_', ' ').encode('ascii'), header=True)
        # drop a multi-byte character cut in half
        complete = codecs.getincrementaldecoder(charset)(errors='strict').decode(raw, final=False)
        raw = complete.encode(charset)
    except Exception:
        return ''
    return f'=?{charset}?B?{base64.b64encode(raw).decode("ascii")}?=' if raw else ''


def _decode_legacy(a):
    data = pat2.findall(a)
    line = []
    if data:
        for g in data:
            (raw, extra1, encoding, method, string, extra) = g
            extra1 = extra1.replace('\r', '').replace('\n', '').strip()
            if len(extra1) > 0:
                line.append(extra1)
            if method.lower() == 'q':
                string = quopri.decodestring(string)
            if method.lower() == 'b':
                # samoilov fix of padding errors
                string = f"{string}{'=' * (-len(string) % 4)}"
                string = base64.b64decode(string)
            line.append(string.decode(encoding, errors='ignore'))
            extra = extra.replace('\r', '').replace('\n', '').strip()
            if len(extra) > 0:
                line.append(extra)
        return "".join(line)
    else:
        return a


def _domain(addr) -> str:
    if not addr or '@' not in addr:
        return ''
    return addr.split('@')[1]


_KNOWN_STATUSES = ('sent', 'reject', 'quarantined', 'deferred', 'bounced', 'multiple')


def build_document(key: str, msg: PostfixMessage, multiple_recipients: dict, convert_time=False) -> Optional[dict]:
    """Turn a parsed message into the ``sent_mail`` document, or ``None`` if it is ignored (``IGNORE_DOMAINS``)."""
    m = {"id": key, **msg.clean_dict(convert_time=convert_time)}
    # check and process status
    status = dict(m.get('status') or {})
    if status:
        if status.get('code') not in _KNOWN_STATUSES:
            if not status.get('message'):
                status['message'] = 'no status message found'
            elif status.get('code') != 'unknown':
                status['message'] = str(status.get('code')) + status['message']
            status['code'] = "unknown"
    else:
        status = dict(code="unknown", message="no status message found")
    m['status'] = status
    """subject decoder"""
    try:
        m['subject'] = decodev2(m.get('subject'))
    except Exception:
        m['subject'] = m.get('subject')

    if settings.decode_srs:
        original = decode_srs(m.get('mail_from'))
        if original:
            m['srs_from'] = m['mail_from']
            m['mail_from'] = original
    if _domain(m.get('mail_from')) in settings.ignore_domains or _domain(m.get('mail_to')) in settings.ignore_domains:
        return None
    recipients = [r for r in (m.get('recipients') or []) if r.get('to')]
    if settings.legacy_multiple_status or not recipients:
        if recipients:
            # the unique per-recipient deliveries, not the consecutive-line detection
            listed = _recipient_list(recipients)
            listed = listed if len(listed) > 1 else None
        else:
            # legacy detection from the log lines (LogImporter._legacy_multiple), for messages without per-recipient records
            listed = multiple_recipients.get(key)
        if listed:
            m['mail_to'] = json.dumps(listed)
            m['status']['code'] = 'multiple'
            m['status']['message'] = 'multiple, see log lines below'
        return m
    _aggregate_recipients(m, recipients)
    return m


def _recipient_list(recipients: list) -> list:
    """Unique recipients in first-seen order: the address, or ``{mail_to, mail_to_alias}`` when it has an alias."""
    out, seen = [], set()
    for r in recipients:
        to = r['to']
        if to in seen:
            continue
        seen.add(to)
        alias = r.get('orig_to')
        out.append(dict(mail_to=to, mail_to_alias=alias) if alias and alias != to else to)
    return out


def _srs0_tail(tail: str) -> Optional[str]:
    """``HHH=TT=domain=local`` (the part of an SRS0 address after ``SRS0=``) -> ``local@domain``."""
    parts = tail.split('=', 3)
    if len(parts) != 4 or not parts[2] or not parts[3]:
        return None
    return f'{parts[3]}@{parts[2]}'


def decode_srs(addr) -> Optional[str]:
    """
    Original sender of a Sender Rewriting Scheme address, or None if ``addr`` is not one.

    ``SRS0=HHH=TT=example.com=john@srs.forwarder.net`` -> ``john@example.com``;
    ``SRS1=HHH=hop.net==HHH=TT=example.com=john@srs.forwarder.net`` -> ``john@example.com``.
    """
    if not addr or len(addr) < 6 or '@' not in addr:
        return None
    tag, sep = addr[:4].upper(), addr[4]
    if tag not in ('SRS0', 'SRS1') or sep not in '=+-':
        return None
    body = addr[5:].rsplit('@', 1)[0]
    if tag == 'SRS0':
        return _srs0_tail(body)
    parts = body.split('=', 2)       # hash, first forwarder, <separator>SRS0 tail
    if len(parts) != 3 or not parts[2] or parts[2][0] not in '=+-':
        return None
    return _srs0_tail(parts[2][1:])


def is_hidden_recipient(addr: str) -> bool:
    """``HIDDEN_RECIPIENTS``: address or shell pattern, case-insensitive."""
    a = (addr or '').lower()
    return any(fnmatch.fnmatchcase(a, p) for p in settings.hidden_recipients)


# Worst first: the message status is the status of its worst recipient delivery.
_RCPT_SEVERITY = {'bounced': 5, 'expired': 5, 'reject': 4, 'quarantined': 4, 'deferred': 3, 'sent': 1}


def _rcpt_rank(r: dict) -> int:
    return _RCPT_SEVERITY.get((r.get('status') or {}).get('code'), 2)


def _network_relay(r: dict) -> bool:
    rel = r.get('relay') or {}
    ip = str(rel.get('ip') or '')
    return bool(ip) and not ip.startswith('private/') and rel.get('host') not in ('', 'none', 'local')


def _aggregate_recipients(m: dict, recipients: list):
    """
    Derive message level ``status``, ``relay`` and ``mail_to`` from the per recipient deliveries.

    A message to several recipients (e.g. an always_bcc archive copy plus the real recipient) gets the status of its
    worst delivery (bounced > reject = quarantined > deferred > unknown > sent) instead of the legacy catch-all ``multiple`` (set
    ``LEGACY_MULTIPLE_STATUS=true`` to keep the old behaviour); ``multiple`` is then a separate boolean field.
    The message ``relay`` prefers a network relay over local/LMTP hand-offs.
    Recipients matching ``HIDDEN_RECIPIENTS`` are flagged ``hidden`` and left out, unless no other recipient is left.
    """
    hidden_failed = []
    if settings.hidden_recipients:
        for r in recipients:
            if is_hidden_recipient(r['to']):
                r['hidden'] = True
        visible = [r for r in recipients if not r.get('hidden')]
        if visible:
            hidden_failed = [r for r in recipients if r.get('hidden') and _rcpt_rank(r) > 1]
            recipients = visible
    worst = max(recipients, key=_rcpt_rank)
    rank = _rcpt_rank(worst)
    code = (worst.get('status') or {}).get('code')
    if code == 'expired':
        code = 'bounced'
    if code in _KNOWN_STATUSES:
        m['status'] = dict(code=code, message=(worst.get('status') or {}).get('message') or '')
    elif rank == 2:
        # a recipient without a known status (e.g. Exchange Online "getting status"): the message is not done yet
        m['status'] = dict(code='unknown', message=(worst.get('status') or {}).get('message') or '')
    # the delivery that represents the message: the worst one if something failed, else the last network delivery
    net = [r for r in recipients if _network_relay(r)]
    if rank > 1:
        primary = worst
    else:
        primary = net[-1] if net else recipients[-1]
    for k in ('dsn', 'delay', 'delays'):
        if primary.get(k) not in (None, ''):
            m[k] = primary[k]
    if rank > 1 or _network_relay(primary):
        # a failed delivery always shows its own relay (even "none"), never the archive copy that succeeded
        m['relay'] = dict(primary.get('relay') or {})
    elif net:
        m['relay'] = dict(net[-1].get('relay'))

    listed = _recipient_list(recipients)
    addresses = [x['mail_to'] if isinstance(x, dict) else x for x in listed]
    # aliases of the recipients shown, each under its own address (never one left over from another recipient)
    m['mail_to_alias'] = {x['mail_to']: x['mail_to_alias'] for x in listed if isinstance(x, dict)}
    m['multiple'] = len(addresses) > 1
    if m['multiple']:
        if len(addresses) > 1:
            counts = defaultdict(int)
            for r in recipients:
                counts[(r.get('status') or {}).get('code') or 'unknown'] += 1
            summary = ', '.join(f'{v} {k}' for k, v in sorted(counts.items(), key=lambda kv: -kv[1]))
            m['status']['message'] = (f'{len(addresses)} recipients: {summary}. ' + (m['status'].get('message') or '')).rstrip()
        # legacy JSON list: one entry per unique recipient, {mail_to, mail_to_alias} for an aliased one
        m['mail_to'] = json.dumps(listed)
    else:
        m['mail_to'] = addresses[0]
    if hidden_failed:
        # a failed hidden delivery (e.g. the archive copy) does not change the status, but must not go unnoticed
        notes = '; '.join(f"{r['to']}: {(r.get('status') or {}).get('code') or 'unknown'}" for r in hidden_failed)
        msg = m['status'].get('message') or ''
        m['status']['message'] = f'{msg} [hidden recipient {notes}]'.strip()


def build_documents(import_output: dict, convert_time=False) -> List[dict]:
    """Build all ``sent_mail`` documents; a message that fails is logged and skipped."""
    multiple_recipients = import_output['multiple_recipients']
    docs = []
    for key, msg in import_output['messages'].items():
        try:
            d = build_document(key, msg, multiple_recipients, convert_time=convert_time)
        except Exception:
            log.exception('Error while preparing message %s - skipping it', key)
            continue
        if d is not None:
            docs.append(d)
    return docs


def _reql_json_default(value):
    if isinstance(value, datetime):
        offset = value.utcoffset()
        if offset is None:
            raise TypeError('datetime without a time zone: %r' % value)
        minutes = int(offset.total_seconds()) // 60
        sign = '-' if minutes < 0 else '+'
        hours, minutes = divmod(abs(minutes), 60)
        return {'$reql_type$': 'TIME', 'epoch_time': value.timestamp(),
                'timezone': '%s%02d:%02d' % (sign, hours, minutes)}
    raise TypeError('cannot send %s to RethinkDB as JSON' % type(value).__name__)


def documents_as_reql_json(docs: List[dict]) -> str:
    """
    Encode documents as one JSON text for ``r.json()``; datetimes become ReQL TIME pseudo-types.

    The driver turns every dict, list and value of a query argument into a ReQL term object in pure Python, which
    took about 80 % of an import's CPU time; ``r.json(text)`` sends one string and the server stores the same data.
    Raises ``TypeError``/``ValueError`` for anything that is not plain JSON or an aware datetime.
    """
    return json.dumps(docs, default=_reql_json_default, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


async def save_documents(docs: List[dict], batch_size: int = None) -> Counter:
    """
    Upsert documents into ``sent_mail`` with batched ``insert(..., conflict='update')``. The thread fields
    (:mod:`mlp.threads`) are computed before and saved with the documents; other stored entries of their threads are
    updated after.
    """
    r, conn, r_q = await get_rethink()
    batch_size = batch_size or settings.import_batch_size
    totals = Counter()
    table = r.table('sent_mail')
    try:
        others = await threads.assign(docs)
        conflict = 'update'
    except Exception:
        log.exception('Threads: could not read the stored threads - computing them after the save')
        others = None
        keys = threads.prepare(docs)
        conflict = threads.conflict     # stored thread fields dropped: they wait in thread_pending

    async def _insert(chunk):
        try:
            data = r_q.json(documents_as_reql_json(chunk))
        except (TypeError, ValueError):
            data = chunk   # let the driver convert values plain JSON cannot hold
        res = await table.insert(data, conflict=conflict).run(conn, array_limit=settings.rethink_arr_limit)
        for k in ('inserted', 'replaced', 'unchanged', 'errors'):
            totals[k] += res.get(k, 0)
        if res.get('errors'):
            log.error('RethinkDB reported %d error(s) while saving messages, first: %s', res['errors'], res.get('first_error'))

    for i in range(0, len(docs), batch_size):
        chunk = docs[i:i + batch_size]
        try:
            await _insert(chunk)
        except Exception:
            log.exception('Batch insert of %d messages failed - retrying them one by one', len(chunk))
            for d in chunk:
                try:
                    await _insert([d])
                except Exception:
                    totals['errors'] += 1
                    log.exception('Could not save message %s - skipping it', d.get('id'))
    if others is not None:
        try:
            await threads.write(others)
            return totals
        except Exception:
            log.exception('Threads: could not update the other entries of the saved messages\' threads - '
                          'recomputing them')
            keys = {k for k in (message_key(d.get('message_id')) for d in docs) if k}
    try:
        await threads.refresh(keys)
    except Exception:
        log.exception('Threads: could not recompute the threads of %d saved messages', len(keys))
    return totals


async def import_mail_logs(files: List[str]):
    """Import the mail log files: parse, build the documents and save them."""
    log.info('Importing %s log file(s): %s', settings.mta, ', '.join(files))
    incremental = None
    if settings.parse_remember_position and settings.mta != 'postfix':
        log.warning('PARSE_REMEMBER_POSITION works with MTA=postfix only - reading all %s log files completely',
                    settings.mta)
    elif settings.parse_remember_position:
        from mlp.incremental import IncrementalImport
        incremental = IncrementalImport()
    if incremental is not None:
        import_output = incremental.run(files)
    else:
        import_output = await import_log(files)

    log.info('Converting %s log data into documents', settings.mta)
    docs = build_documents(import_output, convert_time=False)
    handoff_stubs = []
    if settings.merge_milter_handoff and settings.mta == 'postfix':
        handoff_stubs, st = await merge_milter_handoffs(docs, Lookup())
        if st['merged']:
            log.info('Milter hand-off: %d discarded reception(s) merged into the message injected again '
                     '(%d from earlier runs)', st['merged'], st['from_earlier_runs'])
    if settings.resolve_client_names:
        try:
            st = await resolve_client_names(docs)
            log.info('Reverse DNS: %d unknown client address(es), %d looked up, %d with a name',
                     st['addresses'], st['looked_up'], st['named'])
        except Exception:
            log.exception('Reverse DNS failed - importing without client names')
    log.info('Total of %d message entries, saving in batches of %d', len(docs), settings.import_batch_size)
    totals = await save_documents(docs)
    log.info('Saved: %d inserted, %d replaced, %d unchanged, %d errors',
             totals['inserted'], totals['replaced'], totals['unchanged'], totals['errors'])
    if handoff_stubs and not totals['errors']:
        try:
            await store_stubs(handoff_stubs)
        except Exception:
            totals['errors'] += 1
            log.exception('Could not move the merged milter receptions to the table %s', HANDOFF_STUB_TABLE)
    if incremental is not None:
        if totals['errors']:
            log.error('Not all messages were saved - the read positions are not updated, the next run reads '
                      'the same lines again')
        else:
            incremental.commit()


async def exchange_online_configured() -> bool:
    """The Exchange Online import is on and has tenants (in the panel or in the legacy tenants file)."""
    return settings.import_exchange_online and await exchange_online_has_tenants()


async def purge_exchange_online(host: str, delete: bool) -> Optional[datetime]:
    """The time of the oldest Exchange Online document of one tenant, or (``delete``) delete them all (a change of
    their ids, see mlp.exchange_online.migrate)."""
    from mlp.exchange_online import SERVICE
    r, conn, _ = await get_rethink()
    sel = r.table('sent_mail').filter({'host': host, 'service': SERVICE})
    if delete:
        keys = await threads.keys_of(sel)
        await sel.delete().run(conn)
        await threads.refresh(keys)
        return None
    oldest = await sel.min('timestamp').default(None).run(conn)
    t = (oldest or {}).get('timestamp') if isinstance(oldest, dict) else None
    if isinstance(t, str):
        t = datetime.fromisoformat(t.replace('Z', '+00:00'))
    return t


async def import_exchange_online():
    """The Exchange Online message trace (mlp.exchange_online) of the tenants of the panel and of the tenants file; its
    errors never stop the mail log import."""
    if not settings.import_exchange_online:
        if await exchange_online_has_tenants():
            log.info('Exchange Online: off (IMPORT_EXCHANGE_ONLINE=false)')
        return
    from mlp import exo_tenants
    try:
        panel, broken = await exo_tenants.load_panel()
    except Exception as e:
        # without the panel's list the run could drop the state of its tenants: skip Exchange Online this time
        log.error('Exchange Online: cannot read the tenants of the panel (%s) - skipped in this run', e)
        return
    try:
        from mlp.exchange_online import run_import
        await run_import(save_documents, purge=purge_exchange_online, panel=panel, broken=broken,
                         report=exo_tenants.save_status)
    except Exception:
        log.exception('Exchange Online import failed')


async def exchange_online_has_tenants() -> bool:
    if settings.exchange_online_config and os.path.exists(settings.exchange_online_config):
        return True
    try:
        from mlp import exo_tenants
        return await exo_tenants.configured()
    except Exception:
        return False


async def apply_panel_settings():
    """Values set in the administration panel (2.8) apply from the start of every run (see mlp.config_store)."""
    from mlp import config_store, parser
    try:
        changed = await config_store.refresh(force=True)
    except Exception as e:
        log.error('Could not read the settings stored in the panel (%s) - using env / defaults', e)
        return
    if changed:
        parser.set_regex_overrides()    # MTA or parser patterns may have changed


async def backfill_threads():
    """Threads of the entries saved before 2.8 or left over by an interrupted run (mlp.threads); never fatal."""
    try:
        await threads.backfill()
    except Exception:
        log.exception('Threads: computing the related entries failed - the next run tries again')


async def main():
    lock_created = False
    await apply_panel_settings()
    if settings.mail_log_timestamp_convert_requested:
        log.warning('MAIL_LOG_TIMESTAMP_CONVERT is ignored since 2.5.2 (it slowed the import down several hundred '
                    'times; the web UI formats the times itself) - remove it from .env')
    try:
        if settings.gui_refresh_block:
            log.info('Blocking GUI updates while processing')
            os.makedirs(os.path.dirname(lockfile), exist_ok=True)
            with open(lockfile, "w"):
                pass
            lock_created = True

        r, conn, r_q = await get_rethink()

        """housekeeping from old logs"""
        housekeeping_days = _housekeeping_days()
        if housekeeping_days is not None:
            log.info('Start housekeeping')
            try:
                hk_result = await housekeeping(housekeeping_days)
                log.info('Finished housekeeping')
                if hk_result['status'] == 'true':
                    log.info('Housekeeping has successfully deleted %d messages older then %d day(s)', hk_result['deleted'], housekeeping_days)
                else:
                    log.info('Housekeeping has deleted NOTHING. There are no emails %d day(s) ago or something went wrong.', housekeeping_days)
            except Exception:
                log.exception('Housekeeping failed - continuing with the import')
        else:
            log.info('Housekeeping is not configured so there will be no deletion of old data! Pay attention to the disk space!')

        files = resolve_log_files()
        try:
            if files:
                await import_mail_logs(files)
            elif await exchange_online_configured():
                log.info('No mail log files found (MAIL_LOG_PATH=%s, MAIL_LOG_FILENAME=%s) - importing Exchange Online '
                         'only', settings.mail_log_path, settings.mail_log_filename)
            else:
                log.error('No log files found (MAIL_LOG_PATH=%s, MAIL_LOG_FILENAME=%s)', settings.mail_log_path,
                          settings.mail_log_filename)
        finally:
            # after the mail logs (a long catch-up of a tenant never delays them), also when they failed
            await import_exchange_online()
        await backfill_threads()
        log.info('Finished!')
    finally:
        await close_rethink()
        if lock_created:
            log.info('Unblocking GUI updates')
            try:
                os.remove(lockfile)
            except FileNotFoundError:
                pass
