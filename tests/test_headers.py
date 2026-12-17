"""mlp.headers: authentication results and hops from synthetic headers (realistic shapes, example names only)."""
from datetime import datetime, timezone

from mlp import headers as H

UTC = timezone.utc

# An incoming message as Exchange Online stores it (top header first), folded where Microsoft folds.
INBOUND = [
    ('Received', 'from AM0PR01MB0001.eurprd01.prod.example.net (2001:db8:208::1) by\r\n'
                 ' AM0PR01MB0002.eurprd01.prod.example.net with HTTPS; Mon, 14 Dec 2026 11:30:07 +0000'),
    ('Received', 'from AM6P1.eurprd01.prod.example.net (2001:db8:20b::3) by AM0PR01MB0001.eurprd01.prod.example.net'
                 '\r\n (2001:db8:208::1) with Microsoft SMTP Server (version=TLS1_2,\r\n'
                 ' cipher=TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384) id 15.20.8000.1; Mon, 14 Dec 2026\r\n'
                 ' 11:30:05 +0000'),
    ('Received', 'from mail.example.com (192.0.2.10) by AM6P1.eurprd01.prod.example.net (192.0.2.20) with\r\n'
                 ' Microsoft SMTP Server (version=TLS1_3, cipher=TLS_AES_256_GCM_SHA384) id\r\n'
                 ' 15.20.8000.2 via Frontend Transport; Mon, 14 Dec 2026 11:30:02 +0000'),
    ('Received', 'from [198.51.100.7] (client.example.com [198.51.100.7])\r\n\t(authenticated bits=0)\r\n'
                 '\tby mail.example.com (Postfix) with ESMTPSA id 4F1A2B3C4D\r\n\tfor <bob@example.net>;'
                 ' Mon, 14 Dec 2026 12:29:58 +0100 (CET)'),
    ('Authentication-Results', 'spf=pass (sender IP is 192.0.2.10)\r\n smtp.mailfrom=example.com; dkim=pass'
                               ' (signature was verified)\r\n header.d=example.com;dmarc=pass action=none\r\n'
                               ' header.from=example.com;compauth=pass reason=100'),
    ('Received-SPF', 'Pass (protection.example.net: domain of example.com designates\r\n 192.0.2.10 as permitted'
                     ' sender) receiver=protection.example.net;\r\n client-ip=192.0.2.10; helo=mail.example.com; pr=C'),
    ('X-MS-Exchange-Organization-SCL', '1'),
    ('X-Forefront-Antispam-Report', 'CIP:192.0.2.10;CTRY:PL;LANG:en;SCL:1;SRV:;IPV:NLI;SFV:NSPM;H:mail.example.com;'
                                    'PTR:mail.example.com;CAT:NONE;SFS:(13230040)(4636009);DIR:INB;'),
    ('X-Microsoft-Antispam', 'BCL:0;ARA:13230040|4636009;'),
    ('X-MS-Exchange-Organization-AuthAs', 'Anonymous'),
    ('Subject', 'Quarterly report'),
]


def test_analyze_auth_inbound():
    a = H.analyze_auth(INBOUND)
    assert a == {
        'source': 'authentication-results', 'spf': 'pass', 'spf_domain': 'example.com', 'dkim': 'pass',
        'dkim_domains': ['example.com'], 'dkim_signatures': [{'result': 'pass', 'domain': 'example.com'}],
        'dmarc': 'pass', 'dmarc_action': 'none', 'dmarc_from': 'example.com', 'compauth': 'pass',
        'compauth_reason': '100', 'received_spf': 'pass', 'scl': 1, 'bcl': 0, 'sfv': 'NSPM', 'cip': '192.0.2.10',
        'country': 'PL', 'ptr': 'mail.example.com', 'helo': 'mail.example.com', 'direction': 'INB',
        'auth_as': 'Anonymous',
    }


