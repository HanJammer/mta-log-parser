"""
Logs of email-oauth2-proxy (https://github.com/simonrob/email-oauth2-proxy), read next to the postfix logs.

The proxy sits between mail clients (Thunderbird, a postfix relay, ...) and a provider that only accepts OAuth 2.0
(Microsoft 365, Gmail): clients log in with a password, the proxy logs in to the provider with a token and then passes
the session through. With ``--debug`` it logs every command and reply of a session, which is what this module reads:

* each SMTP transaction (``MAIL FROM`` ... end of data) becomes a ``sent_mail`` document: the account the proxy logged
  in with (``sasl_username``), the client, the provider's server (``relay``), the recipients with the reply to each
  ``RCPT TO``, and the status from the provider's reply to the message (2xx ``sent``, 4xx ``deferred``, 5xx
  ``bounced``); ``message_id`` comes from the ``Message-ID`` header or from the provider's ``250 ... <id>`` reply;
* a refused login (SMTP ``535``, IMAP ``NO``, POP ``-ERR`` sent to the client) becomes a ``reject`` record like a failed
  SASL login of postfix, with the reason the provider gave and the proxy's own account error if there is one;
* the proxy's account errors (token refresh failed, missing password, ...) that are not followed by a refused login
  (the proxy runs without ``--debug``) become ``reject`` records of their own.

Message content is never stored: the proxy patched with ``--redact-content`` logs only its size and ``Message-ID``
(``--> [ Message content removed from proxy log: 491 bytes; Message-ID: <id> ]``), with
``--redact-content-keep-subject`` also the ``Subject`` header (``...; Subject: <as sent> ]``); from an unpatched proxy only the
``Message-ID`` and ``Subject`` headers of the first chunk are taken and the content lines are replaced in the document.
IMAP and POP sessions are followed only until they log in.

Lines are recognised by their content (``SMTP (<client>-{<local>}-<server>[; <account>]) ...``), whatever the syslog
program name is. When the proxy runs in a container without ``/dev/log`` every line reaches syslog twice (stdout with the
proxy's own timestamp, stderr without it); the second copy is dropped.

Each proxy is told apart by its host and syslog program name (the container's log tag): several proxies on one host are
followed separately. That name, mapped by ``OAUTH2_PROXY_NAMES`` (``settings.oauth2_proxy_names``), is the documents'
``service`` (``<name>`` for SMTP, ``<name>/imap``, ``<name>/pop``).
"""
import codecs
import fnmatch
import hashlib
import json
import logging
import re
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

from mlp import settings
from mlp.objects import PostfixLog, PostfixMessage

log = logging.getLogger(__name__)

SERVICE = 'oauth2-proxy'
"""The service of a proxy whose lines carry no syslog program name"""
KEY_PREFIX = 'oauth2-proxy|'
"""Prefix of the incremental import's pending entries that belong to this module"""

DEDUP_WINDOW = timedelta(seconds=60)
"""How long a line is remembered to recognise its second copy (the two copies are written within milliseconds)"""
ACCOUNT_ERROR_WINDOW = timedelta(seconds=120)
"""An account error and the refused login it caused are this close (the proxy blocks while it asks for a token)"""
DEDUP_KEY_LENGTH = 2000
"""The two copies of a long line are cut at different places by syslog (their prefixes differ): compare the start"""
HEADER_LIMIT = 65536
MAX_LINE_TEXT = 2000
"""Longer log lines (EHLO replies, cut content) are shortened in the document"""

# one or more "2026-12-08 08:37:52: " (the proxy's own timestamp; two when stdout writes interleave)
_STAMP = re.compile(r'(?:\d{4}-\d\d-\d\d \d\d:\d\d:\d\d:\s?)+')
# "SMTP ([::ffff:192.0.2.28]:55124-{[::ffff:192.0.2.2]:587}-smtp.example.com:587; user@example.com) --> b'...'"
_SESSION = re.compile(r'(SMTP|IMAP|POP) \((\S+?)(?:-\{(\S+?)\}-(\S+?))?(?:; ([^)]*))?\)( *)(.*)$', re.S)
_ACCEPT = re.compile(r'Accepting new connection from (\S+) to (SMTP|IMAP|POP) server at ')
_ACCOUNT = re.compile(r'\baccount (\S+?)(?=[:,]?\s|[:.,]?$|\s\()')
_URL = re.compile(r'https?://\S+')
_REPLY = re.compile(r'^(\d{3})([ -])(.*)$')
_DSN = re.compile(r'^([245]\.\d{1,3}\.\d{1,3})\b')
_ADDR = re.compile(r'<([^>]*)>')
_SIZE = re.compile(r'\bSIZE=(\d+)', re.I)
_BDAT = re.compile(r'^BDAT\s+(\d+)(\s+LAST)?\s*$', re.I)
_REDACTED = re.compile(r'^\[ Message content removed from proxy log: (\d+) bytes(?:; Message-ID: (.*?))?(?:; Subject: (.*?))?'
                       r'( \(incomplete\))? \]$')
