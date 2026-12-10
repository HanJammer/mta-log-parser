"""email-oauth2-proxy logs (mlp.oauthproxy): SMTP transactions, refused logins, duplicate lines, incremental import."""
import json
from datetime import datetime

import pytest

from conftest import fixture_path

from mlp import settings
from mlp import oauthproxy
from mlp.main import LogImporter, build_documents
from test_incremental import _full_docs, _line_starts, _merge, _read, _run, _write, _append

FIXTURE = fixture_path('oauth2_proxy.log')
SERVICE = 'docker-mail-oauth2-proxy-1'
"""The fixture's program name (log tag) without its container id"""


@pytest.fixture(scope='module')
def docs():
    return _full_docs(FIXTURE)


def _by(docs, **kw):
    found = [d for d in docs.values() if all(d.get(k) == v for k, v in kw.items())]
    assert len(found) == 1, (kw, [d['id'] for d in found])
    return found[0]


def _no_times(value):
    """The two copies of a line have syslog timestamps a few microseconds apart: compare without times."""
    if isinstance(value, dict) and value and all(isinstance(v, dict) and 'queue_id' in v for v in value.values()):
        # documents by id: the synthetic ids hash the session start, so compare them as a sorted list
        return sorted((_no_times(v) for v in value.values()), key=lambda d: json.dumps(d, sort_keys=True))
    if isinstance(value, dict):
        return {k: _no_times(v) for k, v in value.items()
                if not isinstance(v, datetime) and k not in ('id', 'queue_id')}
    if isinstance(value, list):
        return [_no_times(v) for v in value]
    return value


def _text(docs) -> str:
    return json.dumps(list(docs.values()), default=str)


def test_documents(docs):
    # 3 finished transactions + 1 open one, 3 refused logins, 1 account error; no healthcheck, no IMAP login that worked
    assert len(docs) == 8
    assert all(d['host'] == 'proxy1' and d['service'].startswith(SERVICE) for d in docs.values())


def test_sent_message_with_logged_content(docs):
    d = _by(docs, mail_from='alice@example.com')
    assert d['status']['code'] == 'sent'
    assert d['status']['message'].startswith('250 2.0.0 OK <6158e783-0001@example.com>')
    assert d['mail_to'] == 'bob@example.org'
    assert d['sasl_username'] == 'alice@example.com' and d['sasl_method'] == 'plain'
    assert d['client'] == {'host': 'unknown', 'ip': '192.0.2.28'}
    assert d['relay'] == {'host': 'smtp.example.net', 'ip': '', 'port': '587'}
    assert d['service'] == SERVICE
    assert d['size'] == round(444 / 1024, 2)          # SIZE= of MAIL FROM
    assert d['message_id'] == '<6158e783-0001@example.com>'
    assert d['subject'] == 'Wiadomość testowa'
    assert d['dsn'] == '2.0.0' and d['delay'] == pytest.approx(0.6, abs=0.01)
    [r] = d['recipients']
    assert r['to'] == 'bob@example.org' and r['status']['code'] == 'sent' and r['dsn'] == '2.0.0'
    msgs = [l['message'] for l in d['lines']]
    assert msgs[0].startswith('Accepting new connection from [::ffff:192.0.2.28]:55124')
    assert '--> [ message content, not stored ]' in msgs
    assert msgs[-1].startswith("<-- b'250 2.0.0 OK")
    # every line once, although the log has two copies of each
    assert len(msgs) == len(set(msgs))
    assert d['first_attempt'] < d['timestamp'] <= d['last_attempt']


def test_message_content_is_never_stored(docs):
    text = _text(docs)
    assert 'Secret body' not in text
    assert 'not a header' not in text
    assert 'private mailbox content' not in text


