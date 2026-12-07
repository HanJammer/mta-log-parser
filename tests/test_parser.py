import asyncio
import copy
import gzip
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone, timedelta

import pytest
import pytz

from conftest import fixture_path, ROOT

from mlp import settings
from mlp import main as mlp_main
from mlp.main import LogImporter, build_document, build_documents, import_log, resolve_log_files, decodev2, decode_srs
from mlp.parser import TimestampParser, parse_postfix, parse_legacy, service_from_program, split_syslog

UTC = timezone.utc


def _import(*names, **kwargs):
    imp = LogImporter(**kwargs)
    for n in names:
        assert imp.feed_file(fixture_path(n))
    return imp.result()


@pytest.fixture(scope='module')
def rfc():
    out = _import('postfix_rfc3339.log')
    docs = {d['id']: d for d in build_documents(out, convert_time=False)}
    return out, docs


# ----------------------------------------------------------------------------------------------------------------------
# The issue #30 example
# ----------------------------------------------------------------------------------------------------------------------

def test_issue_example_fields(rfc):
    _, docs = rfc
    d = docs['mx1:25CF61E7BCF']
    assert d['queue_id'] == '25CF61E7BCF'
    assert d['host'] == 'mx1'
    assert d['client'] == {'host': 'unknown', 'ip': '192.0.2.150'}
    assert d['sasl_method'] == 'login'
    assert d['sasl_username'] == 'dms@example.com'
    assert d['service'] == 'submission'
    assert d['message_id'] == ''
    assert d['mail_from'] == 'dms@example.com'
    assert d['size'] == round(3799 / 1024, 2)
    assert d['nrcpt'] == 2
    assert d['dkim'] == {'domain': 'example.com', 'selector': 'default'}
    # message level: last delivery line
    assert d['relay'] == {'host': 'example-com.mail.protection.outlook.com', 'ip': '52.101.91.156', 'port': '25'}
    assert d['dsn'] == '2.6.0'
    assert d['delay'] == 1.9
    assert d['delays'] == '0.12/0.01/0.37/1.4'
    assert d['tls'] is True
    assert d['timestamp'] == datetime(2026, 10, 26, 6, 28, 47, 155158, tzinfo=UTC)
    assert d['first_attempt'] == d['timestamp']
    assert d['last_attempt'] == datetime(2026, 10, 26, 6, 28, 49, 82321, tzinfo=UTC)
    # opendkim line is kept in the raw lines
    assert any(l['message'].startswith('DKIM-Signature') for l in d['lines'])
    assert len(d['lines']) == 7


def test_issue_example_recipients(rfc):
    _, docs = rfc
    rc = docs['mx1:25CF61E7BCF']['recipients']
    assert [r['to'] for r in rc] == ['backup@archive.example', 'john.doe@example.com']
    lmtp, smtp = rc
    assert lmtp['relay'] == {'host': 'mail.example.com', 'ip': 'private/dovecot-lmtp', 'port': ''}
    assert lmtp['status']['code'] == 'sent'
    assert lmtp['dsn'] == '2.0.0' and lmtp['delay'] == 0.82 and lmtp['delays'] == '0.12/0.02/0.02/0.66'
    assert lmtp['orig_to'] == ''
    assert smtp['relay']['ip'] == '52.101.91.156'
    assert smtp['status']['code'] == 'sent'
    assert smtp['status']['message'].startswith('(250 2.6.0 <00000000-1111-2222')
    assert smtp['timestamp'] == datetime(2026, 10, 26, 6, 28, 49, 80848, tzinfo=UTC)


def test_multiple_recipients_get_aggregated_status(rfc):
    out, docs = rfc
    d = docs['mx1:1A2B3C4D5E6']
    assert d['status']['code'] == 'sent'
    assert d['status']['message'].startswith('2 recipients: 2 sent.')
    assert d['multiple'] is True
    assert json.loads(d['mail_to']) == ['bob@example.com', 'carol@example.com']


def test_legacy_multiple_status_setting(rfc, monkeypatch):
    from mlp import settings
    from mlp.main import build_document
    out, _ = rfc
    monkeypatch.setattr(settings, 'legacy_multiple_status', True)
    d = build_document('mx1:1A2B3C4D5E6', out['messages']['mx1:1A2B3C4D5E6'], out['multiple_recipients'])
    assert d['status'] == {'code': 'multiple', 'message': 'multiple, see log lines below'}
    assert json.loads(d['mail_to']) == ['bob@example.com', 'carol@example.com']
    assert [r['to'] for r in d['recipients']] == ['bob@example.com', 'carol@example.com']
    assert d['subject'] == 'Quarterly report'
    assert d['nrcpt'] == 2
    assert 'mx1:1A2B3C4D5E6' in out['multiple_recipients_qids']


def test_hidden_recipients(rfc, monkeypatch):
    out, _ = rfc
    key = 'mx1:25CF61E7BCF'
    d = build_document(key, out['messages'][key], out['multiple_recipients'])
    assert d['multiple'] is True and 'hidden' not in d['recipients'][0]
    monkeypatch.setattr(settings, 'hidden_recipients', ['*@ARCHIVE.example'.lower()])
    d = build_document(key, out['messages'][key], out['multiple_recipients'])
    assert d['mail_to'] == 'john.doe@example.com'
    assert d['multiple'] is False
    assert d['status']['code'] == 'sent' and not d['status']['message'].startswith('2 recipients')
    assert d['relay']['ip'] == '52.101.91.156'
    # the hidden delivery is still stored, flagged
    assert [(r['to'], bool(r.get('hidden'))) for r in d['recipients']] == [
        ('backup@archive.example', True), ('john.doe@example.com', False)]
    # a message with nothing but hidden recipients keeps them
    monkeypatch.setattr(settings, 'hidden_recipients', ['*'])
    d = build_document(key, out['messages'][key], out['multiple_recipients'])
    assert d['multiple'] is True and json.loads(d['mail_to']) == ['backup@archive.example', 'john.doe@example.com']


