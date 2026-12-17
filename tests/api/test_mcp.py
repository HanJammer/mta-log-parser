"""MCP server /mcp (2.10): transport, lifecycle of both protocol eras, tools, prompts, auth."""
import pytest

from api.test_api_v1 import _switches, bearer, make_token  # noqa: F401  (autouse fixture: switches on)
from mlp import mcp, settings

pytestmark = pytest.mark.asyncio

WINDOW = {'since': '2026-10-01T00:00:00Z', 'until': '2026-11-01T00:00:00Z'}


async def rpc(client, value, method, params=None, msg_id=1, headers=None):
    body = {'jsonrpc': '2.0', 'id': msg_id, 'method': method}
    if params is not None:
        body['params'] = params
    h = {**bearer(value), 'Accept': 'application/json, text/event-stream', **(headers or {})}
    return await client.post('/mcp', json=body, headers=h)


def modern(method, params=None, name=None, version=mcp.MODERN):
    p = dict(params or {})
    p['_meta'] = {mcp.META_VERSION: version, mcp.META_CAPS: {}, 'io.modelcontextprotocol/clientInfo':
                  {'name': 'test', 'version': '1'}}
    h = {'MCP-Protocol-Version': version, 'Mcp-Method': method}
    if name is not None:
        h['Mcp-Name'] = name
    return p, h


async def call(client, value, tool, args=None):
    res = await rpc(client, value, 'tools/call', {'name': tool, 'arguments': args or {}},
                    headers={'MCP-Protocol-Version': '2025-11-25'})
    assert res.status_code == 200, await res.get_data(as_text=True)
    return (await res.get_json())['result']


async def test_legacy_lifecycle(client, user):
    value, _ = await make_token(scopes=['mcp'])
    res = await rpc(client, value, 'initialize', {'protocolVersion': '2025-06-18', 'capabilities': {},
                                                  'clientInfo': {'name': 'test', 'version': '1'}})
    assert res.status_code == 200 and res.headers['Content-Type'].startswith('application/json')
    assert 'Mcp-Session-Id' not in res.headers
    result = (await res.get_json())['result']
    assert result['protocolVersion'] == '2025-06-18'
    assert set(result['capabilities']) == {'tools', 'prompts'} and result['serverInfo']['name'] == 'mta-log-parser'
    assert 'instructions' in result
    # an unknown version: the server's latest legacy version
    res = await rpc(client, value, 'initialize', {'protocolVersion': '1999-01-01', 'capabilities': {}})
    assert (await res.get_json())['result']['protocolVersion'] == '2025-11-25'
    res = await client.post('/mcp', json={'jsonrpc': '2.0', 'method': 'notifications/initialized'}, headers=bearer(value))
    assert res.status_code == 202 and await res.get_data() == b''
    res = await rpc(client, value, 'ping', headers={'MCP-Protocol-Version': '2025-11-25'})
    assert (await res.get_json()) == {'jsonrpc': '2.0', 'id': 1, 'result': {}}
    # an unsupported protocol header
    res = await rpc(client, value, 'ping', headers={'MCP-Protocol-Version': '2024-01-01'})
    assert res.status_code == 400 and (await res.get_json())['error']['code'] == -32022
    # unknown method (legacy: a JSON-RPC error)
    res = await rpc(client, value, 'resources/list')
    assert (await res.get_json())['error']['code'] == -32601