_SMTP_COMMANDS = ('EHLO', 'HELO', 'MAIL', 'RCPT', 'DATA', 'BDAT', 'RSET', 'QUIT', 'NOOP', 'AUTH', 'STARTTLS', 'VRFY',
                  'EXPN', 'HELP', 'XCLIENT', 'XFORWARD', 'ETRN', '[[')
_IMAP_POP_COMMANDS = ('CAPABILITY', 'ID', 'AUTHENTICATE', 'LOGIN', 'STARTTLS', 'NOOP', 'LOGOUT', 'USER', 'PASS', 'APOP',
                      'AUTH', 'CAPA', 'STLS', 'QUIT', '[[')
"""Client data that starts otherwise is not stored (content of a session whose start was not read, a lost reply)"""
_KEPT = '[ mlp content '
"""Marker that replaces the content lines of an unpatched proxy in the incremental import's saved lines"""
_DOCKER_ID = re.compile(r'-[0-9a-f]{12}$')
"""A container id at the end of a log tag (``{{.Name}}-{{.ID}}``): it changes with every new container"""
_LIFECYCLE = ('Initialising Email OAuth', 'Stopping Email OAuth')
"""The proxy (re)starts or stops: its open sessions are gone"""
_ACCOUNT_ERRORS = (
    'Caught exception while requesting OAuth 2.0 credentials for account', 'Retrying login due to exception',
    'No password provided for account', 'Proxy config file entry missing for account', 'Invalid password to decrypt',
    'Authorisation result error for account', 'No `oauth2_flow` value specified for account',
    'Please visit the following URL to authenticate account', 'Error refreshing access token for account',
    'Error requesting access token for account',
)


def candidate(line: str) -> bool:
    """Cheap test before the syslog header is parsed: could this be a proxy line?"""
    return ('SMTP (' in line or 'IMAP (' in line or 'POP (' in line or ' account' in line or 'new connection' in line
            or 'Email OAuth' in line)


def service_name(program: str) -> str:
    """
    The ``service`` of a proxy's documents: the first ``OAUTH2_PROXY_NAMES`` entry whose pattern matches the syslog
    program name, else the program name without a trailing container id.
    """
    if not program:
        return SERVICE
    name = _names.get(program)
    if name is None:
        low = program.lower()
        name = next((n for pattern, n in settings.oauth2_proxy_names if fnmatch.fnmatchcase(low, pattern)), None)
        name = _names[program] = name or _DOCKER_ID.sub('', program) or SERVICE
    return name


_names: Dict[str, str] = {}
"""program -> service name (cleared by :class:`ProxyLogParser`, the settings may change between imports in tests)"""


def _bytes(text: str) -> bytes:
    """The data of a logged ``b'...'`` (a Python bytes repr, possibly cut off by syslog)."""
    if len(text) >= 3 and text[0] == 'b' and text[1] in '\'"':
        body = text[2:-1] if text.endswith(text[1]) and len(text) > 3 else text[2:]
        if body.endswith('\\') and not body.endswith('\\\\'):
            body = body[:-1]
        try:
            return codecs.escape_decode(body.encode('latin-1', 'backslashreplace'))[0]
        except (ValueError, UnicodeError):
            return body.encode('utf-8', 'replace')
    return text.encode('utf-8', 'replace')


def _ip(address: str) -> str:
    """``[::ffff:192.0.2.28]:55124`` -> ``192.0.2.28``; ``[2001:db8::1]:587`` -> ``2001:db8::1``"""
    host = address.rsplit(':', 1)[0] if address.count(':') and not address.endswith(']') else address
    host = host.strip('[]')
    return host[7:] if host.lower().startswith('::ffff:') and '.' in host else host


def _kib(n: Optional[int]) -> Optional[float]:
    return round(n / 1024, 2) if n is not None else None


def _code(reply_code: str) -> str:
    return {'2': 'sent', '4': 'deferred', '5': 'bounced'}.get(reply_code[:1], 'unknown')


def _clip(text: str, n: int = MAX_LINE_TEXT) -> str:
    return text if len(text) <= n else text[:n] + '\u2026'