def test_hidden_recipient_failure_does_not_set_status(rfc, monkeypatch):
    out, _ = rfc
    key = 'mx1:25CF61E7BCF'
    msg = copy.deepcopy(out['messages'][key])
    msg.recipients[0]['status'] = {'code': 'deferred', 'message': 'archive down'}
    assert build_document(key, msg, out['multiple_recipients'])['status']['code'] == 'deferred'
    monkeypatch.setattr(settings, 'hidden_recipients', ['backup@archive.example'])
    d = build_document(key, msg, out['multiple_recipients'])
    assert d['status']['code'] == 'sent'
    # ...but the failure is noted in the status message (searchable with status.message=hidden)
    assert d['status']['message'].endswith('[hidden recipient backup@archive.example: deferred]')
    assert d['status']['message'].startswith('(250 2.6.0')


@pytest.mark.parametrize('addr, expected', [
    ('SRS0=55iL=IP=mw-monitoring.example.com=mw@srs.example.net', 'mw@mw-monitoring.example.com'),
    ('srs0+HHH=TT=example.com=first.last=tag@srs.example.net', 'first.last=tag@example.com'),
    ('SRS1=X=hop.example.org==HHH=TT=example.com=john@srs.example.net', 'john@example.com'),
    ('SRS1=X=hop.example.org=+HHH=TT=example.com=john@srs.example.net', 'john@example.com'),
    ('john@example.com', None),
    ('SRS0=broken@srs.example.net', None),
    ('SRS1=X=hop==@srs.example.net', None),
    ('', None),
    (None, None),
])
def test_decode_srs(addr, expected):
    assert decode_srs(addr) == expected


def test_srs_sender_is_decoded(rfc, monkeypatch):
    out, _ = rfc
    key = 'mx1:25CF61E7BCF'
    msg = copy.deepcopy(out['messages'][key])
    msg.mail_from = 'SRS0=55iL=IP=example.org=mw@srs.example.com'
    d = build_document(key, msg, out['multiple_recipients'])
    assert d['mail_from'] == 'mw@example.org'
    assert d['srs_from'] == 'SRS0=55iL=IP=example.org=mw@srs.example.com'
    monkeypatch.setattr(settings, 'decode_srs', False)
    d = build_document(key, msg, out['multiple_recipients'])
    assert d['mail_from'] == msg.mail_from and 'srs_from' not in d


def test_offset_is_honoured(rfc):
    _, docs = rfc
    # 07:00:00.200000+02:00
    assert docs['mx1:1A2B3C4D5E6']['timestamp'] == datetime(2026, 10, 26, 5, 0, 0, 200000, tzinfo=UTC)


# ----------------------------------------------------------------------------------------------------------------------
# Delivery variants
# ----------------------------------------------------------------------------------------------------------------------

def test_bounced_relay_none(rfc):
    _, docs = rfc
    d = docs['mx1:E45B11E09E3']
    assert d['status']['code'] == 'bounced'
    assert d['relay'] == {'host': 'none', 'ip': '', 'port': ''}
    assert d['dsn'] == '5.4.4'
    assert d['recipients'][0]['relay']['host'] == 'none'
    assert d['recipients'][0]['status']['code'] == 'bounced'


def test_deferred_latest_attempt_wins(rfc):
    _, docs = rfc
    d = docs['mx1:951791EA2D5']
    assert d['status']['code'] == 'deferred'
    assert len(d['recipients']) == 1
    r = d['recipients'][0]
    assert r['delay'] == 680.0 and r['delays'] == '544/0.01/136/0'
    assert r['timestamp'] == datetime(2026, 10, 27, 13, 15, 21, 488042, tzinfo=UTC)
    assert d['delay'] == 680.0


def test_orig_to_and_pickup(rfc):
    _, docs = rfc
    d = docs['mx1:CC4E31E7824']
    assert d['service'] == 'pickup'
    assert d['client'] == {}
    assert d['mail_to'] == 'root@example.com'
    assert d['mail_to_alias'] == {'root@example.com': 'root'}
    assert d['recipients'][0]['orig_to'] == 'root'
    assert d['tls'] is False


def test_discard(rfc):
    _, docs = rfc
    d = docs['mx1:0B2451E06C4']
    assert d['status'] == {'code': 'sent', 'message': '(example.org)'}
    assert d['relay']['host'] == 'none'
    assert d['service'] == 'smtpd'


