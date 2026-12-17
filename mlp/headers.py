"""
Message header analysis: authentication results (SPF, DKIM, DMARC, compauth), spam verdicts (SCL, BCL, SFV) and the
delivery path from the ``Received`` headers, like Microsoft's Message Header Analyzer (``docs/DESIGN-v2.md``,
*Exchange Online message headers*).

Generic on purpose: it takes ``(name, value)`` pairs in the order of the message (top first) and knows nothing of
Microsoft Graph, so the mail logs can use it too. Every function tolerates garbage, folded values and missing parts:
what cannot be read is left out, nothing raises.
"""
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

Header = Tuple[str, str]

MAX_FIELD = 255
"""Longer values (host names, protocol texts) are shortened"""
MAX_HOPS = 50
"""More Received headers than this are a loop or garbage: the oldest ones are left out"""

_WS = re.compile(r'\s+')
_METHOD = re.compile(r'^([A-Za-z][\w-]*)\s*=\s*([A-Za-z][\w-]*)')
_PROP = re.compile(r'([A-Za-z][\w-]*(?:\.[A-Za-z][\w-]*)+|action|reason)\s*=\s*("(?:[^"\\]|\\.)*"|[^\s;]+)', re.I)
_PAIR = re.compile(r'([A-Za-z][A-Za-z0-9-]*)\s*:\s*([^;]*)')
_KEYWORDS = ('from', 'by', 'via', 'with', 'id', 'for')
_KEYWORD = re.compile(r'(?:^|\s)(from|by|via|with|id|for)\s+', re.I)
_TLS = re.compile(r'(?:version=|using\s+)(TLS\s*v?1[._]?[0-3]|SSLv?3)', re.I)
_IP = re.compile(r'\[?((?:\d{1,3}\.){3}\d{1,3}|[0-9a-f]*:[0-9a-f:.]+[0-9a-f])\]?', re.I)
_DATE = re.compile(r'(\d{1,2}\s+[A-Za-z]{3}\s+\d{2,4}\s+\d{1,2}:\d{2}(?::\d{2})?)(?:\.\d+)?\s*([+-]\d{4}|[A-Z]{1,5})?')


def clean(value) -> str:
    """A header value on one line: folding (CRLF + white space) and runs of white space become one space."""
    return _WS.sub(' ', str(value or '')).strip()


def _clip(text: str, n: int = MAX_FIELD) -> str:
    return text if len(text) <= n else text[:n] + '…'


def strip_comments(text: str) -> str:
    """``text`` without RFC 5322 comments (parentheses, nested, backslash escapes; an unclosed one runs to the end);
    quoted strings are kept as they are."""
    out, depth, quoted, escaped = [], 0, False, False
    for ch in text:
        if escaped:
            escaped = False
            if not depth:
                out.append(ch)
            continue
        if ch == '\\':
            escaped = True
            if not depth:
                out.append(ch)
            continue
        if quoted:
            out.append(ch)
            if ch == '"':
                quoted = False
            continue
        if ch == '(':
            depth += 1
            if depth == 1:
                out.append(' ')
        elif ch == ')' and depth:
            depth -= 1
        elif not depth:
            if ch == '"':
                quoted = True
            out.append(ch)
    return ''.join(out)


def _split(text: str, sep: str = ';') -> List[str]:
    """``text`` split at ``sep`` outside comments and quoted strings."""
    parts, cur, depth, quoted = [], [], 0, False
    for ch in text:
        if quoted:
            quoted = ch != '"'
        elif ch == '"':
            quoted = True
        elif ch == '(':
            depth += 1
        elif ch == ')' and depth:
            depth -= 1
        elif ch == sep and not depth:
            parts.append(''.join(cur))
            cur = []
            continue
        cur.append(ch)
    parts.append(''.join(cur))
    return parts


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = re.sub(r'\\(.)', r'\1', value[1:-1])
    return value


def _domain(value: str) -> str:
    """The domain of a property value (``header.d=example.com``, ``smtp.mailfrom=user@example.com``)."""
    value = _unquote(value).strip().strip('<>').lower()
    return _clip(value.rsplit('@', 1)[-1].rstrip('.'), 253)


# ----------------------------------------------------------------------------------------------------------------------
# Authentication-Results (RFC 8601) and Microsoft's anti-spam headers
# ----------------------------------------------------------------------------------------------------------------------

def parse_authentication_results(value: str) -> Dict[str, list]:
    """The results of an ``Authentication-Results`` (or ``ARC-Authentication-Results``) value: ``{method: [{'result':
    ..., 'props': {name: value}}]}``, method and result in lower case. The authserv-id (and ARC's ``i=N``) is left
    out; Microsoft writes no authserv-id at all."""
    out: Dict[str, list] = {}
    for part in _split(clean(value)):
        stripped = strip_comments(part).strip()
        m = _METHOD.match(stripped)
        if not m or m.group(1).lower() == 'i':
            continue
        method = m.group(1).lower()
        props = {}
        for pm in _PROP.finditer(stripped[m.end():]):
            props.setdefault(pm.group(1).lower(), _unquote(pm.group(2)))
        out.setdefault(method, []).append({'result': m.group(2).lower(), 'props': props})
    return out