async def test_modern_requests(client, user):
    value, _ = await make_token(scopes=['mcp'])
    params, h = modern('server/discover')
    res = await rpc(client, value, 'server/discover', params, headers=h)
    result = (await res.get_json())['result']
    assert res.status_code == 200 and result['resultType'] == 'complete'
    assert mcp.MODERN in result['supportedVersions'] and result['cacheScope'] == 'private'
    assert result['_meta'][mcp.META_SERVER]['name'] == 'mta-log-parser'
    params, h = modern('tools/list')
    result = (await (await rpc(client, value, 'tools/list', params, headers=h)).get_json())['result']
    assert result['resultType'] == 'complete' and result['ttlMs'] > 0 and len(result['tools']) == len(mcp.TOOLS)
    params, h = modern('tools/call', {'name': 'whoami', 'arguments': {}}, name='whoami')
    result = (await (await rpc(client, value, 'tools/call', params, headers=h)).get_json())['result']
    assert result['resultType'] == 'complete' and result['structuredContent']['login'] == 'admin'
    # header / body mismatches, missing headers, unsupported version, unknown method
    params, h = modern('tools/list')
    res = await rpc(client, value, 'tools/list', params, headers={**h, 'Mcp-Method': 'prompts/list'})
    assert res.status_code == 400 and (await res.get_json())['error']['code'] == -32020
    res = await rpc(client, value, 'tools/list', params, headers={'MCP-Protocol-Version': mcp.MODERN})
    assert res.status_code == 400 and (await res.get_json())['error']['code'] == -32020
    params, h = modern('tools/call', {'name': 'whoami'}, name='list_servers')
    res = await rpc(client, value, 'tools/call', params, headers=h)
    assert res.status_code == 400 and (await res.get_json())['error']['code'] == -32020
    params, h = modern('tools/list', version='2099-01-01')
    res = await rpc(client, value, 'tools/list', params, headers=h)
    body = await res.get_json()
    assert res.status_code == 400 and body['error']['code'] == -32022
    assert body['error']['data']['requested'] == '2099-01-01' and mcp.MODERN in body['error']['data']['supported']
    params, h = modern('resources/list')
    res = await rpc(client, value, 'resources/list', params, headers=h)
    assert res.status_code == 404 and (await res.get_json())['error']['code'] == -32601
    params, h = modern('tools/list')
    del params['_meta'][mcp.META_CAPS]
    res = await rpc(client, value, 'tools/list', params, headers=h)
    assert res.status_code == 400 and (await res.get_json())['error']['code'] == -32602


