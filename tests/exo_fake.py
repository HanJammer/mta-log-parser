"""Fake Microsoft Graph and helpers for the Exchange Online tests (tests/test_exchange_online.py, tests/api)."""
import json
import urllib.parse
from datetime import datetime, timezone

from mlp import exchange_online as exo

UTC = timezone.utc
NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
TENANT_ID = '11111111-2222-3333-4444-555555555555'
CLIENT_ID = '66666666-7777-8888-9999-000000000000'


def rec(tid, to, status='Delivered', at='2026-12-14T11:30:00Z', **kw):
    row = {'id': tid, 'messageId': f'<{tid}@example.com>', 'receivedDateTime': at, 'senderAddress': 'alice@example.com',
           'recipientAddress': to, 'subject': 'Quarterly report', 'size': 20480, 'fromIP': '192.0.2.10', 'toIP': '',
           'status': status}
    row.update(kw)
    return row


class FakeGraph:
    """Answers the token and message trace requests; records every request."""

    def __init__(self, pages=None, details=None, token_status=200, trace_status=200, page_size=2, detail_errors=()):
        self.rows = list(pages or [])
        self.details = details or {}
        self.token_status = token_status
        self.trace_status = trace_status
        self.page_size = page_size
        self.detail_errors = set(detail_errors)
        self.requests = []
        self.tokens = 0

    def __call__(self, method, url, data, headers):
        self.requests.append((method, url, data, headers))
        if url.startswith(exo.LOGIN_URL):
            self.tokens += 1
            if self.token_status != 200:
                return exo.Response(self.token_status, {}, json.dumps({
                    'error': 'invalid_client', 'error_description':
                    'AADSTS7000215: Invalid client secret provided. Trace ID: x Correlation ID: y Timestamp: z',
                    'error_codes': [7000215]}).encode())
            return exo.Response(200, {}, json.dumps({'token_type': 'Bearer', 'expires_in': 3599,
                                                     'access_token': 'token-123'}).encode())
        assert headers['Authorization'] == 'Bearer token-123'
        if self.trace_status != 200:
            return exo.Response(self.trace_status, {}, json.dumps({'error': {
                'code': 'Forbidden', 'message': 'Missing role'}}).encode())
        if 'getDetailsByRecipient' in url:
            to = urllib.parse.unquote(url.split("recipientAddress='")[1].rstrip("')")).replace("''", "'")
            if to in self.detail_errors:
                return exo.Response(400, {}, json.dumps({'error': {'code': 'BadRequest',
                                                                   'message': 'Invalid recipient'}}).encode())
            return exo.Response(200, {}, json.dumps({'value': self.details.get(to, [])}).encode())
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        flt = q['$filter'][0]
        start, end = [datetime.fromisoformat(v.replace('Z', '+00:00'))
                      for v in (flt.split(' ge ')[1].split(' and ')[0], flt.split(' le ')[1])]
        rows = [r for r in self.rows if start <= datetime.fromisoformat(r['receivedDateTime'].replace('Z', '+00:00'))
                <= end]
        skip = int(q.get('$skiptoken', ['0'])[0])
        page = rows[skip:skip + self.page_size]
        body = {'value': page}
        if skip + self.page_size < len(rows):
            body['@odata.nextLink'] = url.split('&$skiptoken')[0] + f'&$skiptoken={skip + self.page_size}'
        return exo.Response(200, {}, json.dumps(body).encode())

    def trace_calls(self):
        return [u for m, u, d, h in self.requests if exo.TRACES_PATH in u and 'getDetails' not in u]


class Saver:
    def __init__(self, errors=0):
        self.docs = []
        self.errors = errors

    async def __call__(self, docs):
        self.docs.extend(docs)
        return {'errors': self.errors}

    def by_id(self):
        return {d['id']: d for d in self.docs}


def write_config(tmp_path, text):
    (tmp_path / 'tenants.toml').write_text(text, encoding='utf-8')


SECRET_TENANT = f'''
[[tenant]]
name = "tenant-a"
tenant_id = "{TENANT_ID}"
client_id = "{CLIENT_ID}"
client_secret = "s3cr3t"
'''