def test_noqueue_reject_includes_host(rfc):
    out, docs = rfc
    rejects = [d for d in docs.values() if d['status']['code'] == 'reject']
    assert len(rejects) == 1
    d = rejects[0]
    assert d['id'] == 'mx1:' + d['queue_id'] and len(d['queue_id']) == 11
    assert d['mail_from'] == 'spammer@example.net'
    assert d['mail_to'] == 'victim@example.net'
    assert d['client'] == {'host': 'unknown', 'ip': '203.0.113.7'}
    assert d['status']['message'] == '554 5.7.1 <victim@example.net>: Relay access denied'
    assert d['recipients'][0]['status']['code'] == 'reject'
    assert d['service'] == 'smtpd'
    # the same line on another host gets another id
    line = ('2026-10-26T06:28:47.320000+00:00 {} postfix/smtpd[5001]: NOQUEUE: reject: RCPT from unknown[203.0.113.7]: '
            '554 5.7.1 <victim@example.net>: Relay access denied; from=<spammer@example.net> to=<victim@example.net> '
            'proto=ESMTP helo=<bad.example>')
    imp = LogImporter()
    imp.feed_line(line.format('mx1'))
    imp.feed_line(line.format('mx2'))
    keys = sorted(imp.messages)
    assert len(keys) == 2 and keys[0].startswith('mx1:') and keys[1].startswith('mx2:')
    assert keys[0].split(':')[1] != keys[1].split(':')[1]
    assert 'mx1:' + d['queue_id'] in imp.messages


def test_same_qid_on_two_hosts(rfc):
    _, docs = rfc
    a, b = docs['mx1:C544910081E'], docs['mx2:C544910081E']
    assert a['host'] == 'mx1' and b['host'] == 'mx2'
    assert a['mail_from'] == 'one@example.com' and b['mail_from'] == 'two@example.com'
    assert a['message_id'] == 'on-mx1@example.com' and b['message_id'] == 'on-mx2@example.com'
    assert [r['to'] for r in a['recipients']] == ['dest1@example.net']
    assert [r['to'] for r in b['recipients']] == ['dest2@example.net']
    assert len(a['lines']) == 5 and len(b['lines']) == 5


def test_smtps_service(rfc):
    _, docs = rfc
    d = docs['mx1:B81091E7DCD']
    assert d['service'] == 'smtps'
    assert d['sasl_method'] == 'LOGIN'
    assert d['sasl_username'] == 'printer@example.com'
    assert d['status']['code'] == 'unknown'


def test_other_programs_and_connect_lines_ignored(rfc):
    out, docs = rfc
    assert len(docs) == 10
    for d in docs.values():
        for l in d['lines']:
            assert not l['message'].startswith(('connect from', 'disconnect from', 'warning: restriction'))


# ----------------------------------------------------------------------------------------------------------------------
# BSD syslog / no host
# ----------------------------------------------------------------------------------------------------------------------

def test_bsd_format():
    now = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)
    out = _import('postfix_bsd.log', now=now)
    docs = {d['id']: d for d in build_documents(out)}
    d = docs['mx3:7D3E21A0F11']
    assert d['timestamp'] == datetime(2026, 10, 26, 6, 28, 47, tzinfo=UTC)
    assert d['client'] == {'host': 'mail.example.org', 'ip': '198.51.100.20'}
    assert d['relay'] == {'host': 'local', 'ip': '', 'port': ''}
    assert d['recipients'][0]['orig_to'] == 'user'
    assert d['mail_to_alias'] == {'user@mx3.example.com': 'user'}
    # Dec 31 would be in the future -> previous year
    assert docs['mx3:9F00A1B2C3D']['timestamp'] == datetime(2025, 12, 31, 23, 59, 59, tzinfo=UTC)
    assert docs['mx3:9F00A1B2C3D']['service'] == 'pickup'


def test_no_syslog_host_uses_mail_host_name():
    out = _import('postfix_nohost.log')
    assert list(out['messages']) == ['3C4D5E6F701']
    m = out['messages']['3C4D5E6F701']
    assert m.host == ''
    assert m.timestamp == datetime(2025, 2, 15, 0, 0, 3, 474000, tzinfo=UTC)
    out = _import('postfix_nohost.log', host_name='mailhost')
    assert list(out['messages']) == ['mailhost:3C4D5E6F701']
    d = build_documents(out)[0]
    assert d['host'] == 'mailhost' and d['service'] == 'smtpd'
    assert d['relay']['ip'] == '198.51.100.30' and d['client']['ip'] == '192.0.2.77'


def test_log_timezone_applies_without_offset():
    tz = pytz.timezone('Europe/Warsaw')
    out = _import('postfix_nohost.log', tz=tz)
    # 2025-02-15 00:00:03.474 in Warsaw (CET, +01:00)
    assert out['messages']['3C4D5E6F701'].timestamp == datetime(2025, 2, 14, 23, 0, 3, 474000, tzinfo=UTC)
    # an explicit offset wins over LOG_TIMEZONE
    tp = TimestampParser(tz=tz)
    dt, _, _ = tp.parse('2026-10-26T06:28:47.155158+00:00 mx1 postfix/smtpd[1]: x')
    assert dt == datetime(2026, 10, 26, 6, 28, 47, 155158, tzinfo=UTC)