async def test_transport_errors(client, user, monkeypatch):
    value, _ = await make_token(scopes=['mcp'])
    for method in ('GET', 'DELETE', 'PUT'):
        res = await client.open('/mcp', method=method, headers=bearer(value))
        assert res.status_code == 405 and res.headers['Allow'] == 'POST', method
    res = await client.post('/mcp', data='{not json', headers={**bearer(value), 'Content-Type': 'application/json'})
    assert res.status_code == 400 and (await res.get_json())['error']['code'] == -32700
    res = await client.post('/mcp', json=[{'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}], headers=bearer(value))
    assert res.status_code == 400 and (await res.get_json())['error']['code'] == -32600
    res = await client.post('/mcp', json={'id': 1, 'method': 'ping'}, headers=bearer(value))
    assert res.status_code == 400
    # Origin: browsers only from the configured origins (DNS rebinding)
    res = await rpc(client, value, 'ping', headers={'Origin': 'http://evil.example'})
    assert res.status_code == 403
    res = await rpc(client, value, 'ping', headers={'Origin': 'http://localhost'})
    assert res.status_code == 403
    monkeypatch.setattr(settings, 'mcp_allowed_origins', ['http://localhost:6274'])
    assert (await rpc(client, value, 'ping', headers={'Origin': 'http://localhost:6274'})).status_code == 200


async def test_auth_errors(client, user):
    res = await client.post('/mcp', json={'jsonrpc': '2.0', 'id': 1, 'method': 'ping'})
    assert res.status_code == 401 and res.headers['WWW-Authenticate'].startswith('Bearer')
    res = await rpc(client, 'mlp_' + 'x' * 43, 'ping')
    assert res.status_code == 401
    api_only, _ = await make_token(scopes=['api'])
    res = await rpc(client, api_only, 'ping')
    assert res.status_code == 403 and 'scope="mcp"' in res.headers['WWW-Authenticate']


TOOL_CALLS = [
    ('whoami', {}), ('list_servers', {}),
    ('search_messages', {**WINDOW, 'filters': {'status.code__eq': 'deferred,bounced'}, 'limit': 5}),
    ('get_message', {'id': 'mx08:25CF61E7BCF'}), ('get_message_route', {'id': 'mx08:25CF61E7BCF'}),
    ('delivery_problems', {**WINDOW, 'group_by': 'recipient_domain'}),
    ('top_talkers', {**WINDOW, 'kind': 'relays'}), ('traffic_stats', {**WINDOW, 'bucket': 'day'}),
    ('spam_campaigns', {**WINDOW, 'min_count': 1, 'group_by': ['sender_domain']}), ('mail_flows', WINDOW),
]


def test_every_tool_is_tested_and_read_only():
    assert {t for t, _ in TOOL_CALLS} == set(mcp.TOOLS_BY_NAME)
    for t in mcp.tool_list():
        assert t['annotations']['readOnlyHint'] is True and t['inputSchema']['type'] == 'object'
        assert len(t['description']) > 40


@pytest.mark.parametrize('tool,args', TOOL_CALLS)
async def test_every_tool(client, user, tool, args):
    value, _ = await make_token(scopes=['mcp'])
    res = await rpc(client, value, 'tools/list')
    assert tool in {t['name'] for t in (await res.get_json())['result']['tools']}
    result = await call(client, value, tool, args)
    assert result['isError'] is False, result['content']
    assert isinstance(result['structuredContent'], dict)
    assert result['content'][0]['type'] == 'text' and result['content'][0]['text']


async def test_tool_results_and_errors(client, user, monkeypatch):
    value, _ = await make_token(scopes=['mcp'])
    res = await call(client, value, 'search_messages', {**WINDOW, 'filters': {'mail_from': 'alice'}})
    assert res['structuredContent']['total'] == 2 and 'alice@example.com' in res['content'][0]['text']
    res = await call(client, value, 'get_message', {'id': 'mx08:25CF61E7BCF'})
    assert res['structuredContent']['lines'] and 'queued as XYZ123' in res['content'][0]['text']
    monkeypatch.setattr(settings, 'mcp_include_log_lines', False)
    res = await call(client, value, 'get_message', {'id': 'mx08:25CF61E7BCF'})
    assert 'lines' not in res['structuredContent'] and res['structuredContent']['lines_omitted']
    assert 'queued as XYZ123' not in res['content'][0]['text']
    # tool errors are results, not protocol errors
    for tool, args in (('get_message', {'id': 'nope'}), ('get_message', {}),
                       ('search_messages', {'filters': {'password': 'x'}}), ('search_messages', {'since': 'soon'}),
                       ('search_messages', {'limit': 'many'}), ('whoami', {'extra': 1}),
                       ('delivery_problems', {'group_by': 'planet'}), ('search_messages', {'filters': {'host': {'a': 1}}})):
        res = await call(client, value, tool, args)
        assert res['isError'] is True, (tool, args)
        assert res['content'][0]['text'].startswith('Error'), (tool, args)
    res = await rpc(client, value, 'tools/call', {'name': 'drop_tables', 'arguments': {}})
    assert (await res.get_json())['error']['code'] == -32602
    # relative times
    res = await call(client, value, 'search_messages', {'since': '2d'})
    assert res['structuredContent']['window']['defaulted'] is False


async def test_output_is_capped(client, user, monkeypatch):
    value, _ = await make_token(scopes=['mcp'])
    monkeypatch.setattr(mcp, 'MAX_TEXT', 200)
    res = await call(client, value, 'search_messages', {**WINDOW, 'limit': 50})
    assert res['structuredContent']['truncated'] is True and 'Narrow the query' in res['content'][0]['text']


async def test_prompts(client, user):
    value, _ = await make_token(scopes=['mcp'])
    res = await rpc(client, value, 'prompts/list')
    names = [p['name'] for p in (await res.get_json())['result']['prompts']]
    assert names == ['debug_delivery', 'investigate_spam', 'explain_bounce']
    res = await rpc(client, value, 'prompts/get', {'name': 'debug_delivery', 'arguments': {'domain': 'example.org'}})
    msg = (await res.get_json())['result']['messages'][0]
    assert msg['role'] == 'user' and 'example.org' in msg['content']['text'] and '24h' in msg['content']['text']
    res = await rpc(client, value, 'prompts/get', {'name': 'debug_delivery', 'arguments': {}})
    assert (await res.get_json())['error']['code'] == -32602
    res = await rpc(client, value, 'prompts/get', {'name': 'nope'})
    assert (await res.get_json())['error']['code'] == -32602