def parse_pairs(value: str) -> Dict[str, str]:
    """``KEY:value;KEY:value`` (``X-Forefront-Antispam-Report``, ``X-Microsoft-Antispam``): keys in upper case, the
    first value of a key wins."""
    out: Dict[str, str] = {}
    for m in _PAIR.finditer(clean(value)):
        out.setdefault(m.group(1).upper(), m.group(2).strip())
    return out


def _int(value, low: int, high: int) -> Optional[int]:
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return n if low <= n <= high else None


def _first(headers: Sequence[Header], name: str) -> Optional[str]:
    name = name.lower()
    for k, v in headers:
        if k.lower() == name:
            return v
    return None


def _all(headers: Sequence[Header], name: str) -> List[str]:
    name = name.lower()
    return [v for k, v in headers if k.lower() == name]


def _arc_instance(value: str) -> int:
    m = re.match(r'\s*i\s*=\s*(\d+)', clean(value))
    return int(m.group(1)) if m else 0


def _auth_results(headers: Sequence[Header]) -> Tuple[str, Dict[str, list]]:
    """The results to trust and where they come from: the topmost ``Authentication-Results`` with SPF, DKIM, DMARC or
    compauth (it was added by the receiving organisation; lower ones may come from the sender), else the
    ``ARC-Authentication-Results`` of the highest instance."""
    wanted = ('spf', 'dkim', 'dmarc', 'compauth')
    for value in _all(headers, 'Authentication-Results'):
        res = parse_authentication_results(value)
        if any(k in res for k in wanted):
            return 'authentication-results', res
    arc = sorted(_all(headers, 'ARC-Authentication-Results'), key=_arc_instance, reverse=True)
    for value in arc:
        res = parse_authentication_results(value)
        if any(k in res for k in wanted):
            return 'arc-authentication-results', res
    return '', {}


def _dkim_summary(sigs: List[dict]) -> str:
    """One DKIM result for a message: pass when a signature passes, else the first result."""
    results = [s['result'] for s in sigs]
    return 'pass' if 'pass' in results else (results[0] if results else '')


def analyze_auth(headers: Sequence[Header]) -> dict:
    """The authentication and spam verdicts of a message (only the keys that were found):

    ``source`` (``authentication-results`` or ``arc-authentication-results``), ``spf``, ``spf_domain`` (smtp.mailfrom),
    ``dkim`` (pass when a signature passes), ``dkim_domains``, ``dkim_signatures`` (``[{result, domain, selector}]``),
    ``dmarc``, ``dmarc_action``, ``dmarc_from`` (header.from), ``compauth``, ``compauth_reason``, ``received_spf``,
    ``scl`` (-1..9), ``bcl`` (0..9), ``sfv``, ``cip``, ``country``, ``ptr``, ``helo``, ``direction``, ``auth_as``.
    """
    out: dict = {}
    source, res = _auth_results(headers)
    if source:
        out['source'] = source
    spf = (res.get('spf') or [None])[0]
    if spf:
        out['spf'] = spf['result']
        mailfrom = spf['props'].get('smtp.mailfrom') or spf['props'].get('smtp.helo')
        if mailfrom:
            out['spf_domain'] = _domain(mailfrom)
    sigs = []
    for s in res.get('dkim') or []:
        sig = {'result': s['result']}
        d = s['props'].get('header.d') or s['props'].get('header.i')
        if d:
            sig['domain'] = _domain(d)
        if s['props'].get('header.s'):
            sig['selector'] = _clip(_unquote(s['props']['header.s']), 63)
        sigs.append(sig)
    if sigs:
        out['dkim'] = _dkim_summary(sigs)
        domains = []
        for s in sigs:
            if s.get('domain') and s['domain'] not in domains:
                domains.append(s['domain'])
        if domains:
            out['dkim_domains'] = domains
        out['dkim_signatures'] = sigs[:10]
    dmarc = (res.get('dmarc') or [None])[0]
    if dmarc:
        out['dmarc'] = dmarc['result']
        if dmarc['props'].get('action'):
            out['dmarc_action'] = _clip(dmarc['props']['action'].lower(), 31)
        if dmarc['props'].get('header.from'):
            out['dmarc_from'] = _domain(dmarc['props']['header.from'])
    comp = (res.get('compauth') or [None])[0]
    if comp:
        out['compauth'] = comp['result']
        if comp['props'].get('reason'):
            out['compauth_reason'] = _clip(comp['props']['reason'], 15)

    rspf = _first(headers, 'Received-SPF')
    if rspf:
        word = strip_comments(clean(rspf)).split(' ', 1)[0].strip().lower().rstrip(';')
        if word:
            out['received_spf'] = _clip(word, 31)

    scl = _int(_first(headers, 'X-MS-Exchange-Organization-SCL'), -1, 9)
    report = parse_pairs(_first(headers, 'X-Forefront-Antispam-Report') or '')
    if scl is None:
        scl = _int(report.get('SCL'), -1, 9)
    if scl is not None:
        out['scl'] = scl
    bcl = _int(parse_pairs(_first(headers, 'X-Microsoft-Antispam') or '').get('BCL'), 0, 9)
    if bcl is not None:
        out['bcl'] = bcl
    for key, name, n in (('SFV', 'sfv', 15), ('CIP', 'cip', 45), ('CTRY', 'country', 7), ('PTR', 'ptr', 253),
                         ('H', 'helo', 253), ('DIR', 'direction', 7)):
        if report.get(key):
            out[name] = _clip(report[key], n)
    auth_as = clean(_first(headers, 'X-MS-Exchange-Organization-AuthAs') or '')
    if auth_as:
        out['auth_as'] = _clip(auth_as, 31)
    return out