def test_rfc8601_with_authserv_id_and_several_dkim_signatures():
    value = ('mx.example.net;\r\n dkim=fail reason="signature verification failed" header.d=example.org'
             ' header.s=sel1 header.b="AbC1";\r\n dkim=pass (2048-bit key) header.d=mailer.example.com header.s=s2;'
             '\r\n spf=softfail (example.net: 198.51.100.9 is neither permitted nor denied) smtp.mailfrom='
             '"bounce+x@mailer.example.com";\r\n dmarc=fail (p=REJECT sp=REJECT dis=QUARANTINE)'
             ' header.from=example.org; compauth=fail reason=001')
    a = H.analyze_auth([('Authentication-Results', value)])
    assert a['spf'] == 'softfail' and a['spf_domain'] == 'mailer.example.com'
    assert a['dkim'] == 'pass'
    assert a['dkim_domains'] == ['example.org', 'mailer.example.com']
    assert a['dkim_signatures'] == [{'result': 'fail', 'domain': 'example.org', 'selector': 'sel1'},
                                    {'result': 'pass', 'domain': 'mailer.example.com', 'selector': 's2'}]
    assert a['dmarc'] == 'fail' and a['dmarc_from'] == 'example.org' and 'dmarc_action' not in a
    assert a['compauth'] == 'fail' and a['compauth_reason'] == '001'


def test_topmost_authentication_results_wins_and_arc_is_a_fallback():
    hs = [('Authentication-Results', 'spf=fail smtp.mailfrom=example.net; dmarc=fail action=quarantine'
                                     ' header.from=example.net'),
          ('Authentication-Results', 'mx.example.net; spf=pass smtp.mailfrom=example.net')]   # sender-supplied
    assert H.analyze_auth(hs)['spf'] == 'fail'
    assert H.analyze_auth(hs)['dmarc_action'] == 'quarantine'
    arc = [('ARC-Authentication-Results', 'i=1; mx.example.org 1; spf=fail smtp.mailfrom=example.com'),
           ('ARC-Authentication-Results', 'i=2; mx.example.net 1; spf=pass smtp.mailfrom=example.com;'
                                          ' dkim=none (message not signed) header.d=none'),
           ('Authentication-Results', 'mx.example.net; none')]
    a = H.analyze_auth(arc)
    assert a['source'] == 'arc-authentication-results' and a['spf'] == 'pass' and a['dkim'] == 'none'


def test_scl_minus_one_and_values_out_of_range():
    assert H.analyze_auth([('X-MS-Exchange-Organization-SCL', '-1')])['scl'] == -1
    assert 'scl' not in H.analyze_auth([('X-MS-Exchange-Organization-SCL', '42')])
    # SCL from the anti-spam report when the organisation header is missing
    assert H.analyze_auth([('X-Forefront-Antispam-Report', 'SFV:SPM;SCL:5;')])['scl'] == 5
    assert 'bcl' not in H.analyze_auth([('X-Microsoft-Antispam', 'BCL:x;')])


def test_garbage_gives_nothing():
    junk = [('Authentication-Results', ';;;(((('), ('Authentication-Results', '=pass'), ('Received-SPF', '  '),
            ('X-Forefront-Antispam-Report', ':::;'), ('Received', ''), ('Received', 'garbage without parts')]
    assert H.analyze_auth(junk) == {}
    hops = H.hops(junk)
    assert [h['hop'] for h in hops] == [1, 2]
    assert all(h['time'] is None and h['delay'] is None for h in hops)


