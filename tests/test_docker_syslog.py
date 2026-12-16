"""A Postfix in a container logging to stdout, forwarded by Docker's syslog driver: the syslog line is nested."""
import os
from datetime import datetime, timezone

from conftest import FIXTURES

from mlp import main as mlp_main
from mlp.parser import split_syslog

LINE = ('2026-11-03T09:12:05.204417+01:00 dockerhost01 relay-a-postfix-1[2204]: Nov  3 08:12:05 mailrelay '
        'postfix/smtpd[41]: 3F2A1B7C9E0: client=unknown[192.0.2.61]')


def test_split_nested_line():
    assert split_syslog(LINE, 32) == ('relay-a-postfix-1', 'postfix/smtpd', '41',
                                      '3F2A1B7C9E0: client=unknown[192.0.2.61]')
    plain = '2026-11-03T09:12:05.204417+01:00 mx08 postfix/smtpd[41]: 3F2A1B7C9E0: client=unknown[192.0.2.61]'
    assert split_syslog(plain, 32) == ('mx08', 'postfix/smtpd', '41', '3F2A1B7C9E0: client=unknown[192.0.2.61]')
    # a log tag with the container id: a recreated container stays the same server
    tagged = LINE.replace('relay-a-postfix-1[2204]', 'relay-a-5e6f7a8b9c0d[2204]')
    assert split_syslog(tagged, 32)[0] == 'relay-a'
    # a message that only starts with a capital letter is left alone
    other = '2026-11-03T09:12:05+01:00 mx08 app[1]: Nov report sent to postfix/x[1]: nothing'
    assert split_syslog(other, 25)[0] == 'mx08'


def test_containers_are_servers_of_their_own():
    importer = mlp_main.LogImporter()
    importer.feed_file(os.path.join(FIXTURES, 'postfix_docker.log'))
    docs = {d['id']: d for d in mlp_main.build_documents(importer.result())}
    assert set(docs) == {'relay-a-postfix-1:3F2A1B7C9E0', 'relay-b-postfix-1:7A0B2C3D4E5'}
    a = docs['relay-a-postfix-1:3F2A1B7C9E0']
    assert a['host'] == 'relay-a-postfix-1' and a['status']['code'] == 'sent' and a['service'] == 'smtpd'
    assert a['mail_from'] == 'erp@example.com' and a['mail_to'] == 'jan@example.org'
    assert a['message_id'] == '20261103081205.4711@app.example.com'
    assert a['client']['ip'] == '192.0.2.61' and a['relay']['host'] == 'm365-proxy'
    # the outer time (with its zone), not the container's UTC wall clock without a year
    assert a['timestamp'] == datetime(2026, 11, 3, 8, 12, 5, 204417, tzinfo=timezone.utc)
    assert docs['relay-b-postfix-1:7A0B2C3D4E5']['status']['code'] == 'bounced'