# ----------------------------------------------------------------------------------------------------------------------
# Received headers -> hops
# ----------------------------------------------------------------------------------------------------------------------

def parse_date(text: str) -> Optional[datetime]:
    """An RFC 5322 date (also with fractional seconds, a comment such as ``(UTC)``, a missing weekday or a time zone
    name), in UTC; ``None`` if there is none. A date without a zone is taken as UTC."""
    text = clean(strip_comments(clean(text)))
    if not text:
        return None
    try:
        t = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        t = None
    if t is None:
        m = _DATE.search(text)
        if not m:
            return None
        try:
            t = parsedate_to_datetime(f'{m.group(1)} {m.group(2) or "+0000"}')
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
        if t is None:
            return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    try:
        return t.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        return None


def parse_received(value: str) -> dict:
    """The parts of one ``Received`` value: ``from`` (submitting host), ``from_ip``, ``by`` (receiving host), ``with``
    (protocol or type), ``tls`` (TLS version named in a comment), ``id``, ``time`` (``datetime`` or ``None``)."""
    text = clean(value)
    clauses, _, date = text.rpartition(';')
    if not clauses:           # no date
        clauses, date = text, ''
    out: dict = {'time': parse_date(date) if date else None}
    tls = _TLS.search(clauses)
    if tls:
        out['tls'] = re.sub(r'\s+', '', tls.group(1)).replace('v', '').replace('.', '_').upper()
    # positions of the keywords outside comments
    bare = strip_comments(clauses)
    marks = [(m.start(1), m.end(), m.group(1).lower()) for m in _KEYWORD.finditer(bare)]
    seen = set()
    for i, (start, end, kw) in enumerate(marks):
        if kw in seen:
            continue
        seen.add(kw)
        stop = marks[i + 1][0] if i + 1 < len(marks) else len(bare)
        part = clean(bare[end:stop])
        if not part:
            continue
        if kw in ('from', 'by'):
            out[kw] = _clip(part.split(' ', 1)[0].strip('[]').lower())
        elif kw == 'with':
            out['with'] = _clip(part, 63)
        elif kw == 'id':
            out['id'] = _clip(part.split(' ', 1)[0], 63)
    # the address of the submitting host: from its comment (``from a.example.com (b.example.com [192.0.2.1])``)
    fm = re.search(r'(?:^|\s)from\s+(.*?)(?:\sby\s|$)', clauses, re.I)
    if fm:
        ip = _IP.search(re.sub(r'IPv6:', ' ', fm.group(1), flags=re.I))
        if ip:
            out['from_ip'] = ip.group(1)
    return out


def hops(headers: Sequence[Header]) -> List[dict]:
    """The hops of the delivery path in delivery order (the last ``Received`` header is the first hop):
    ``[{hop, from, from_ip, by, with, tls, time, delay}]``, ``time`` an ISO 8601 text in UTC, ``delay`` the seconds since
    the previous hop with a time (``None`` for the first one or when a time is missing; never below 0 - a negative one
    is clock skew and given as 0)."""
    received = _all(headers, 'Received')[:MAX_HOPS]
    out: List[dict] = []
    previous: Optional[datetime] = None
    for n, value in enumerate(reversed(received), 1):
        r = parse_received(value)
        t = r.pop('time')
        hop = {'hop': n, 'from': r.get('from', ''), 'by': r.get('by', ''), 'with': r.get('with', ''),
               'time': t.isoformat() if t else None, 'delay': None}
        for k in ('from_ip', 'tls'):
            if r.get(k):
                hop[k] = r[k]
        if t is not None and previous is not None:
            hop['delay'] = max(0, int(round((t - previous).total_seconds())))
        if t is not None:
            previous = t
        out.append(hop)
    return out


def normalize(headers: Iterable) -> List[Header]:
    """``(name, value)`` pairs of Graph's ``internetMessageHeaders`` (``[{name, value}]``) or of pairs, with garbage
    (no name, not text) left out."""
    out = []
    for h in headers or ():
        if isinstance(h, dict):
            name, value = h.get('name'), h.get('value')
        elif isinstance(h, (list, tuple)) and len(h) == 2:
            name, value = h
        else:
            continue
        if isinstance(name, str) and name.strip() and isinstance(value, (str, int, float)):
            out.append((name.strip(), str(value)))
    return out
