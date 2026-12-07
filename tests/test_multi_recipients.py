"""
Multi-recipient messages (upstream 2.0 fixes): recipient lists come from unique per-recipient results, aliases stay
with their own recipient, exim routing defers / failures are recorded.
"""
import json
from datetime import datetime, timezone

import pytest

from conftest import fixture_path

from mlp import settings
from mlp.main import LogImporter, build_document, build_documents
from mlp.objects import PostfixMessage
from mlp.parser import parse_exim_delivery

UTC = timezone.utc


def _import(monkeypatch, mta, *names):
    # the importer is created first: LogImporter reuses the module level line regex (compiled for the MTA of the
    # environment, postfix in the tests) when its MTA equals settings.mta
    imp = LogImporter(mta=mta)
    monkeypatch.setattr(settings, 'mta', mta)       # the field parsers follow settings.mta
    for n in names:
        assert imp.feed_file(fixture_path(n))
    return imp.result()


@pytest.fixture
def exim(monkeypatch):
    out = _import(monkeypatch, 'exim', 'exim_multi.log')
    return out, {d['queue_id']: d for d in build_documents(out)}


# ----------------------------------------------------------------------------------------------------------------------
# exim delivery lines
# ----------------------------------------------------------------------------------------------------------------------

_NONE = {'host': '', 'ip': '', 'port': ''}


@pytest.mark.parametrize('line, to, orig_to, code, message, relay', [
    # local delivery: local part + original address (exim spec example)
    ('=> marv <marv@example.com> R=localuser T=local_delivery', 'marv@example.com', '', 'sent', '', _NONE),
    ('=> bob <postmaster@example.com> R=localuser T=local_delivery', 'bob@example.com', 'postmaster@example.com', 'sent', '', _NONE),
    ('=> monk@example.net R=dnslookup T=remote_smtp H=mx.example.net [198.51.100.30]', 'monk@example.net', '', 'sent', '',
     {'host': 'mx.example.net', 'ip': '198.51.100.30', 'port': ''}),
    ('-> carol@example.net R=dnslookup T=remote_smtp H=mx.example.net [2001:db8::25]:25 X=TLS1.3:TLS_AES_256_GCM_SHA384:256 '
     'CV=yes C="250 2.0.0 Ok: queued as 4Xa1"', 'carol@example.net', '', 'sent', '250 2.0.0 Ok: queued as 4Xa1',
     {'host': 'mx.example.net', 'ip': '2001:db8::25', 'port': '25'}),
    ('>> dave@example.org R=dnslookup T=remote_smtp H=mx.example.org [203.0.113.5] C="250 OK"', 'dave@example.org', '',
     'sent', '250 OK', {'host': 'mx.example.org', 'ip': '203.0.113.5', 'port': ''}),
    # redirection: final (parent) <original>; a file delivery is recorded under its parent address
    ('=> real@example.net (team@example.com) <all@example.com> R=dnslookup T=remote_smtp H=mx.example.net [198.51.100.30]',
     'real@example.net', 'all@example.com', 'sent', '', {'host': 'mx.example.net', 'ip': '198.51.100.30', 'port': ''}),
    ('=> /home/erin/Mail/inbox (erin@example.com) <info@example.com> R=userforward T=address_file',
     'erin@example.com', 'info@example.com', 'sent', '', _NONE),
    ('=> |/usr/bin/procmail <frank@example.com> R=procmail T=procmail_pipe', 'frank@example.com', '', 'sent', '', _NONE),
    ('=> :blackhole: <spam@example.com> R=blackhole_router', 'spam@example.com', '', 'sent', '', _NONE),
    # deferrals: transport (spec example), SMTP, routing
    ('== marvin@example.org R=dnslookup T=smtp defer : Connection refused', 'marvin@example.org', '', 'deferred',
     'Connection refused', _NONE),
    ('== dave@example.org R=dnslookup T=remote_smtp defer (-44) H=mx.example.org [203.0.113.5]: SMTP error from remote '
     'mail server after RCPT TO:<dave@example.org>: 451 4.7.1 Greylisted', 'dave@example.org', '', 'deferred',
     'SMTP error from remote mail server after RCPT TO:<dave@example.org>: 451 4.7.1 Greylisted',
     {'host': 'mx.example.org', 'ip': '203.0.113.5', 'port': ''}),
    ('== grace@example.org R=dnslookup defer (-1): host lookup did not complete', 'grace@example.org', '', 'deferred',
     'host lookup did not complete', _NONE),
    ('== grace@example.org routing defer (-51): retry time not reached', 'grace@example.org', '', 'deferred',
     'retry time not reached', _NONE),
    # failures: routing (spec example), transport
    ('** jim@example.net <jim@example.net>: unknown mail domain', 'jim@example.net', '', 'bounced', 'unknown mail domain', _NONE),
    ('** ace400@example.org R=dnslookup T=remote_smtp: SMTP error from remote mailer after pipelined RCPT TO:<ace400@example.org>: '
     'host mx.example.org [192.0.2.63]: 553 5.3.0 <ace400@example.org>...Addressee unknown', 'ace400@example.org', '',
     'bounced', 'SMTP error from remote mailer after pipelined RCPT TO:<ace400@example.org>: host mx.example.org '
     '[192.0.2.63]: 553 5.3.0 <ace400@example.org>...Addressee unknown', _NONE),
])
def test_parse_exim_delivery(line, to, orig_to, code, message, relay):
    rc = parse_exim_delivery(line)
    assert (rc['to'], rc['orig_to'], rc['status'], rc['relay']) == (to, orig_to, dict(code=code, message=message), relay)


