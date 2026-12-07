"""PARSER_*_REGEX: regex overrides from the environment (upstream issues #25 / #28)."""
import json
import logging
import os
import subprocess
import sys

import pytest

from conftest import ROOT

from mlp import settings
from mlp import parser as p
from mlp.parser import compile_regex_override, parse_message, parse_postfix, set_regex_overrides


@pytest.fixture
def overrides():
    """Install overrides with ``overrides(raw, mta)``; the built-in patterns are restored afterwards."""
    used = set()

    def install(raw, mta='postfix'):
        used.add(mta)
        return set_regex_overrides(raw, mta)
    yield install
    for mta in used:
        set_regex_overrides({}, mta)


def test_unset_keeps_the_builtin_patterns():
    # conftest clears PARSER_*_REGEX: nothing is overridden
    assert settings.parser_regex_overrides == {f: '' for f in p.REGEX_FIELDS}
    assert all(not v for v in p.regex_overrides.values())
    assert p._REGEXES == p._BUILTIN_REGEXES
    assert p.find_subject is p.postf_subject


def test_compile_regex_override(caplog):
    builtin = p.postf_subject
    assert compile_regex_override('PARSER_SUBJECT_REGEX', '', builtin) is None
    assert compile_regex_override('PARSER_SUBJECT_REGEX', '   ', builtin) is None
    assert not caplog.records
    assert compile_regex_override('PARSER_SUBJECT_REGEX', r' .*Subject=\[(.*)\] ', builtin).pattern == r'.*Subject=\[(.*)\]'
    with caplog.at_level(logging.ERROR, logger='mlp.parser'):
        assert compile_regex_override('PARSER_SUBJECT_REGEX', r'.*Subject=\[(.*\]', builtin) is None
        assert compile_regex_override('PARSER_SUBJECT_REGEX', r'.*Subject=\[(.*)\] (\S+)', builtin) is None
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 2
    assert errors[0].startswith('PARSER_SUBJECT_REGEX is not a valid regular expression')
    assert errors[1].startswith('PARSER_SUBJECT_REGEX has 2 capture group(s) but the built-in pattern it replaces has 1')


def test_postfix_subject_override(overrides):
    line = 'info: Subject=[Quarterly report] from=<alice@example.com> to=<bob@example.org>'
    assert 'subject' not in parse_postfix(line, 'postfix/cleanup')
    assert overrides({'subject': r'.*Subject=\[(.*?)\]'}) == {'subject': p._REGEXES['postfix'][2]}
    assert parse_postfix(line, 'postfix/cleanup')['subject'] == 'Quarterly report'
    assert p.find_subject.pattern == r'.*Subject=\[(.*?)\]'
    # an override replaces the pattern only: the line types it may come from stay the same
    assert 'subject' not in parse_postfix('to=<bob@example.org>, relay=mx.example.org[192.0.2.25]:25, delay=1, '
                                          'delays=0/0/0/1, dsn=2.0.0, status=sent (Subject=[forged])', 'postfix/smtp')
    assert 'subject' not in parse_postfix(line, 'postfix/smtpd')


def test_upstream_style_subject_override(overrides):
    """Upstream's pattern takes the rest of the line; the postfix-generated tail is cut off as upstream does."""
    overrides({'subject': r'.*header\sSubject:\s?(.*)'})
    lm = parse_postfix('warning: header Subject: Hello from the team from unknown[192.0.2.1]; from=<a@example.com> '
                       'to=<b@example.org> proto=ESMTP helo=<x>', 'postfix/cleanup')
    assert lm['subject'] == 'Hello from the team'
    lm = parse_postfix('info: header Subject: Local test from local; from=<root@example.com> to=<b@example.org>',
                       'postfix/cleanup')
    assert lm['subject'] == 'Local test'


def test_postfix_overrides_of_other_fields(overrides):
    overrides({
        'from': r'from=<([^>]+)>',
        'size': r'.*\bbytes=([0-9]+)',
        'client': r'client=([^\s,/]*)/([^\s,]+)',
        'relay': r'.*\bvia=([^\s,/]+)/([^\s,:]+):?([0-9]*)',
        'message_id': r'message-id=(\S+)',
        'status': r'.*status=(\w+) (.*)|.*(reject): (.*)',
    })
    # the built-in sender pattern does not accept "'"
    line = "from=<o'brien@example.com>, bytes=2048, nrcpt=1 (queue active)"
    assert parse_postfix(line, 'postfix/qmgr') == {'mail_from': "o'brien@example.com", 'size': 2.0, 'nrcpt': 1}
    assert parse_postfix('client=mail.example.org/192.0.2.10', 'postfix/smtpd')['client'] == \
        {'host': 'mail.example.org', 'ip': '192.0.2.10'}
    assert parse_postfix('message-id=abc@example.com', 'postfix/cleanup') == {'message_id': 'abc@example.com'}
    lm = parse_postfix('to=<bob@example.org>, via=mx.example.org/192.0.2.25:25, delay=1, delays=0/0/0/1, dsn=2.0.0, '
                       'status=sent (250 ok)', 'postfix/smtp')
    assert lm['relay'] == {'host': 'mx.example.org', 'ip': '192.0.2.25', 'port': '25'}
    # the status of a delivery line is still the built-in delivery pattern's
    assert lm['status'] == {'code': 'sent', 'message': '(250 ok)'}
    lm = parse_postfix('reject: RCPT from unknown[192.0.2.66]: 554 5.7.1 denied', 'postfix/smtpd')
    assert lm['status'] == {'code': 'reject', 'message': 'RCPT from unknown[192.0.2.66]: 554 5.7.1 denied'}