# ----------------------------------------------------------------------------------------------------------------------
# Timestamp parser
# ----------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('line, expected, kind', [
    ('2026-10-26T06:28:47.155158+00:00 h p: m', datetime(2026, 10, 26, 6, 28, 47, 155158, tzinfo=UTC), 'iso'),
    ('2026-10-26T08:28:47.5+02:00 h p: m', datetime(2026, 10, 26, 6, 28, 47, 500000, tzinfo=UTC), 'iso'),
    ('2026-10-26T06:28:47Z h p: m', datetime(2026, 10, 26, 6, 28, 47, tzinfo=UTC), 'iso'),
    ('2026-10-26T01:28:47-0500 h p: m', datetime(2026, 10, 26, 6, 28, 47, tzinfo=UTC), 'iso'),
    ('2025-02-15T00:00:03.474Z,192.0.2.1,', datetime(2025, 2, 15, 0, 0, 3, 474000, tzinfo=UTC), 'iso'),
    ('2025-02-15 00:00:03 1sFUlr-000rus-Io <= a', datetime(2025, 2, 15, 0, 0, 3, tzinfo=UTC), 'iso-space'),
    ('Oct 26 06:28:47 h p: m', datetime(2026, 10, 26, 6, 28, 47, tzinfo=UTC), 'bsd'),
    ('Oct  6 06:28:47 h p: m', datetime(2026, 10, 6, 6, 28, 47, tzinfo=UTC), 'bsd'),
    ('Nov 17 06:28:47 h p: m', datetime(2026, 11, 17, 6, 28, 47, tzinfo=UTC), 'bsd'),  # within the 1 day tolerance
    ('Nov 18 06:28:47 h p: m', datetime(2025, 11, 18, 6, 28, 47, tzinfo=UTC), 'bsd'),
])
def test_timestamp_fast_paths(line, expected, kind):
    tp = TimestampParser(tz=pytz.UTC, now=datetime(2026, 11, 16, 12, 0, tzinfo=UTC))
    dt, pos, k = tp.parse(line)
    assert dt == expected and k == kind


def test_timestamp_fallback_and_none():
    tp = TimestampParser(tz=pytz.UTC, input_length=30)
    dt, pos, kind = tp.parse('15.02.2025 10:00:00 something')
    assert kind == 'fallback' and dt == datetime(2025, 2, 15, 10, 0, tzinfo=UTC)
    dt, pos, kind = tp.parse('no date here at all')
    assert dt is None and kind == 'none'


def test_line_without_timestamp_is_skipped():
    imp = LogImporter()
    imp.feed_line('postfix/smtpd[1]: 3C4D5E6F701: client=unknown[192.0.2.1]')
    assert imp.messages == {} and imp.stats['no_timestamp'] == 1


def test_split_syslog():
    assert split_syslog('2026-10-26T06:28:47+00:00 mx1 postfix/submission/smtpd[110451]: QID: x', 25) == \
        ('mx1', 'postfix/submission/smtpd', '110451', 'QID: x')
    assert split_syslog('2026-10-26T06:28:47+00:00 mx1 dovecot: lmtp(x): y', 25) == ('mx1', 'dovecot', None, 'lmtp(x): y')
    # no hostname field
    assert split_syslog('2025-02-15 00:00:03.474 postfix/smtpd[101]: QID: x', 23) is None


@pytest.mark.parametrize('program, service', [
    ('postfix/submission/smtpd', 'submission'), ('postfix/smtpd', 'smtpd'), ('postfix/pickup', 'pickup'),
    ('postfix/smtps/smtpd', 'smtps'), ('postfix-out/smtpd', 'smtpd'), ('', ''),
])
def test_service_from_program(program, service):
    assert service_from_program(program) == service


# ----------------------------------------------------------------------------------------------------------------------
# Line type rules (no log forging)
# ----------------------------------------------------------------------------------------------------------------------

def test_client_regex_variants():
    assert parse_postfix('client=unknown[192.0.2.150], sasl_method=login, sasl_username=dms@example.com',
                         'postfix/submission/smtpd') == {
        'client': {'host': 'unknown', 'ip': '192.0.2.150'}, 'sasl_method': 'login', 'sasl_username': 'dms@example.com'}
    assert parse_postfix('client=[192.0.2.1]', 'postfix/smtpd')['client'] == {'host': '', 'ip': '192.0.2.1'}
    assert parse_postfix('client=mail.example.org[2001:db8::1]', 'postfix/smtpd')['client'] == \
        {'host': 'mail.example.org', 'ip': '2001:db8::1'}


def test_header_cannot_forge_fields():
    evil = ('warning: header Subject: hi to=<evil@example.net>, relay=evil.example[203.0.113.66]:25, delay=1, '
            'status=sent (ok) client=evil[203.0.113.66] message-id=<forged@example.net> from '
            'unknown[192.0.2.1]; from=<a@example.com> to=<b@example.com> proto=ESMTP helo=<x>')
    lm = parse_postfix(evil, 'postfix/cleanup')
    assert lm == {'subject': 'hi to=<evil@example.net>, relay=evil.example[203.0.113.66]:25, delay=1, status=sent (ok) '
                             'client=evil[203.0.113.66] message-id=<forged@example.net>'}
    # remote server text after status= cannot change the parsed status/relay
    lm = parse_postfix('to=<b@example.com>, relay=mx.example.com[192.0.2.25]:25, delay=1, delays=0/0/0/1, dsn=5.0.0, '
                       'status=bounced (host said: 550 status=sent relay=x[203.0.113.66]:25)', 'postfix/smtp')
    assert lm['status']['code'] == 'bounced' and lm['relay']['ip'] == '192.0.2.25'
    # delivery fields are not taken from non-delivery programs, client= only from smtpd
    assert parse_postfix('to=<b@example.com>, relay=x[192.0.2.1]:25, status=sent (ok)', 'postfix/cleanup') == {}
    assert parse_postfix('client=x[192.0.2.1]', 'postfix/qmgr') == {}
    assert parse_postfix('from=<a@example.com>, size=10, nrcpt=1 (queue active)', 'postfix/smtpd') == {}