class _Tx:
    """One SMTP transaction: MAIL FROM ... reply to the end of data."""

    def __init__(self, ts: datetime, index: int, mail_from: str, size: Optional[int]):
        self.ts = ts
        self.index = index
        self.mail_from = mail_from
        self.size = size
        self.rcpts: List[dict] = []
        self.mail_reply: Optional[Tuple[str, str]] = None
        self.data_reply: Optional[Tuple[str, str, datetime]] = None
        self.message_id = ''
        self.subject = ''
        self.content_bytes = 0
        self.incomplete = False
        self.lines: List[Tuple[datetime, str]] = []


class _Session:
    def __init__(self, proto: str, host: str, program: str, client: str, ts: datetime):
        self.proto = proto
        self.host = host
        self.program = program
        self.client = client
        self.started = ts
        self.server = ''
        self.account = ''
        self.authenticated = False
        self.auth_attempt = ''
        self.method = ''
        self.auth_server_error = ''
        self.queue: List[tuple] = []
        self.partial = ''
        self.tx: Optional[_Tx] = None
        self.tx_count = 0
        self.in_content = False
        self.end_pending = False
        """A 354 was sent: the next reply answers the end of the message"""
        self.content_lines = 0
        self.lines: List[Tuple[datetime, str]] = []
        """Lines of the session not yet part of a document (connection, login)"""
        self.raw: List[str] = []
        """Accepted raw log lines while the session is open (incremental import)"""
        self.last = ts