def test_pipelining_and_rejected_recipient(docs):
    d = _by(docs, mail_from='carol@example.com')
    assert d['status']['code'] == 'bounced'
    assert '550 5.1.10 RESOLVER.ADR.RecipientNotFound' in d['status']['message']
    assert d['multiple'] is True
    rc = {r['to']: r for r in d['recipients']}
    assert rc['dave@example.org']['status']['code'] == 'sent'
    assert rc['nobody@example.org']['status']['code'] == 'bounced' and rc['nobody@example.org']['dsn'] == '5.1.10'
    # the patched proxy logs the size and the Message-ID instead of the content
    assert d["size"] == round(2100 / 1024, 2)     # the measured size wins over SIZE= of MAIL FROM
    assert d['message_id'] == '<relay-0002@example.com>'
    assert d['sasl_username'] == 'relay@example.com' and d['sasl_method'] == 'login'
    assert any('Message content removed from proxy log: 2100 bytes' in l['message'] for l in d['lines'])


def test_message_refused_at_the_end_of_data(docs):
    d = _by(docs, mail_from='erin@example.com')
    assert d['status']['code'] == 'bounced'
    assert d['status']['message'].startswith('554 5.2.252 SendAsDenied')
    assert d['dsn'] == '5.2.252'
    assert d['message_id'] == '<relay-0003@example.com>'
    # --redact-content-keep-subject: the Subject as sent, decoded by MLP; the first one has none
    assert d['subject'] == 'Zamówienie 42; [pilne]'
    assert not _by(docs, mail_from='carol@example.com').get('subject')
    # the second transaction of the session does not repeat the login lines
    assert not any('Accepting new connection' in l['message'] for l in d['lines'])
    assert d['lines'][0]['message'].startswith("--> b'MAIL FROM:<erin@example.com>")


def test_login_refused_by_the_proxy(docs):
    d = _by(docs, sasl_username='mallory@example.com')
    assert d['status']['code'] == 'reject'
    assert d['status']['message'].startswith('SMTP login refused by the proxy: 535 5.7.8')
    assert 'Invalid password to decrypt credentials' in d['status']['message']
    assert d['client'] == {'host': 'unknown', 'ip': '192.0.2.40'}
    assert d['mail_from'] == '' and d['recipients'] == []
    assert d['lines'][0]['message'].startswith('Invalid password to decrypt credentials for account mallory')


def test_login_refused_by_the_provider(docs):
    d = _by(docs, sasl_username='grace@example.com')
    assert d['status']['code'] == 'reject'
    assert '(server: 535 5.7.3 Authentication unsuccessful' in d['status']['message']


def test_imap_login_refused(docs):
    d = _by(docs, service=SERVICE + '/imap')
    assert d['status'] == {'code': 'reject', 'message': 'IMAP login refused by the proxy: a1 NO AUTHENTICATE failed.'}
    assert d['client']['ip'] == '192.0.2.50'
    assert d['relay']['host'] == 'imap.example.net'


def test_account_errors(docs):
    # alice's token refresh was retried and the login worked: no record; henry's login never followed
    assert not any('Retrying login' in d['status']['message'] for d in docs.values())
    d = _by(docs, sasl_username='henry@example.com')
    assert d['status']['code'] == 'reject'
    assert d['status']['message'] == ('OAuth 2.0 account error: Please visit the following URL to authenticate '
                                      'account henry@example.com: <URL>')
    assert 'client_id' not in _text(docs)


def test_open_transaction_at_the_end(docs):
    d = _by(docs, mail_from='ivan@example.com')
    assert d['status']['code'] == 'unknown'
    assert d['mail_to'] == 'judy@example.org'


def test_one_copy_per_line_gives_the_same_documents(tmp_path, docs):
    """A proxy with /dev/log (or --log-file) writes each line once: the same documents."""
    lines = _read(FIXTURE).decode('utf-8').splitlines(keepends=True)
    single = [l for l in lines if oauthproxy._STAMP.match(l.split(': ', 1)[1])]
    assert 0 < len(single) < len(lines)
    _write(tmp_path / 'single.log', ''.join(single).encode('utf-8'))
    assert _no_times(_full_docs(tmp_path / 'single.log')) == _no_times(docs)
    only_bare = [l for l in lines if not oauthproxy._STAMP.match(l.split(': ', 1)[1])]
    _write(tmp_path / 'bare.log', ''.join(only_bare).encode('utf-8'))
    assert _no_times(_full_docs(tmp_path / 'bare.log')) == _no_times(docs)