def test_connect_to_relay_for_relay_none():
    lm = parse_postfix('to=<b@example.com>, relay=none, delay=30, delays=0/0/30/0, dsn=4.4.1, status=deferred '
                       '(connect to mx.example.com[192.0.2.25]:25: Connection timed out)', 'postfix/smtp')
    assert lm['relay'] == {'host': 'mx.example.com', 'ip': '192.0.2.25', 'port': '25'}


def test_alias_without_at_does_not_crash():
    lm = parse_postfix('to=<root>, orig_to=<admin>, relay=local, delay=0, delays=0/0/0/0, dsn=2.0.0, status=sent (ok)',
                       'postfix/local')
    assert lm['mail_to'] == 'root' and lm['mail_to_alias'] == {'root': 'admin'}


# ----------------------------------------------------------------------------------------------------------------------
# Documents
# ----------------------------------------------------------------------------------------------------------------------

def _msg(**kw):
    from mlp.objects import PostfixMessage, PostfixLog
    ts = datetime(2026, 1, 1, tzinfo=UTC)
    m = PostfixMessage(timestamp=ts, queue_id='ABCDEF12345', **kw)
    m.lines.append(PostfixLog(timestamp=ts, queue_id='ABCDEF12345', message='x'))
    return m


def test_build_document_status_and_domains(monkeypatch):
    d = build_document('ABCDEF12345', _msg(status={'code': 'expired', 'message': ''}), {})
    assert d['status'] == {'code': 'unknown', 'message': 'no status message found'}
    d = build_document('ABCDEF12345', _msg(), {})
    assert d['status'] == {'code': 'unknown', 'message': 'no status message found'}
    # mail_from '<>' (exim bounce) no longer crashes / reuses a stale domain
    d = build_document('ABCDEF12345', _msg(mail_from='<> R=1sFUlr-000rus-Io', mail_to='a@example.com'), {})
    assert d is not None
    monkeypatch.setattr(settings, 'ignore_domains', ['localhost', 'ignored.example'])
    assert build_document('X', _msg(mail_from='a@ignored.example'), {}) is None
    assert build_document('X', _msg(mail_from='<>', mail_to='b@ignored.example'), {}) is None


def test_decodev2():
    assert decodev2('=?UTF-8?B?w7PFgg==?=') == 'ół'
    assert decodev2('Re: =?UTF-8?B?w7PFgsSZ?= x') == 'Re: ółę x'
    assert decodev2('=?utf-8?Q?Zam=C3=B3wienie?= nr 5') == 'Zamówienie nr 5'
    assert decodev2('=?windows-1250?Q?Zam=F3wienie?=') == 'Zamówienie'
    assert decodev2('=?no-such-charset?Q?x?=') == '=?no-such-charset?Q?x?='
    assert decodev2('plain subject') == 'plain subject'
    # legacy fallback decoder: base64 padding is -len % 4
    assert mlp_main._decode_legacy('=?UTF-8?B?w7PFgg?=').startswith('ół')


# Subject lines exactly as Postfix 3.7 logs them (header_checks WARN), checked in a test container: a folded
# header's newline is logged as "?" ("\n " -> "? ", "\n\t" -> "??") and the header is cut after ~200 characters.
@pytest.mark.parametrize('logged, expected', [
    ('=?UTF-8?Q?Zosta=C5=82_do_Ciebie_prze?=? =?UTF-8?Q?kazany_dokument?=', 'Został do Ciebie przekazany dokument'),
    ('=?UTF-8?Q?Wej=C5=9Bcie_przy_Se?=??=?UTF-8?Q?rwerowni?=', 'Wejście przy Serwerowni'),
    # a multi-byte character split across two encoded words
    ('=?UTF-8?Q?prze=C5?=? =?UTF-8?Q?=BCyj?=', 'przeżyj'),
    ('=?UTF-8?B?w7PFgg==?=? =?UTF-8?B?xJk=?=', 'ółę'),
    # folded between an encoded word and plain text
    ('=?UTF-8?Q?Zam=C3=B3wienie?=? nr 5', 'Zamówienie nr 5'),
    # cut off by Postfix: the complete part, without a half character, and an ellipsis
    ('=?UTF-8?Q?Za=C5=BC=C3=B3=C5', 'Zażó\u2026'),
    ('=?UTF-8?Q?Za=C5=BC=C3=B3=C', 'Zażó\u2026'),
    ('=?UTF-8?Q?Wej=C5=9Bcie?=??=?UTF-8?B?IHNlcndlcm93bmkgxZvF', 'Wejście serwerowni ś\u2026'),
    ('Re: =?UTF-8?B?', 'Re:\u2026'),
    # cut in the prefix or between the final "?" and "="
    ('=?UTF-8?Q?Zam=C3=B3wienie?=? =?UTF-8?Q', 'Zam\u00f3wienie\u2026'),
    ('=?UTF-8?Q?Zam=C3=B3wienie?=? =?UT', 'Zam\u00f3wienie\u2026'),
    ('=?UTF-8?Q?Zam=C3=B3wienie?=? =?', 'Zam\u00f3wienie\u2026'),
    ('=?UTF-8?Q?Zam=C3=B3wienie?', 'Zam\u00f3wienie\u2026'),
    ('Faktura =?UTF-8?Q?Zam=C3=B3wienie?= nr 5', 'Faktura Zam\u00f3wienie nr 5'),
    # a real question mark in plain text is left alone
    ('Re: lunch? tomorrow', 'Re: lunch? tomorrow'),
    ('Pytanie? =?UTF-8?Q?Odpowied=C5=BA?=', 'Pytanie? Odpowiedź'),
])
def test_decodev2_postfix_logged_subjects(logged, expected):
    assert decodev2(logged) == expected