def test_postfix_to_override_is_declined(overrides, caplog):
    with caplog.at_level(logging.WARNING, logger='mlp.parser'):
        assert overrides({'to': r'^.*to=<([^>]*)>,.*orig_to=<([^>]*)>|^.*to=<([^>]*)>'}) == {}
    assert any(r.getMessage().startswith('PARSER_TO_REGEX is not supported for MTA=postfix') for r in caplog.records)
    assert p._REGEXES['postfix'] == p._BUILTIN_REGEXES['postfix']


def test_bad_override_keeps_the_builtin_pattern(overrides, caplog):
    with caplog.at_level(logging.ERROR, logger='mlp.parser'):
        assert overrides({'subject': '(unclosed', 'size': r'size=(\d+), (\w+)'}) == {}
    assert {r.getMessage().split(' ', 1)[0] for r in caplog.records} == {'PARSER_SUBJECT_REGEX', 'PARSER_SIZE_REGEX'}
    assert p._REGEXES['postfix'] == p._BUILTIN_REGEXES['postfix']
    lm = parse_postfix('warning: header Subject: Hello from unknown[192.0.2.1]; from=<a@example.com> '
                       'to=<b@example.org> proto=ESMTP helo=<x>', 'postfix/cleanup')
    assert lm['subject'] == 'Hello'


def test_overrides_are_per_mta(overrides, monkeypatch):
    overrides({'subject': r'.*\sT=(.*?) from <'}, 'exim')
    # the postfix patterns are untouched
    assert p._REGEXES['postfix'] == p._BUILTIN_REGEXES['postfix']
    monkeypatch.setattr(settings, 'mta', 'exim')
    lm = parse_message('<= alice@example.org H=mail.example.org [198.51.100.20]:52344 I=[192.0.2.1]:25 P=esmtp S=2048 '
                       'id=x1@example.org T=Unquoted subject line from <alice@example.org> for bob@example.com')
    assert lm['subject'] == 'Unquoted subject line'
    assert lm['size'] == 2.0 and lm['mail_from'] == 'alice@example.org'


def test_exim_relay_override_reaches_the_recipient_record(overrides, monkeypatch):
    monkeypatch.setattr(settings, 'mta', 'exim')
    line = '=> bob@example.net R=dnslookup T=remote_smtp H=mx.example.net/198.51.100.30 C="250 OK"'
    assert parse_message(line)['_rcpt']['relay'] == {'host': '', 'ip': '', 'port': ''}
    overrides({'relay': r'.*\sH=([^\s/]+)/(\S+)()'}, 'exim')
    lm = parse_message(line)
    assert lm['relay'] == {'host': 'mx.example.net', 'ip': '198.51.100.30', 'port': ''}
    assert lm['_rcpt']['relay'] == {'host': 'mx.example.net', 'ip': '198.51.100.30', 'port': ''}
    assert lm['_rcpt']['to'] == 'bob@example.net' and lm['_rcpt']['status'] == {'code': 'sent', 'message': '250 OK'}


_SUB = '''
import asyncio, json, sys
sys.path.insert(0, {root!r})
from mlp.main import import_log, build_documents
out = asyncio.run(import_log({path!r}))
print(json.dumps(build_documents(out, convert_time=str), default=str))
'''


def test_environment_overrides_end_to_end(tmp_path):
    """The variables are read at startup; a bad one is logged and does not stop the import."""
    log = tmp_path / 'mainlog'
    log.write_text(
        '2025-02-15 10:00:00 1sFUlr-000rus-Io <= alice@example.org H=mail.example.org [198.51.100.20]:52344 '
        'I=[192.0.2.1]:25 P=esmtp S=2048 id=abc123@example.org T=Hello there from <alice@example.org> for bob@example.com\n'
        '2025-02-15 10:00:01 1sFUlr-000rus-Io => bob <bob@example.com> R=localuser T=local_delivery\n'
        '2025-02-15 10:00:01 1sFUlr-000rus-Io Completed\n', encoding='utf-8')
    env = dict(os.environ, MTA='exim', PYTHONIOENCODING='utf-8',
               PARSER_SUBJECT_REGEX=r'.*\sT=(.*?) from <', PARSER_SIZE_REGEX='(')
    res = subprocess.run([sys.executable, '-c', _SUB.format(root=ROOT, path=str(log))], env=env,
                         capture_output=True, text=True, encoding='utf-8')
    assert res.returncode == 0, res.stderr
    assert 'PARSER_SIZE_REGEX is not a valid regular expression' in res.stdout + res.stderr   # console log handler
    d = json.loads(res.stdout.strip().splitlines()[-1])[0]
    assert d['subject'] == 'Hello there'
    assert d['size'] == 2.0                       # built-in pattern kept
    assert d['mail_to'] == 'bob@example.com' and d['status']['code'] == 'sent'