def test_mixed_with_postfix_lines(tmp_path, docs):
    postfix = _full_docs(fixture_path('postfix_rfc3339.log'))
    _write(tmp_path / 'mail.log', _read(fixture_path('postfix_rfc3339.log')) + _read(FIXTURE))
    both = _full_docs(tmp_path / 'mail.log')
    assert both == {**postfix, **docs}


def test_service_names_from_the_settings(monkeypatch):
    monkeypatch.setattr(settings, 'oauth2_proxy_names', [('other-*', 'wrong'), ('docker-mail-oauth2-*', 'oauth-proxy-a')])
    services = sorted({d['service'] for d in _full_docs(FIXTURE).values()})
    assert services == ['oauth-proxy-a', 'oauth-proxy-a/imap']


def test_service_name():
    assert oauthproxy.service_name('') == 'oauth2-proxy'
    assert oauthproxy.service_name('mail-oauth2-1') == 'mail-oauth2-1'
    assert oauthproxy.service_name('docker-mail-proxy-1-5e6f7a8b9c0d') == 'docker-mail-proxy-1'


def test_two_proxies_on_one_host(tmp_path, docs, monkeypatch):
    """
    Two containers on one host log the same lines at the same time (the second one each line once, between the two
    copies of the first one's): each is followed on its own and named by its tag.
    """
    monkeypatch.setattr(settings, 'oauth2_proxy_names', [('mail-oauth2-b', 'oauth-proxy-b')])
    lines = _read(FIXTURE).decode('utf-8').splitlines(keepends=True)
    merged = []
    for line in lines:
        if not oauthproxy._STAMP.match(line.split(': ', 1)[1]):
            merged.append(line.replace('docker-mail-oauth2-proxy-1-0a1b2c3d4e5f', 'mail-oauth2-b'))
        merged.append(line)
    _write(tmp_path / 'mail.log', ''.join(merged).encode('utf-8'))
    both = _full_docs(tmp_path / 'mail.log')
    a = {k: v for k, v in both.items() if v['service'].startswith(SERVICE)}
    b = {k: v for k, v in both.items() if v['service'].startswith('oauth-proxy-b')}
    assert len(a) == len(b) == len(docs) == len(both) // 2
    assert _no_times(a) == _no_times(docs)
    for d in b.values():
        d['service'] = d['service'].replace('oauth-proxy-b', SERVICE)
    assert _no_times(b) == _no_times(docs)


def test_proxy_restart_closes_its_sessions(tmp_path):
    """The open transaction at the end is closed when its proxy stops; another proxy's stop does not close it."""
    data = _read(FIXTURE).decode('utf-8')
    last = data.rstrip('\n').rsplit('\n', 1)[1]
    ts = last.split(' ', 1)[0]
    stop = f'{ts} proxy1 docker-mail-oauth2-proxy-1-0a1b2c3d4e5f[1536]: 2026-12-08 09:00:00: Stopping Email OAuth 2.0 Proxy\n'
    other = stop.replace('docker-mail-oauth2-proxy-1-0a1b2c3d4e5f', 'mail-oauth2-b')
    _write(tmp_path / 'other.log', (data + other).encode('utf-8'))
    d = _by(_full_docs(tmp_path / 'other.log'), mail_from='ivan@example.com')
    assert d['status']['message'].startswith('transaction in progress')
    _write(tmp_path / 'stop.log', (data + stop).encode('utf-8'))
    d = _by(_full_docs(tmp_path / 'stop.log'), mail_from='ivan@example.com')
    assert d['status']['code'] in ('unknown', 'deferred') and not d['status']['message'].startswith('transaction in')


def test_space_left_by_interleaved_copies():
    imp = LogImporter()
    line = ('2026-12-08T09:48:00.000200+01:00 proxy1 p[1]: 2026-12-08 08:48:00:  '
            'SMTP ([::ffff:192.0.2.9]:1-{[::ffff:192.0.2.2]:587}-smtp.example.net:587) --> [ Client disconnected ]')
    imp._feed_postfix(line)
    assert imp.stats.get('proxy_lines') == 1


