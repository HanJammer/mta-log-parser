/**
 * Synthetic message headers for the Exchange Online mock entries (tenants with `headers = true`): authentication
 * results, spam levels and hops the way the importer builds them. Example domains and documentation addresses only.
 */
import type { Email, Hop, LogLine, MailAuth } from '../types';

const PROFILES: Array<{ auth: MailAuth; slowHop?: number }> = [
  {
    auth: { source: 'authentication-results', spf: 'pass', spf_domain: 'example.org', dkim: 'pass', dkim_domains: ['example.org'],
      dkim_signatures: [{ result: 'pass', domain: 'example.org', selector: 'selector1' }], dmarc: 'pass', dmarc_action: 'none',
      dmarc_from: 'example.org', compauth: 'pass', compauth_reason: '100', received_spf: 'pass', scl: 1, bcl: 0, sfv: 'NSPM',
      cip: '198.51.100.31', country: 'PL', ptr: 'mail-out.example.org', helo: 'mail-out.example.org', direction: 'INB', auth_as: 'Anonymous' },
  },
  {
    // a newsletter signed by its mailing service, sender domain not aligned
    auth: { source: 'authentication-results', spf: 'softfail', spf_domain: 'bounce.mailer.example.net', dkim: 'pass',
      dkim_domains: ['example.net', 'mailer.example.net'],
      dkim_signatures: [{ result: 'fail', domain: 'example.net', selector: 's1' }, { result: 'pass', domain: 'mailer.example.net', selector: 'k2' }],
      dmarc: 'bestguesspass', dmarc_action: 'none', dmarc_from: 'example.net', compauth: 'pass', compauth_reason: '109',
      received_spf: 'softfail', scl: 1, bcl: 5, sfv: 'NSPM', cip: '203.0.113.77', country: 'DE', ptr: 'out7.mailer.example.net', direction: 'INB' },
    slowHop: 2,
  },
  {
    // spoofed sender, delivered to junk
    auth: { source: 'authentication-results', spf: 'fail', spf_domain: 'example.com', dkim: 'none', dmarc: 'fail',
      dmarc_action: 'quarantine', dmarc_from: 'example.com', compauth: 'fail', compauth_reason: '000', received_spf: 'fail',
      scl: 6, bcl: 0, sfv: 'SPM', cip: '192.0.2.44', country: 'NL', direction: 'INB', auth_as: 'Anonymous' },
    slowHop: 1,
  },
  {
    // internal mail: filtering bypassed, only ARC results
    auth: { source: 'arc-authentication-results', spf: 'pass', spf_domain: 'example.com', dkim: 'none', dmarc: 'pass',
      dmarc_from: 'example.com', scl: -1, sfv: 'SKN', direction: 'INT', auth_as: 'Internal' },
  },
];

const shift = (iso: string, s: number) => new Date(Date.parse(iso) + s * 1000).toISOString().replace('.000Z', '+00:00');

function hopsFor(t: string, from: string, slow?: number): Hop[] {
  const delays = [0, 2, 1, 3];
  if (slow !== undefined) delays[slow] = slow === 1 ? 754 : 95;
  const path: Array<Omit<Hop, 'hop' | 'time' | 'delay'>> = [
    { from: 'client.example.org', from_ip: '198.51.100.7', by: from, with: 'ESMTPSA', tls: 'TLS1_3' },
    { from, from_ip: '198.51.100.31', by: 'am6p1.eurprd01.prod.example.net', with: 'Microsoft SMTP Server', tls: 'TLS1_3' },
    { from: 'am6p1.eurprd01.prod.example.net', by: 'am0p1.eurprd01.prod.example.net', with: 'Microsoft SMTP Server', tls: 'TLS1_2' },
    { from: 'am0p1.eurprd01.prod.example.net', by: 'am0p2.eurprd01.prod.example.net', with: 'HTTPS' },
  ];
  let at = -delays.reduce((a, b) => a + b, 0);
  return path.map((p, i) => {
    at += delays[i];
    return { hop: i + 1, ...p, time: shift(t, at), delay: i === 0 ? null : delays[i] };
  });
}

/** Two of every three entries get headers; the others stay as without `headers = true`. */
export function withMockHeaders(e: Email, i: number): Email {
  if (i % 3 === 2 || !e.timestamp) return e;
  const { auth, slowHop } = PROFILES[i % PROFILES.length];
  const hops = hopsFor(e.timestamp, 'mail-out.example.org', slowHop);
  const header = (name: string, value: string): LogLine => ({ timestamp: e.timestamp ?? '', queue_id: e.queue_id, message: `Header ${name}: ${value}` });
  const received = [...hops]
    .reverse()
    .map((h) => header('Received', `from ${h.from} by ${h.by} with ${h.with}; ${new Date(h.time ?? '').toUTCString()}`));
  const ar = [`spf=${auth.spf} smtp.mailfrom=${auth.spf_domain ?? 'example.com'}`, `dkim=${auth.dkim}`, `dmarc=${auth.dmarc} header.from=${auth.dmarc_from}`]
    .concat(auth.compauth ? [`compauth=${auth.compauth} reason=${auth.compauth_reason}`] : [])
    .join('; ');
  const lines = [
    ...received,
    header(auth.source === 'arc-authentication-results' ? 'ARC-Authentication-Results' : 'Authentication-Results', ar),
    header('X-MS-Exchange-Organization-SCL', String(auth.scl)),
    header('X-Forefront-Antispam-Report', `CIP:${auth.cip ?? ''};CTRY:${auth.country ?? ''};SCL:${auth.scl};SFV:${auth.sfv};DIR:${auth.direction};`),
    header('Message-ID', e.message_id ?? ''),
  ];
  return { ...e, auth, hops, lines: [...(e.lines ?? []), ...lines] };
}