def test_folded_subject_end_to_end():
    line = ('2026-10-27T10:00:00+00:00 mx1 postfix/cleanup[100]: 1F2E3D4C5B6: warning: header Subject: '
            '=?UTF-8?Q?Wej=C5=9Bcie_przy_Se?=??=?UTF-8?Q?rwerowni?= from local; from=<a@example.com> to=<b@example.com>')
    imp = LogImporter()
    imp.feed_line(line)
    docs = build_documents(imp.result())
    assert docs[0]['subject'] == 'Wejście przy Serwerowni'


# Failed SASL logins (smtpd warnings without a queue id)

_SASL_LINES = [
    '2026-10-27T12:54:30.100000+00:00 mx08 postfix/submission/smtpd[4242]: connect from unknown[192.0.2.77]',
    '2026-10-27T12:54:30.200000+00:00 mx08 postfix/submission/smtpd[4242]: Anonymous TLS connection established from '
    'unknown[192.0.2.77]: TLSv1.3 with cipher TLS_AES_256_GCM_SHA384 (256/256 bits)',
    '2026-10-27T12:54:32.173483+00:00 mx08 postfix/submission/smtpd[4242]: warning: unknown[192.0.2.77]: SASL PLAIN '
    'authentication failed: (reason unavailable), sasl_username=test.user@example.com',
    '2026-10-27T12:55:01.000000+00:00 mx08 postfix/smtpd[5151]: warning: scanner.example.net[203.0.113.9]: SASL LOGIN '
    'authentication failed: UGFzc3dvcmQ6',
]


def _sasl_docs(lines):
    imp = LogImporter()
    for line in lines:
        imp.feed_line(line)
    return build_documents(imp.result())


def test_sasl_failure_becomes_a_reject_record():
    docs = sorted(_sasl_docs(_SASL_LINES), key=lambda d: d['timestamp'])
    assert len(docs) == 2
    d = docs[0]
    assert d['host'] == 'mx08' and d['id'] == f"mx08:{d['queue_id']}" and len(d['queue_id']) == 11
    assert d['status'] == {'code': 'reject', 'message': 'SASL PLAIN authentication failed: (reason unavailable)'}
    assert d['client'] == {'host': 'unknown', 'ip': '192.0.2.77'}
    assert d['sasl_method'] == 'PLAIN' and d['sasl_username'] == 'test.user@example.com'
    assert d['service'] == 'submission' and d['tls'] is True
    assert d['mail_from'] == '' and d['mail_to'] == '' and d['recipients'] == []
    assert d['timestamp'] == datetime(2026, 10, 27, 12, 54, 32, 173483, tzinfo=UTC)
    assert [l['message'] for l in d['lines']] == [_SASL_LINES[2].split(': ', 1)[1]]
    # older postfix: no sasl_username
    d = docs[1]
    assert d['sasl_method'] == 'LOGIN' and d['sasl_username'] == '' and d['service'] == 'smtpd' and d['tls'] is False
    assert d['status']['message'] == 'SASL LOGIN authentication failed: UGFzc3dvcmQ6'
    # the same lines imported again (cron) give the same ids
    assert {x['id'] for x in _sasl_docs(_SASL_LINES)} == {x['id'] for x in docs}


def test_sasl_failure_cannot_be_forged():
    forged = [
        # a subject that contains the phrase (cleanup, not smtpd)
        '2026-10-27T12:00:00+00:00 mx08 postfix/cleanup[1]: 2A3B4C5D6E7: warning: header Subject: warning: '
        'unknown[192.0.2.1]: SASL PLAIN authentication failed: x, sasl_username=boss@example.com from local',
        # another program's warning
        '2026-10-27T12:00:01+00:00 mx08 postfix/smtp[2]: warning: unknown[192.0.2.1]: SASL PLAIN authentication failed: x',
        # not at the start of the smtpd warning
        '2026-10-27T12:00:02+00:00 mx08 postfix/smtpd[3]: warning: hostname x.example does not resolve; '
        'unknown[192.0.2.1]: SASL PLAIN authentication failed: x',
    ]
    docs = _sasl_docs(forged)
    assert len(docs) == 1 and docs[0]['queue_id'] == '2A3B4C5D6E7'     # only the cleanup line's own message
    assert not any(d['status']['message'].startswith('SASL') or d.get('sasl_username') for d in docs)


def test_sasl_failures_can_be_turned_off(monkeypatch):
    monkeypatch.setattr(settings, 'import_sasl_failures', False)
    assert _sasl_docs(_SASL_LINES) == []


def test_sasl_username_is_capped():
    from mlp.parser import parse_sasl_failure
    lm = parse_sasl_failure('warning: unknown[192.0.2.1]: SASL PLAIN authentication failed: x, sasl_username=' + 'a' * 5000)
    assert len(lm['sasl_username']) == 256