def test_setting_off(monkeypatch):
    monkeypatch.setattr(settings, 'import_oauth2_proxy', False)
    assert _full_docs(FIXTURE) == {}


def test_every_cut_gives_the_full_documents(tmp_path, docs):
    """Two incremental runs (cut at every line and inside it) = one full import; no content in the saved state."""
    data = _read(FIXTURE)
    cuts = set()
    for s in _line_starts(data):
        cuts.add(s)
        cuts.add(min(s + 60, len(data)))
    for cut in sorted(cuts):
        d = tmp_path / f'cut{cut}'
        d.mkdir()
        log_file, st = d / 'mail.log', d / 'state.json'
        _write(log_file, data[:cut])
        store = _merge({}, _run(st, log_file)[2])
        _no_secrets(st.read_text(encoding='utf-8'), f'the state, cut at byte {cut}')
        _append(log_file, data[cut:])
        store = _merge(store, _run(st, log_file)[2])
        _no_secrets(st.read_text(encoding='utf-8'), f'the state after run 2, cut at byte {cut}')
        assert store == docs, f'cut at byte {cut}'


def test_three_runs_keep_the_session(tmp_path):
    """Login in run 1, message in run 2, reply in run 3: one document with all lines."""
    data = _read(FIXTURE)
    lines = data.splitlines(keepends=True)
    a = next(i for i, l in enumerate(lines) if b'MAIL FROM:<alice@' in l)
    b = next(i for i, l in enumerate(lines) if b'Secret body' in l) + 2
    log_file, st = tmp_path / 'mail.log', tmp_path / 'state.json'
    _write(log_file, b''.join(lines[:a]))
    store = _merge({}, _run(st, log_file)[2])
    _append(log_file, b''.join(lines[a:b]))
    store = _merge(store, _run(st, log_file)[2])
    _append(log_file, b''.join(lines[b:]))
    store = _merge(store, _run(st, log_file)[2])
    assert store == _full_docs(FIXTURE)


@pytest.mark.parametrize('first, second', [
    (b'Invalid password to decrypt', b"<-- b'535 5.7.8"),        # account error and refused login in different runs
    (b"<-- b'535 5.7.8", b"--> b'QUIT"),                         # refused login replayed twice
    (b'Retrying login', b'Successfully authenticated SMTP connection'),
])
def test_three_runs_account_errors(tmp_path, first, second):
    data = _read(FIXTURE)
    lines = data.splitlines(keepends=True)
    a = next(i for i, l in enumerate(lines) if first in l) + 1
    b = next(i for i, l in enumerate(lines) if i > a and second in l) + 1
    log_file, st = tmp_path / 'mail.log', tmp_path / 'state.json'
    _write(log_file, b''.join(lines[:a]))
    store = _merge({}, _run(st, log_file)[2])
    _append(log_file, b''.join(lines[a:b]))
    store = _merge(store, _run(st, log_file)[2])
    _append(log_file, b''.join(lines[b:]))
    store = _merge(store, _run(st, log_file)[2])
    assert store == _full_docs(FIXTURE)


_SECRETS = ('Secret body', 'not a header', 'private mailbox content')


def _no_secrets(text: str, where: str):
    for secret in _SECRETS:
        assert secret not in text, f'{secret!r} in {where}'


def test_imap_session_across_runs_keeps_no_content(tmp_path):
    """An IMAP session that stays open after its login (IDLE) is not followed in the next run, nor kept in the state."""
    lines = _read(FIXTURE).splitlines(keepends=True)
    a = next(i for i, l in enumerate(lines) if b'Successfully authenticated IMAP' in l) + 1
    b = next(i for i, l in enumerate(lines) if b'private mailbox content' in l) + 1
    log_file, st = tmp_path / 'mail.log', tmp_path / 'state.json'
    _write(log_file, b''.join(lines[:a]))
    store = _merge({}, _run(st, log_file)[2])
    _append(log_file, b''.join(lines[a:b]))
    store = _merge(store, _run(st, log_file)[2])
    _no_secrets(st.read_text(encoding='utf-8'), 'the state')
    _append(log_file, b''.join(lines[b:]))
    store = _merge(store, _run(st, log_file)[2])
    _no_secrets(st.read_text(encoding='utf-8'), 'the state')
    assert store == _full_docs(FIXTURE)