@pytest.mark.parametrize('line', [
    '<= alice@example.org H=mail.example.org [198.51.100.20]:52344 P=esmtp S=2048 id=x@example.org',
    '*> bob@example.com R=dnslookup T=remote_smtp H=mx.example.com [192.0.2.25]',
    'Completed',
    'H=mail.example.org [198.51.100.20] F=<alice@example.org> rejected after DATA: spam => no',
])
def test_parse_exim_delivery_ignores_other_lines(line):
    assert parse_exim_delivery(line) is None


def test_exim_recipient_list_from_unique_deliveries(exim):
    """Aliased first recipient, a recipient in the same delivery (->) and one retried twice: three entries, no dupes."""
    out, docs = exim
    d = docs['1tMulA-000Aa1-Xy']
    assert [(r['to'], r['orig_to'], r['status']['code']) for r in d['recipients']] == [
        ('real@example.net', 'alias@example.com', 'sent'),
        ('carol@example.net', '', 'sent'),
        ('dave@example.org', '', 'sent'),
    ]
    # the latest attempt wins
    assert d['recipients'][2]['timestamp'] == datetime(2025, 3, 10, 9, 10, tzinfo=UTC)
    expected = [{'mail_to': 'real@example.net', 'mail_to_alias': 'alias@example.com'}, 'carol@example.net', 'dave@example.org']
    assert json.loads(d['mail_to']) == expected
    assert d['multiple'] is True and d['status']['code'] == 'sent'
    assert d['status']['message'].startswith('3 recipients: 3 sent.')
    assert d['mail_to_alias'] == {'real@example.net': 'alias@example.com'}
    assert d['relay']['ip'] in ('198.51.100.30', '203.0.113.5')
    # the message whose lines were interleaved is not affected
    o = docs['1tOthr-000Bb2-Zz']
    assert o['mail_to'] == 'eve@example.net' and o['multiple'] is False
    assert o['relay'] == {'host': 'mx.example.net', 'ip': '198.51.100.30', 'port': ''}


def test_exim_legacy_multiple_status_uses_the_same_list(exim, monkeypatch):
    out, _ = exim
    monkeypatch.setattr(settings, 'legacy_multiple_status', True)
    key = '1tMulA-000Aa1-Xy'
    d = build_document(key, out['messages'][key], out['multiple_recipients'])
    assert d['status'] == {'code': 'multiple', 'message': 'multiple, see log lines below'}
    assert json.loads(d['mail_to']) == [
        {'mail_to': 'real@example.net', 'mail_to_alias': 'alias@example.com'}, 'carol@example.net', 'dave@example.org']
    # a single recipient stays a plain address
    key = '1tOthr-000Bb2-Zz'
    assert build_document(key, out['messages'][key], out['multiple_recipients'])['mail_to'] == 'eve@example.net'


def test_exim_alias_stays_with_its_recipient(exim, monkeypatch):
    out, docs = exim
    key = '1tAlia-000Cc3-Qq'
    # message level: the alias logged with "bob" is dropped when the next recipient comes along
    assert out['messages'][key].mail_to == 'frank@example.org'
    assert out['messages'][key].mail_to_alias == {}
    d = docs[key]
    assert json.loads(d['mail_to']) == [{'mail_to': 'bob@example.com', 'mail_to_alias': 'postmaster@example.com'},
                                        'frank@example.org']
    assert d['mail_to_alias'] == {'bob@example.com': 'postmaster@example.com'}
    # only frank left visible: no alias of bob's on frank
    monkeypatch.setattr(settings, 'hidden_recipients', ['bob@example.com'])
    d = build_document(key, out['messages'][key], out['multiple_recipients'])
    assert d['mail_to'] == 'frank@example.org' and d['mail_to_alias'] == {}
    # only bob left visible: his alias
    monkeypatch.setattr(settings, 'hidden_recipients', ['frank@example.org'])
    d = build_document(key, out['messages'][key], out['multiple_recipients'])
    assert d['mail_to'] == 'bob@example.com' and d['mail_to_alias'] == {'bob@example.com': 'postmaster@example.com'}


def test_exim_aliased_retry(exim):
    """A defer of the alias itself, then a defer and the delivery of its expansion: one recipient, delivered."""
    out, docs = exim
    d = docs['1tRtry-000Ff6-Tt']
    assert [(r['to'], r['orig_to'], r['status']['code']) for r in d['recipients']] == [
        ('real@example.net', 'team@example.com', 'sent')]
    assert d['mail_to'] == 'real@example.net' and d['multiple'] is False
    assert d['mail_to_alias'] == {'real@example.net': 'team@example.com'}
    assert d['status'] == {'code': 'sent', 'message': '250 OK'}
    # (the legacy line-based list, out['multiple_recipients'], is only used for messages without recipient records)
    d = build_document('1tRtry-000Ff6-Tt', out['messages']['1tRtry-000Ff6-Tt'], out['multiple_recipients'])
    assert d['mail_to'] == 'real@example.net'