# enable_long_queue_ids=yes (anonymised sample from a real server; the id shape checked on Postfix 3.7)
_LONG_QID_LINES = [
    '2026-11-30T16:20:38.270544+01:00 mx05 postfix/smtpd[2202236]: 4jdSQG1vy5zBZyBF: client=unknown[192.0.2.133]',
    '2026-11-30T16:20:38.315323+01:00 mx05 postfix/cleanup[2212167]: 4jdSQG1vy5zBZyBF: warning: header Subject: test '
    'Mon, 30 Nov 2026 16:20:32 +0100 from unknown[192.0.2.133]; from=<tester@example.com> to=<user@example.com> '
    'proto=ESMTP helo=<relay.example.org>',
    '2026-11-30T16:20:38.315363+01:00 mx05 postfix/cleanup[2212167]: 4jdSQG1vy5zBZyBF: '
    'message-id=<20261130162032.529522@relay.example.org>',
    '2026-11-30T16:20:38.741197+01:00 mx05 postfix/cleanup[2212167]: 4jdSQG1vy5zBZyBF: milter-discard: END-OF-MESSAGE '
    'from unknown[192.0.2.133]: milter triggers DISCARD action; from=<tester@example.com> to=<user@example.com> '
    'proto=ESMTP helo=<relay.example.org>',
    '2026-11-30T16:20:45.784100+01:00 mx05 postfix/qmgr[1000]: 4jjckV5ZwtzGghM: from=<tester@example.com>, size=900, '
    'nrcpt=1 (queue active)',
    '2026-11-30T16:20:46.000000+01:00 mx05 postfix/smtp[1001]: 4jjckV5ZwtzGghM: to=<user@example.com>, '
    'relay=mx.example.com[192.0.2.25]:25, delay=1, delays=0.1/0/0.4/0.5, dsn=2.0.0, status=sent (250 OK)',
]


def test_long_queue_ids():
    imp = LogImporter()
    for line in _LONG_QID_LINES:
        imp.feed_line(line)
    docs = {d['id']: d for d in build_documents(imp.result())}
    assert set(docs) == {'mx05:4jdSQG1vy5zBZyBF', 'mx05:4jjckV5ZwtzGghM'}
    d = docs['mx05:4jdSQG1vy5zBZyBF']
    assert d['queue_id'] == '4jdSQG1vy5zBZyBF'
    assert d['client'] == {'host': 'unknown', 'ip': '192.0.2.133'}
    assert d['mail_from'] == 'tester@example.com' and d['message_id'] == '20261130162032.529522@relay.example.org'
    assert d['subject'].startswith('test Mon, 30 Nov 2026') and len(d['lines']) == 4
    assert d['status'] == {'code': 'unknown', 'message': 'milter-discard: milter triggers DISCARD action'}
    assert d['mail_to'] == 'user@example.com'
    s = docs['mx05:4jjckV5ZwtzGghM']
    assert s['status']['code'] == 'sent' and s['relay']['ip'] == '192.0.2.25'


def test_subject_without_space_after_colon():
    lm = parse_postfix('warning: header Subject:Faktura 12 from localhost[127.0.0.1]; from=<a@example.com> '
                       'to=<b@example.com> proto=ESMTP', 'postfix/cleanup')
    assert lm['subject'] == 'Faktura 12'
    lm = parse_postfix('warning: header Subject: Faktura 12 from localhost[127.0.0.1]; from=<a@example.com> '
                       'to=<b@example.com> proto=ESMTP', 'postfix/cleanup')
    assert lm['subject'] == 'Faktura 12'


def test_log_timezone_detection(tmp_path):
    from mlp.settings import detect_log_timezone
    none = str(tmp_path / 'missing')
    assert str(detect_log_timezone({'LOG_TIMEZONE': 'Europe/Warsaw', 'TZ': 'Asia/Tokyo'}, none, none)) == 'Europe/Warsaw'
    assert str(detect_log_timezone({'TZ': 'Asia/Tokyo'}, none, none)) == 'Asia/Tokyo'
    assert str(detect_log_timezone({'TZ': ':America/New_York'}, none, none)) == 'America/New_York'
    tzfile = tmp_path / 'timezone'
    tzfile.write_text('Europe/Berlin\n')
    assert str(detect_log_timezone({}, str(tzfile), none)) == 'Europe/Berlin'
    # an unknown TZ falls through to the next source, an unknown LOG_TIMEZONE is an error
    assert str(detect_log_timezone({'TZ': 'Nowhere/Nothing'}, str(tzfile), none)) == 'Europe/Berlin'
    assert str(detect_log_timezone({}, none, none)) == 'UTC'
    with pytest.raises(ValueError):
        detect_log_timezone({'LOG_TIMEZONE': 'Mars/Olympus'}, none, none)


def test_housekeeping_days_disabled(monkeypatch):
    assert mlp_main._housekeeping_days('') is None
    assert mlp_main._housekeeping_days(0) is None
    assert mlp_main._housekeeping_days(-3) is None
    assert mlp_main._housekeeping_days(30) == 30


# ----------------------------------------------------------------------------------------------------------------------
# Log files
# ----------------------------------------------------------------------------------------------------------------------