def _without(tmp_path, drop) -> dict:
    lines = _read(FIXTURE).splitlines(keepends=True)
    _write(tmp_path / 'part.log', b''.join(l for i, l in enumerate(lines) if not drop(i, l)))
    return _full_docs(tmp_path / 'part.log')


def test_session_read_from_its_middle(tmp_path):
    """The log starts after the login (rotation): the message is still read, its content still not stored."""
    lines = _read(FIXTURE).splitlines(keepends=True)
    start = next(i for i, l in enumerate(lines) if b'MAIL FROM:<alice@' in l)
    docs = _without(tmp_path, lambda i, l: i < start)
    _no_secrets(_text(docs), 'the documents')
    d = _by(docs, mail_from='alice@example.com')
    assert d['status']['code'] == 'sent' and d['message_id'] == '<6158e783-0001@example.com>'


def test_content_without_its_start_is_not_stored(tmp_path):
    """The log starts in the middle of the content (no 354 read): the chunk is not a command, only its size is kept."""
    lines = _read(FIXTURE).splitlines(keepends=True)
    start = next(i for i, l in enumerate(lines) if b'Secret body' in l)
    docs = _without(tmp_path, lambda i, l: i < start)
    _no_secrets(_text(docs), 'the documents')
    # nor in the state of an incremental import that stops right after that chunk
    log_file, st = tmp_path / 'mail.log', tmp_path / 'state.json'
    _write(log_file, b''.join(lines[start:start + 1]))
    _run(st, log_file)
    _no_secrets(st.read_text(encoding='utf-8'), 'the saved state')


def test_lost_reply_does_not_leak_content(tmp_path):
    """A reply missing from the log (commands and replies out of step): the 354 still starts the content."""
    docs = _without(tmp_path, lambda i, l: b'250 2.1.0 Sender OK' in l and b'55124' in l)
    _no_secrets(_text(docs), 'the documents')
    assert _by(docs, mail_from='alice@example.com')['status']['code'] == 'sent'


def test_bytes_repr():
    assert oauthproxy._bytes("b'MAIL FROM:<a@example.com>\\r\\n'") == b'MAIL FROM:<a@example.com>\r\n'
    assert oauthproxy._bytes('b"it\'s\\r\\n"') == b"it's\r\n"
    assert oauthproxy._bytes("b'\\xc5\\x9b'").decode('utf-8') == 'ś'
    # cut off by syslog, even in the middle of an escape
    assert oauthproxy._bytes("b'250 OK\\r\\nabc\\") == b'250 OK\r\nabc'
    assert oauthproxy._bytes("b'abc\\x4") in (b'abc', b'abc\\x4')


def test_ip():
    assert oauthproxy._ip('[::ffff:192.0.2.28]:55124') == '192.0.2.28'
    assert oauthproxy._ip('[2001:db8::1]:587') == '2001:db8::1'
    assert oauthproxy._ip('192.0.2.5:25') == '192.0.2.5'


def test_line_with_two_proxy_timestamps_is_the_stdout_copy():
    imp = LogImporter()
    stamp = '2026-12-08 08:38:09: '
    prefix = '2026-12-08T09:38:09.913853+01:00 proxy1 proxy[1]: '
    msg = 'Accepting new connection from [::ffff:192.0.2.9]:1 to SMTP server at [::]:587 (STARTTLS) proxying x:587 (STARTTLS)'
    imp.feed_line(prefix + msg)
    imp.feed_line(prefix + stamp + stamp + msg)
    assert imp.stats['proxy_duplicate_lines'] == 1
    assert build_documents(imp.result()) == []