class ProxyLogParser:
    """
    Follows proxy sessions line by line and adds documents to ``messages`` (the importer's ``PostfixMessage`` dict,
    keyed ``"<host>:<queue_id>"``). :meth:`finish` flushes what is still open at the end of the lines read.
    """

    def __init__(self, messages: Dict[str, PostfixMessage], stats=None, tracking: bool = False):
        self.messages = messages
        self.stats = stats if stats is not None else {}
        self.tracking = tracking
        self.sessions: Dict[Tuple[str, str, str], _Session] = {}
        """(host, program, client) -> open session"""
        self._seen: Dict[Tuple[str, str, str], list] = {}
        self._seen_checked: Optional[datetime] = None
        self._errors: Dict[Tuple[str, str], List[list]] = {}
        """(host, program) -> [[ts, account, text, raw line]] account errors not yet tied to a login"""
        _names.clear()
        self._replaying = False
        self._newest: Optional[datetime] = None
        """Time of the newest proxy line read (the clock for account errors that are still waiting for their login)"""

    # ------------------------------------------------------------------------------------------------------------
    def _count(self, key: str, n: int = 1):
        self.stats[key] = self.stats.get(key, 0) + n

    def feed(self, dtime: Optional[datetime], host: str, rest: str, line: str, program: str = '') -> bool:
        """One syslog line (``rest`` = text after ``program[pid]: ``). False if it is not a proxy line."""
        m = _STAMP.match(rest)
        stamped = m is not None
        # (interleaved copies may leave a space before the text)
        text = (rest[m.end():] if stamped else rest).lstrip(' ')
        kind = self._kind(text)
        if kind is None:
            return False
        if dtime is None:
            return True
        self._count('proxy_lines')
        if self._newest is None or dtime > self._newest:
            self._newest = dtime
        if not self._replaying and not self._first_copy(host, program, text, stamped, dtime):
            self._count('proxy_duplicate_lines')
            return True
        if kind == 'session':
            self._session_line(dtime, host, program, text, line)
        elif kind == 'accept':
            self._accept(dtime, host, program, text, line)
        elif kind == 'account':
            self._account_error(dtime, (host, program), text, line)
        elif kind == 'lifecycle':
            for key in [k for k in self.sessions if k[0] == host and k[1] == program]:
                self._close(self.sessions.pop(key), dtime)
        return True

    @staticmethod
    def _kind(text: str) -> Optional[str]:
        if text.startswith(('SMTP (', 'IMAP (', 'POP (')):
            return 'session'
        if text.startswith('Accepting new connection from '):
            return 'accept'
        if text.startswith('New incoming connection to '):
            return 'ignore'
        if text.startswith(_ACCOUNT_ERRORS):
            return 'account'
        if text.startswith(_LIFECYCLE):
            return 'lifecycle'
        return None

    def _first_copy(self, host: str, program: str, text: str, stamped: bool, dtime: datetime) -> bool:
        """
        True unless the line is the second copy of a line read before. Each copy goes to its own stream (with or
        without the proxy's timestamp); a line is new while its stream has seen it more often than the other one.
        """
        # a digest, not the text: the state of the incremental import must not hold message content
        key = (host, program, hashlib.blake2b(text[:DEDUP_KEY_LENGTH].encode('utf-8', 'replace'), digest_size=12).hexdigest())
        e = self._seen.get(key)
        if e is None:
            e = self._seen[key] = [0, 0, dtime]
        i = 0 if stamped else 1
        e[i] += 1
        if dtime > e[2]:
            e[2] = dtime
        if self._seen_checked is None or dtime - self._seen_checked > DEDUP_WINDOW:
            limit = dtime - DEDUP_WINDOW
            self._seen = {k: v for k, v in self._seen.items() if v[2] >= limit}
            self._seen_checked = dtime
        return e[i] > e[1 - i]

    # ------------------------------------------------------------------------------------------------------------
    def _accept(self, dtime, host, program, text, line):
        m = _ACCEPT.match(text)
        if m is None:
            return
        client, proto = m.groups()
        key = (host, program, client)
        old = self.sessions.pop(key, None)
        if old is not None:
            self._close(old, dtime)
        s = self.sessions[key] = _Session(proto, host, program, client, dtime)
        self._count('proxy_sessions')
        self._keep(s, line)
        s.lines.append((dtime, _clip(text)))

    def _session_line(self, dtime, host, program, text, line):
        m = _SESSION.match(text)
        if m is None:
            return
        proto, client, _local, server, account, indent, rest = m.groups()
        if server is None:
            # without --debug the prefix holds the local address only: no session to follow
            if '[ Successfully authenticated' in rest and account:
                self._login_ok((host, program), dtime, account)
            return
        key = (host, program, client)
        s = self.sessions.get(key)
        if s is None:
            # a session whose start was not read (file rotated, first import, forgotten): an IMAP/POP session is taken
            # as logged in (nothing to read), an SMTP session as logged in if the line names the account
            s = self.sessions[key] = _Session(proto, host, program, client, dtime)
            if proto != 'SMTP' or account:
                s.authenticated = True
        s.server = server
        s.last = dtime
        if account:
            s.account = account
        if len(indent) > 1:
            # the proxy's own exchange with the server (before the login): only an error explains a refused login
            if not s.authenticated and rest.startswith('<-- b'):
                reply = _bytes(rest[4:]).decode('utf-8', 'replace').strip()
                if reply[:1] == '5' or (s.proto == 'IMAP' and ' NO ' in reply) or reply.startswith('-ERR'):
                    s.auth_server_error = _clip(reply.replace('\r\n', ' '), 300)
            self._keep(s, line)
            return
        if rest.startswith(('--> [ Client disconnected', '<-- [ Server disconnected')):
            s.lines.append((dtime, rest))
            self._close(self.sessions.pop(key), dtime)
            return
        if s.authenticated and s.proto != 'SMTP':
            return
        self._keep(s, line)
        if rest.startswith('[ Successfully authenticated'):
            self._authenticated(s)
            s.lines.append((dtime, _clip(rest)))
            self._login_ok((host, program), dtime, s.account)
            if s.proto != 'SMTP':
                self._forget(s)
            return
        if rest.startswith('--> '):
            self._client_data(s, dtime, rest[4:])
        elif rest.startswith('<-- '):
            self._server_reply(s, dtime, rest[4:])
        elif rest.startswith('[') and s.proto == 'SMTP' and s.tx is None:
            s.lines.append((dtime, _clip(rest)))

    @staticmethod
    def _authenticated(s: _Session):
        if not s.authenticated:
            s.authenticated = True
            s.queue = []
            s.method = s.auth_attempt
            s.auth_attempt = ''

    def _keep(self, s: _Session, line: str):
        if self.tracking:
            s.raw.append(line)

    def _forget(self, s: _Session):
        """An IMAP/POP session after its login: nothing more to read, nothing to keep."""
        s.raw = []
        s.lines = []

    # ------------------------------------------------------------------------------------------------------------
    def _client_data(self, s: _Session, dtime, data: str):
        if s.proto != 'SMTP':
            if not s.authenticated and data.startswith('b'):
                cmd = _bytes(data).decode('utf-8', 'replace').strip()
                parts = cmd.split(None, 2)
                verb = (parts[1] if s.proto == 'IMAP' and len(parts) > 1 else parts[0] if parts else '').upper()
                if verb in ('LOGIN', 'AUTHENTICATE', 'AUTH', 'USER', 'PASS', 'APOP'):
                    s.auth_attempt = verb
                if verb.startswith(_IMAP_POP_COMMANDS) or cmd.startswith('[['):
                    s.lines.append((dtime, '--> ' + _clip(data, 300)))
                else:
                    self._not_stored(s, dtime, cmd)
            return
        if data.startswith('['):
            r = _REDACTED.match(data)
            if r is not None and s.tx is not None:
                s.tx.size = int(r.group(1))
                if r.group(2):
                    s.tx.message_id = r.group(2).strip()
                if r.group(3):
                    s.tx.subject = r.group(3).strip()  # --redact-content-keep-subject (encoded words decoded later)
                s.tx.incomplete = bool(r.group(4))
                s.in_content = False
                s.tx.lines.append((dtime, '--> ' + data))
            elif data.startswith(_KEPT) and s.tx is not None:
                self._kept_content(s, data)
            return
        if not data.startswith('b'):
            return
        if s.in_content:
            self._content(s, dtime, data)
            return
        payload = _bytes(data).decode('utf-8', 'replace')
        if not payload.lstrip().upper().startswith(_SMTP_COMMANDS):
            self._not_stored(s, dtime, payload)
            return
        for cmd in payload.split('\r\n'):
            if not cmd:
                continue
            upper = cmd.upper()
            if upper.startswith('MAIL FROM:'):
                if s.tx is not None:
                    self._finish_tx(s, dtime)
                m = _ADDR.search(cmd)
                size = _SIZE.search(cmd)
                s.tx_count += 1
                s.tx = _Tx(dtime, s.tx_count, m.group(1) if m else cmd[10:].strip(), int(size.group(1)) if size else None)
                # the lines since the previous transaction (connection, login, RSET ...) go with this one
                s.tx.lines, s.lines = s.lines, []
                if s.authenticated:
                    s.queue.append(('MAIL',))
            elif s.tx is not None and upper.startswith('RCPT TO:'):
                m = _ADDR.search(cmd)
                s.tx.rcpts.append(dict(to=m.group(1) if m else cmd[8:].strip(), reply=None))
                if s.authenticated:
                    s.queue.append(('RCPT', len(s.tx.rcpts) - 1))
            elif upper == 'DATA':
                if s.authenticated:
                    s.queue.append(('DATA',))
            elif _BDAT.match(cmd):
                if s.authenticated:
                    s.queue.append(('BDAT', bool(_BDAT.match(cmd).group(2))))
                # the chunk follows the command (an unpatched proxy logs it, a patched one logs its size at the end)
                s.in_content = True
                s.content_lines = 0
                break
            elif upper == 'RSET':
                if s.tx is not None:
                    self._finish_tx(s, dtime)
                if s.authenticated:
                    s.queue.append(('RSET',))
            elif upper.startswith('AUTH') and not s.authenticated:
                s.auth_attempt = cmd.split()[1].upper() if len(cmd.split()) > 1 else 'AUTH'
            elif s.authenticated:
                s.queue.append(('OTHER',))
        (s.tx.lines if s.tx is not None else s.lines).append((dtime, '--> ' + _clip(data)))

    def _not_stored(self, s: _Session, dtime, payload: str):
        """Client data that is no command: only its size goes into the document, nothing into the saved state."""
        target = s.tx.lines if s.tx is not None else s.lines
        target.append((dtime, f'--> [ {len(payload.encode("utf-8"))} bytes of client data, not stored ]'))
        if self.tracking and s.raw:
            s.raw.pop()

    def _content(self, s: _Session, dtime, data: str):
        """A content chunk logged by an unpatched proxy: take two headers, keep the size, never the text."""
        tx = s.tx
        raw = _bytes(data)
        if tx is not None:
            if tx.content_bytes == 0 and s.content_lines == 0:
                self._headers(tx, raw)
            tx.content_bytes += len(raw)
            if s.content_lines == 0:
                tx.lines.append((dtime, '--> [ message content, not stored ]'))
        s.content_lines += 1
        if self.tracking and not self._replaying and s.raw:
            # the incremental import keeps a marker instead of the content
            s.raw[-1] = self._kept_marker(s.raw[-1], data, tx)

    @staticmethod
    def _kept_marker(line: str, data: str, tx: Optional[_Tx]) -> str:
        head = line[:len(line) - len(data)] if line.endswith(data) else line[:line.find(' --> ') + 5]
        info = dict(n=tx.content_bytes if tx else 0, id=tx.message_id if tx else '', s=tx.subject if tx else '')
        return head + _KEPT + json.dumps(info, ensure_ascii=False) + ' ]'

    def _kept_content(self, s: _Session, data: str):
        try:
            info = json.loads(data[len(_KEPT):-2])
        except ValueError:
            return
        s.in_content = True
        if s.content_lines == 0:
            s.tx.lines.append((s.last, '--> [ message content, not stored ]'))
        s.content_lines += 1
        s.tx.content_bytes = info.get('n') or 0
        s.tx.message_id = s.tx.message_id or info.get('id') or ''
        s.tx.subject = s.tx.subject or info.get('s') or ''

    @staticmethod
    def _headers(tx: _Tx, raw: bytes):
        head = raw[:HEADER_LIMIT].split(b'\r\n\r\n', 1)[0].decode('utf-8', 'replace')
        head = re.sub(r'\r\n[ \t]+', ' ', head)
        for h in head.split('\r\n'):
            name, sep, value = h.partition(':')
            if not sep:
                continue
            name = name.strip().lower()
            if name == 'message-id' and not tx.message_id:
                tx.message_id = value.strip()
            elif name == 'subject' and not tx.subject:
                tx.subject = value.strip()

    # ------------------------------------------------------------------------------------------------------------
    def _server_reply(self, s: _Session, dtime, data: str):
        if not data.startswith('b'):
            return
        text = _bytes(data).decode('utf-8', 'replace')
        if s.proto != 'SMTP':
            self._imap_pop_reply(s, dtime, text, data)
            return
        (s.tx.lines if s.tx is not None else s.lines).append((dtime, '<-- ' + _clip(data)))
        if s.in_content:
            # the reply to the end of the data (an unpatched proxy logs no end marker)
            s.in_content = False
        lines = (s.partial + text).split('\r\n')
        s.partial = lines.pop() if lines and lines[-1] else ''
        if s.partial and len(s.partial) > 4096:
            s.partial = ''
        reply = []
        for ln in lines:
            m = _REPLY.match(ln)
            if m is None:
                continue
            reply.append(m.group(3))
            if m.group(2) == ' ':
                self._reply(s, dtime, m.group(1), ' '.join(reply).strip())
                reply = []

    def _reply(self, s: _Session, dtime, code: str, text: str):
        full = f'{code} {text}'
        if code == '354':
            # the content follows, whatever the state of the session (the rule the --redact-content patch uses too)
            s.in_content = True
            s.end_pending = True
            s.content_lines = 0
            for i, item in enumerate(s.queue):
                if item[0] == 'DATA':
                    del s.queue[:i + 1]
                    break
            return
        if s.end_pending:
            s.end_pending = False
            s.in_content = False
            if s.tx is not None:
                s.tx.data_reply = (code, full, dtime)
                self._finish_tx(s, dtime)
            return
        if not s.authenticated:
            if code == '235':
                self._authenticated(s)
            elif code.startswith('5') and s.auth_attempt:
                self._auth_failure(s, dtime, full)
            elif s.tx is not None and code[:1] in '45' and s.tx.data_reply is None:
                # a command refused before any login (e.g. "530 5.7.57 Client not authenticated to send mail")
                s.tx.data_reply = (code, full, dtime)
            return
        if not s.queue:
            return
        item = s.queue.pop(0)
        tx = s.tx
        what = item[0]
        if what == 'MAIL' and tx is not None:
            tx.mail_reply = (code, full)
            if not code.startswith('2'):
                tx.data_reply = (code, full, dtime)
        elif what == 'RCPT' and tx is not None and item[1] < len(tx.rcpts):
            tx.rcpts[item[1]]['reply'] = (code, full, dtime)
        elif what == 'DATA' and tx is not None:
            if tx.data_reply is None:
                tx.data_reply = (code, full, dtime)
            self._finish_tx(s, dtime)
        elif what == 'BDAT' and tx is not None:
            s.in_content = False
            if not code.startswith('2') or item[1]:
                tx.data_reply = (code, full, dtime)
                self._finish_tx(s, dtime)

    def _imap_pop_reply(self, s: _Session, dtime, text: str, data: str):
        if s.authenticated or not s.auth_attempt:
            return
        for ln in text.split('\r\n'):
            parts = ln.split(None, 2)
            failed = (s.proto == 'IMAP' and len(parts) >= 2 and parts[0] != '*' and parts[1].upper() in ('NO', 'BAD')) \
                or (s.proto == 'POP' and ln.startswith('-ERR'))
            if failed:
                s.lines.append((dtime, '<-- ' + _clip(data, 300)))
                self._auth_failure(s, dtime, ln.strip())
                return

    # ------------------------------------------------------------------------------------------------------------
    def _account_error(self, dtime, stream: Tuple[str, str], text, line):
        m = _ACCOUNT.search(text)
        account = m.group(1).strip('`\'"') if m else ''
        text = _clip(_URL.sub('<URL>', text), 500)
        self._errors.setdefault(stream, []).append([dtime, account, text, line])
        self._count('proxy_account_errors')

    def _take_error(self, stream: Tuple[str, str], dtime: datetime, account: str = '',
                    same_only: bool = False) -> Optional[list]:
        """
        The latest account error of the proxy ``stream`` (host, program) shortly before ``dtime`` (removed from the
        waiting ones): of ``account`` if there is one, else (unless ``same_only``) of any account.
        """
        errors = self._errors.get(stream)
        if not errors:
            return None
        recent = [i for i in range(len(errors)) if timedelta(0) <= dtime - errors[i][0] <= ACCOUNT_ERROR_WINDOW]
        same = [i for i in recent if account and errors[i][1].lower() == account.lower()]
        if same:
            return errors.pop(same[-1])
        if recent and not same_only:
            return errors.pop(recent[-1])
        return None

    def _login_ok(self, stream: Tuple[str, str], dtime: datetime, account: str):
        # an error the proxy recovered from (e.g. "Retrying login ...") is not a refused login
        while self._take_error(stream, dtime, account, same_only=True) is not None:
            pass

    def _auth_failure(self, s: _Session, dtime, reply: str):
        error = self._take_error((s.host, s.program), dtime, s.account)
        reason = reply
        if s.auth_server_error and s.auth_server_error not in reply:
            reason += f' (server: {s.auth_server_error})'
        if error is not None and error[2][:40] not in reply:
            reason += f' [{error[2]}]'
        account = s.account or (error[1] if error else '')
        lines = list(s.lines)
        s.lines = []
        if error is not None:
            lines.insert(0, (error[0], error[2]))
            if self.tracking and s.raw:
                # replaying the session (next run) needs the error again: it travels with the session's lines
                s.raw.insert(len(s.raw) - 1, error[3])
        qid = self._qid(s.host, s.client, s.started, f'auth{dtime.isoformat()}')
        msg = self._message(s.host, qid, dtime, lines or [(dtime, reply)])
        msg.merge(dict(
            client=dict(host='unknown', ip=_ip(s.client)), sasl_method=s.auth_attempt.lower(), sasl_username=account,
            service=self._service(s.proto, s.program), relay=self._relay(s.server),
            status=dict(code='reject', message=f'{s.proto} login refused by the proxy: {reason}'),
        ))
        s.auth_attempt = ''
        s.auth_server_error = ''
        self._count('proxy_login_failures')

    # ------------------------------------------------------------------------------------------------------------
    @staticmethod
    def _service(proto: str, program: str) -> str:
        name = service_name(program)
        return name if proto == 'SMTP' else f'{name}/{proto.lower()}'

    @staticmethod
    def _relay(server: str) -> dict:
        host, _, port = (server or '').rpartition(':')
        if not host:
            host, port = server or '', ''
        return dict(host=host, ip='', port=port)

    @staticmethod
    def _qid(host: str, client: str, started: datetime, extra: str) -> str:
        return hashlib.md5(f'{host}|{client}|{started.isoformat()}|{extra}'.encode('utf-8')).hexdigest().upper()[:11]

    def _message(self, host: str, qid: str, ts: datetime, lines: List[Tuple[datetime, str]]) -> PostfixMessage:
        key = f'{host}:{qid}' if host else qid
        msg = PostfixMessage(timestamp=ts, queue_id=qid, host=host or '')
        msg.lines = [PostfixLog(timestamp=t, queue_id=qid, message=text) for t, text in lines]
        self.messages[key] = msg
        return msg

    def _finish_tx(self, s: _Session, dtime: datetime, final: bool = True):
        """Turn the session's current transaction into a document (``final=False``: provisional, it goes on)."""
        tx = s.tx
        if tx is None:
            return
        if final:
            s.tx = None
            s.in_content = False
        qid = self._qid(s.host, s.client, s.started, f'tx{tx.index}')
        relay = self._relay(s.server)
        lines = list(tx.lines)
        msg = self._message(s.host, qid, tx.ts, lines or [(tx.ts, f'MAIL FROM:<{tx.mail_from}>')])
        data = tx.data_reply
        end = data[2] if data else dtime
        delay = round((end - tx.ts).total_seconds(), 2) if final else None
        if data is not None:
            status = dict(code=_code(data[0]), message=data[1])
        elif not final:
            status = dict(code='unknown', message='transaction in progress at the end of the log read so far')
        elif tx.incomplete:
            status = dict(code='deferred', message='the client closed the connection during the message content')
        else:
            status = dict(code='unknown', message='no reply to the end of the message in the log')
        mail_failed = tx.mail_reply is not None and not tx.mail_reply[0].startswith('2')
        for r in tx.rcpts:
            reply = r.get('reply')
            if reply is not None and not reply[0].startswith('2') and not mail_failed:
                rs, rts = dict(code=_code(reply[0]), message=reply[1]), reply[2]
            else:
                rs, rts = dict(status), (data[2] if data else (reply[2] if reply else tx.ts))
            dsn = _DSN.match(rs['message'][4:]) if rs['message'][:3].isdigit() else None
            msg.add_recipient(dict(to=r['to'], orig_to='', status=rs, relay=dict(relay), dsn=dsn.group(1) if dsn else '',
                                   delay=delay, delays='', timestamp=rts))
        dsn = _DSN.match(status['message'][4:]) if status['message'][:3].isdigit() else None
        fields = dict(
            mail_from=tx.mail_from, client=dict(host='unknown', ip=_ip(s.client)), sasl_username=s.account,
            sasl_method=s.method.lower(), service=self._service(s.proto, s.program), relay=relay, status=status,
            message_id=tx.message_id or self._reply_id(data), subject=tx.subject,
            dsn=dsn.group(1) if dsn else '', delay=delay,
        )
        size = tx.size if tx.size is not None else (tx.content_bytes or None)
        if size is not None:
            fields['size'] = _kib(size)
        if tx.rcpts:
            fields['mail_to'] = tx.rcpts[-1]['to']
        msg.merge(fields)
        if final:
            self._count('proxy_messages')

    @staticmethod
    def _reply_id(data) -> str:
        """Microsoft 365 answers ``250 2.0.0 OK <message-id> [Hostname=...]``"""
        if data is None or not data[0].startswith('2'):
            return ''
        m = _ADDR.search(data[1])
        return f'<{m.group(1)}>' if m and '@' in m.group(1) else ''

    def _close(self, s: _Session, dtime: datetime):
        if s.tx is not None:
            if s.in_content:
                s.tx.incomplete = True
            self._finish_tx(s, dtime)
        s.raw = []

    # ------------------------------------------------------------------------------------------------------------
    def finish(self):
        """
        End of the lines of this run: open SMTP transactions get a provisional document (completed by a later run),
        account errors not tied to a login become records of their own (except the most recent ones while tracking:
        their login may follow in the next lines).
        """
        for s in self.sessions.values():
            if s.tx is not None:
                self._finish_tx(s, s.last, final=False)
        newest = self._newest
        for stream, errors in self._errors.items():
            keep = []
            for e in errors:
                if self.tracking and newest is not None and newest - e[0] <= ACCOUNT_ERROR_WINDOW:
                    keep.append(e)
                    continue
                self._standalone_error(stream, e)
            self._errors[stream] = keep

    def _standalone_error(self, stream: Tuple[str, str], e: list):
        host, program = stream
        dtime, account, text, _line = e
        qid = self._qid(host, account, dtime, 'account-error')
        msg = self._message(host, qid, dtime, [(dtime, text)])
        msg.merge(dict(sasl_username=account, service=service_name(program),
                       status=dict(code='reject', message=f'OAuth 2.0 account error: {text}')))
        self._count('proxy_account_error_records')

    # ------------------------------------------------------------------------------------------------------------
    def export(self) -> Dict[str, dict]:
        """Open sessions, recent account errors and the duplicate detection: pending entries of the incremental import."""
        out = {}
        for (host, program, client), s in self.sessions.items():
            if s.raw:
                out[f'{KEY_PREFIX}{host}|{program}|{client}'] = dict(lines=list(s.raw), last=s.last.isoformat())
        for (host, program), errors in self._errors.items():
            if errors:
                out[f'{KEY_PREFIX}errors|{host}|{program}'] = dict(lines=[e[3] for e in errors],
                                                                    last=errors[-1][0].isoformat())
        if self._seen:
            seen = [[h, p, t, v[0], v[1], v[2].isoformat()] for (h, p, t), v in self._seen.items() if v[0] != v[1]]
            if seen:
                last = max(v[2] for v in self._seen.values())
                out[f'{KEY_PREFIX}seen'] = dict(lines=[], seen=seen, last=last.isoformat())
        return out

    def restore(self, pending: Dict[str, dict], feed_line):
        """Continue from :meth:`export` of the previous run; ``feed_line`` feeds a raw line back through the importer."""
        seen = (pending.get(f'{KEY_PREFIX}seen') or {}).get('seen') or []
        for entry in seen:
            try:
                h, p, t, a, b, ts = entry
                self._seen[(h, p, t)] = [a, b, datetime.fromisoformat(ts)]
            except (TypeError, ValueError):
                continue  # also the 2.6.0 format without the program name
        self._replaying = True
        try:
            for key in sorted(k for k in pending if k.startswith(KEY_PREFIX) and k != f'{KEY_PREFIX}seen'):
                for line in pending[key].get('lines') or []:
                    try:
                        feed_line(line)
                    except Exception:
                        log.exception('Error while replaying a saved proxy log line, skipping it: %r', line[:500])
        finally:
            self._replaying = False