def test_resolve_log_files(tmp_path):
    for name in ('mail.log', 'mail.log.1', 'other.log'):
        shutil.copy(fixture_path('postfix_bsd.log'), tmp_path / name)
    os.utime(tmp_path / 'mail.log.1', (1_000_000, 1_000_000))
    files = resolve_log_files(str(tmp_path), 'mail.log*, missing.log, other.log, mail.log')
    assert [os.path.basename(f) for f in files] == ['mail.log.1', 'mail.log', 'other.log']
    assert resolve_log_files(str(tmp_path), ['nothing*']) == []
    assert resolve_log_files(str(tmp_path), [str(tmp_path / 'other.log')]) == [str(tmp_path / 'other.log')]


def test_multiple_files_and_gzip(tmp_path):
    src = open(fixture_path('postfix_rfc3339.log'), 'rb').read().splitlines(keepends=True)
    with open(tmp_path / 'mail.log.1', 'wb') as f:
        f.writelines(src[:20])
    with gzip.open(tmp_path / 'mail.log.2.gz', 'wb') as f:
        f.writelines(src[20:40])
    with open(tmp_path / 'mail.log', 'wb') as f:
        f.writelines(src[40:])
    files = [str(tmp_path / n) for n in ('mail.log.1', 'mail.log.2.gz', 'mail.log', 'missing.log')]
    out = asyncio.run(import_log(files))
    assert out['stats']['files'] == 3
    full = _import('postfix_rfc3339.log')
    assert sorted(out['messages']) == sorted(full['messages'])
    # a message split across files is merged
    assert len(out['messages']['mx1:25CF61E7BCF'].lines) == len(full['messages']['mx1:25CF61E7BCF'].lines)


# ----------------------------------------------------------------------------------------------------------------------
# Other MTAs keep working (run in a subprocess: the MTA is read at import time)
# ----------------------------------------------------------------------------------------------------------------------

_SUB = '''
import asyncio, json, sys
sys.path.insert(0, {root!r})
from mlp.main import import_log, build_documents
out = asyncio.run(import_log({path!r}))
print(json.dumps(build_documents(out, convert_time=str), default=str))
'''


def _run_mta(mta, fixture):
    env = dict(os.environ, MTA=mta, PYTHONIOENCODING='utf-8')
    code = _SUB.format(root=ROOT, path=fixture_path(fixture))
    res = subprocess.run([sys.executable, '-c', code], env=env, capture_output=True, text=True, encoding='utf-8')
    assert res.returncode == 0, res.stderr
    return {d['queue_id']: d for d in json.loads(res.stdout.strip().splitlines()[-1])}


def test_exim_still_parses():
    docs = _run_mta('exim', 'exim_mainlog.log')
    a = docs['1sFUlr-000rus-Io']
    assert a['mail_from'] == 'alice@example.org' and a['mail_to'] == 'bob@example.com'
    assert a['subject'] == 'Hello there' and a['message_id'] == 'abc123@example.org'
    assert a['client'] == {'host': 'mail.example.org', 'ip': '198.51.100.20:52344'}
    assert a['host'] == '' and a['id'] == '1sFUlr-000rus-Io'
    b = docs['1sFUm0-000abc-Zz']
    assert b['status']['code'] == 'bounced'
    assert b['mail_from'].startswith('<>')


def test_sendmail_still_parses():
    docs = _run_mta('sendmail', 'sendmail.log')
    d = docs['2BDAv4xN002001']
    assert d['id'] == 'mx4:2BDAv4xN002001' and d['host'] == 'mx4'
    assert d['mail_to'] == '<bob@example.com>'
    assert d['status']['code'] == 'sent'
    assert d['message_id'] == 'sm-1@example.org'


def test_exchange_unknown_event_and_empty_size():
    import mlp.parser as p
    old = settings.mta
    settings.mta = 'exchange'
    try:
        fields = ['2025-02-15T00:00:03.474Z', '192.0.2.1', 'client', '192.0.2.2', 'server', 'ctx', 'conn', 'SMTP',
                  'AGENTINFO', '123', '<id@example.com>', 'net-id', 'bob@example.com', 'status-text', '', '1', '', '',
                  'subject', 'alice@example.com', 'ret', 'x', 'y', 'z', 'cip', 'rip', 'w']
        lm = p.parse_legacy(','.join(fields) + ',')
        assert 'status' not in lm and 'size' not in lm
        fields[8] = 'DELIVER'
        fields[14] = '2048'
        lm = p.parse_legacy(','.join(fields) + ',')
        assert lm['status']['code'] == 'sent' and lm['size'] == 2.0
    finally:
        settings.mta = old


def test_failed_delivery_relay_wins_over_archive_copy():
    from mlp.main import _aggregate_recipients
    m = {'status': {'code': 'unknown', 'message': ''}, 'relay': {'host': 'mail.example.com', 'ip': 'private/dovecot-lmtp', 'port': ''}}
    recipients = [
        {'to': 'a@example.org', 'status': {'code': 'bounced', 'message': '(Host not found)'},
         'relay': {'host': 'none', 'ip': '', 'port': ''}, 'dsn': '5.4.4'},
        {'to': 'archive@example.com', 'status': {'code': 'sent', 'message': '(Saved)'},
         'relay': {'host': 'mail.example.com', 'ip': 'private/dovecot-lmtp', 'port': ''}, 'dsn': '2.0.0'},
    ]
    _aggregate_recipients(m, recipients)
    assert m['status']['code'] == 'bounced'
    assert m['relay']['host'] == 'none' and m['dsn'] == '5.4.4'