def test_hops_in_delivery_order_with_delays():
    hops = H.hops(INBOUND)
    assert [h['hop'] for h in hops] == [1, 2, 3, 4]
    first = hops[0]
    assert first['from'] == '198.51.100.7'
    assert first['by'] == 'mail.example.com' and first['with'] == 'ESMTPSA'
    assert first['from_ip'] == '198.51.100.7'
    assert first['time'] == '2026-12-14T11:29:58+00:00' and first['delay'] is None
    second = hops[1]
    assert second['from'] == 'mail.example.com' and second['by'] == 'am6p1.eurprd01.prod.example.net'
    assert second['with'] == 'Microsoft SMTP Server' and second['tls'] == 'TLS1_3'
    assert second['from_ip'] == '192.0.2.10' and second['delay'] == 4
    assert hops[2]['delay'] == 3 and hops[2]['tls'] == 'TLS1_2'
    assert hops[3]['with'] == 'HTTPS' and hops[3]['delay'] == 2


def test_negative_delay_is_clock_skew():
    hs = [('Received', 'from b.example.net by c.example.net with SMTP; Mon, 14 Dec 2026 11:00:00 +0000'),
          ('Received', 'from a.example.net by b.example.net with SMTP; Mon, 14 Dec 2026 11:00:30 +0000')]
    assert [h['delay'] for h in H.hops(hs)] == [None, 0]


def test_delay_skips_a_hop_without_time():
    hs = [('Received', 'from c.example.net by d.example.net; 14 Dec 2026 11:01:00 +0000'),
          ('Received', 'from b.example.net by c.example.net'),
          ('Received', 'from a.example.net by b.example.net; 14 Dec 2026 11:00:00 +0000')]
    assert [h['delay'] for h in H.hops(hs)] == [None, None, 60]


def test_parse_date_variants():
    want = datetime(2026, 12, 14, 11, 30, tzinfo=UTC)
    for text in ('Mon, 14 Dec 2026 11:30:00 +0000', '14 Dec 2026 12:30:00 +0100 (CET)',
                 'Mon, 14 Dec 2026 11:30:00.1234567 +0000', 'Mon, 14 Dec 2026 06:30:00 EST',
                 '  Mon,\r\n 14 Dec 2026 11:30:00 GMT', '14 Dec 2026 11:30 +0000'):
        assert H.parse_date(text) == want, text
    for text in ('', 'yesterday', '99 Foo 2026 99:99:99 +0000', None):
        assert H.parse_date(text) is None


def test_received_parts():
    r = H.parse_received('from mx.example.org (mx.example.org [203.0.113.5]) by mx08.example.com (Postfix) with '
                         'ESMTPS id 4F1A2B3C4D for <bob@example.com>; Mon, 14 Dec 2026 11:30:00 +0000')
    assert r['from'] == 'mx.example.org' and r['from_ip'] == '203.0.113.5' and r['by'] == 'mx08.example.com'
    assert r['with'] == 'ESMTPS' and r['id'] == '4F1A2B3C4D'
    r = H.parse_received('by mx09.example.com (Postfix, from userid 0) id 1A2B3C; Mon, 14 Dec 2026 11:30:00 +0000')
    assert 'from' not in r and r['by'] == 'mx09.example.com'
    r = H.parse_received('from mx.example.org (mx.example.org [IPv6:2001:db8::25]) by mx09.example.com (Postfix) '
                         'with ESMTPS id 1A2B3C; Mon, 14 Dec 2026 11:30:00 +0000')
    assert r['from_ip'] == '2001:db8::25' and r['from'] == 'mx.example.org'
    r = H.parse_received('from a.example.net (using TLSv1.3 with cipher TLS_AES_256_GCM_SHA384) by b.example.net')
    assert r['tls'] == 'TLS1_3' and r['time'] is None


def test_normalize():
    assert H.normalize([{'name': 'Received', 'value': 'x'}, {'name': '', 'value': 'y'}, {'value': 'z'}, 'junk',
                        ('A', 'b'), {'name': 'N', 'value': None}]) == [('Received', 'x'), ('A', 'b')]
    assert H.normalize(None) == []


def test_comments_and_quotes():
    assert H.strip_comments('a (b (c) d) e "f (g)" h (unclosed').split() == ['a', 'e', '"f', '(g)"', 'h']