def test_exim_routing_defer_and_failure(exim):
    _, docs = exim
    d = docs['1tDefr-000Dd4-Rr']
    assert d['mail_to'] == 'grace@example.org'
    assert d['status'] == {'code': 'deferred', 'message': 'host lookup did not complete'}
    assert d['recipients'][0]['status']['code'] == 'deferred'
    d = docs['1tFail-000Ee5-Ss']
    assert d['mail_to'] == 'nobody@unrouted.example.net'
    assert d['status'] == {'code': 'bounced', 'message': 'Unrouteable address'}
    assert d['relay'] == _NONE


# ----------------------------------------------------------------------------------------------------------------------
# postfix
# ----------------------------------------------------------------------------------------------------------------------

_POSTFIX_RETRY = [
    '2026-10-27T10:00:00.000000+00:00 mx1 postfix/smtp[100]: 7A1B2C3D4E5: to=<real@example.net>, orig_to=<alias@example.com>, '
    'relay=mx.example.net[198.51.100.30]:25, delay=1, delays=0/0/0/1, dsn=4.7.1, status=deferred (451 4.7.1 Greylisted)',
    '2026-10-27T10:00:01.000000+00:00 mx1 postfix/smtp[101]: 8B2C3D4E5F6: to=<eve@example.net>, '
    'relay=mx.example.net[198.51.100.30]:25, delay=1, delays=0/0/0/1, dsn=2.0.0, status=sent (250 ok)',
    '2026-10-27T10:10:00.000000+00:00 mx1 postfix/smtp[102]: 7A1B2C3D4E5: to=<real@example.net>, orig_to=<alias@example.com>, '
    'relay=mx.example.net[198.51.100.30]:25, delay=600, delays=599/0/0/1, dsn=2.0.0, status=sent (250 ok)',
    '2026-10-27T10:10:00.000000+00:00 mx1 postfix/smtp[102]: 7A1B2C3D4E5: to=<carol@example.net>, '
    'relay=mx.example.net[198.51.100.30]:25, delay=600, delays=599/0/0/1, dsn=2.0.0, status=sent (250 ok)',
]


def test_postfix_aliased_retry_is_listed_once(monkeypatch):
    imp = LogImporter(mta='postfix')
    for line in _POSTFIX_RETRY:
        imp.feed_line(line)
    out = imp.result()
    key = 'mx1:7A1B2C3D4E5'
    msg = out['messages'][key]
    assert msg.mail_to == 'carol@example.net' and msg.mail_to_alias == {}
    expected = [{'mail_to': 'real@example.net', 'mail_to_alias': 'alias@example.com'}, 'carol@example.net']
    d = build_document(key, msg, out['multiple_recipients'])
    assert json.loads(d['mail_to']) == expected and d['multiple'] is True
    assert d['mail_to_alias'] == {'real@example.net': 'alias@example.com'}
    monkeypatch.setattr(settings, 'legacy_multiple_status', True)
    d = build_document(key, msg, out['multiple_recipients'])
    assert json.loads(d['mail_to']) == expected and d['status']['code'] == 'multiple'
    # the legacy detection itself no longer lists the retry twice either
    assert out['multiple_recipients'][key] == expected
    assert 'mx1:8B2C3D4E5F6' not in out['multiple_recipients']


def test_merge_drops_the_alias_of_another_recipient():
    m = PostfixMessage(timestamp=datetime(2026, 1, 1, tzinfo=UTC), queue_id='ABCDEF12345')
    m.merge({'mail_to': 'real@example.net', 'mail_to_alias': {'real@example.net': 'alias@example.com'}})
    m.merge({'mail_to': 'real@example.net'})           # same recipient again (e.g. a retry without orig_to)
    assert m.mail_to_alias == {'real@example.net': 'alias@example.com'}
    m.merge({'subject': 'x'})
    assert m.mail_to_alias == {'real@example.net': 'alias@example.com'}
    m.merge({'mail_to': 'carol@example.net'})
    assert m.mail_to_alias == {}


# ----------------------------------------------------------------------------------------------------------------------
# sendmail (no per-recipient records: legacy detection)
# ----------------------------------------------------------------------------------------------------------------------

def test_sendmail_interleaved_retry_is_listed_once(monkeypatch):
    out = _import(monkeypatch, 'sendmail', 'sendmail_retry.log')
    docs = {d['queue_id']: d for d in build_documents(out)}
    d = docs['2BDB00aa003001']
    assert json.loads(d['mail_to']) == ['<bob@example.com>', '<dave@example.net>']
    assert d['status']['code'] == 'multiple'
    assert docs['2BDB00bb003003']['status']['code'] == 'unknown'
