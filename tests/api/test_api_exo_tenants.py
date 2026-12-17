"""
Exchange Online tenants in the administration panel (2.9, mlp.exo_tenants): storage with encrypted write-only secrets,
certificate uploads, the legacy TOML file and its precedence, rename rules, the import reading the panel, the test
endpoint (fake Microsoft Graph), admin-only access and the CSRF guard. Also the flows caps as panel settings.
"""
import base64
import json
import logging
import urllib.parse
from datetime import timedelta
from functools import lru_cache

import pytest

from api.api_helpers import CSRF, login, post
from exo_fake import CLIENT_ID, NOW, SECRET_TENANT, TENANT_ID, FakeGraph, Saver, rec, write_config
from mlp import access, auth, config_store, core, flows, settings
from mlp import exchange_online as exo
from mlp import exo_tenants
from mlp import main as mlp_main

pytestmark = pytest.mark.asyncio

BASE = '/api/admin/exchange-online'
SECRET = 'panel-s3cr3t-value'


@pytest.fixture(autouse=True)
def exo_env(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, 'import_exchange_online', True)
    monkeypatch.setattr(settings, 'exchange_online_config', str(tmp_path / 'tenants.toml'))
    monkeypatch.setattr(settings, 'exchange_online_state', str(tmp_path / 'state.json'))
    monkeypatch.setattr(settings, 'exchange_online_interval', 5)
    monkeypatch.setattr(settings, 'exchange_online_initial_days', 1)
    monkeypatch.setattr(settings, 'hidden_recipients', [])
    monkeypatch.setattr(settings, 'ignore_domains', [])
    return tmp_path


# --- certificates -------------------------------------------------------------------------------------------------

@lru_cache(maxsize=None)
def _keypair(label: str):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f'mlp-{label}')])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(NOW - timedelta(days=1)).not_valid_after(NOW + timedelta(days=20))
            .sign(key, hashes.SHA256()))
    return key, cert


def _pem(label='a', with_key=True):
    from cryptography.hazmat.primitives import serialization
    key, cert = _keypair(label)
    data = cert.public_bytes(serialization.Encoding.PEM)
    if with_key:
        data += _key_pem(label)
    return data


def _key_pem(label='a'):
    from cryptography.hazmat.primitives import serialization
    key, _ = _keypair(label)
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def _pfx(label='a', password='pfx-pass'):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.serialization import pkcs12
    key, cert = _keypair(label)
    return pkcs12.serialize_key_and_certificates(b'mlp', key, cert, None,
                                                 serialization.BestAvailableEncryption(password.encode()))


def _thumb(label='a'):
    import hashlib
    from cryptography.hazmat.primitives import serialization
    der = _keypair(label)[1].public_bytes(serialization.Encoding.DER)
    return base64.urlsafe_b64encode(hashlib.sha256(der).digest()).rstrip(b'=').decode()


def _up(data: bytes, filename='app.pem'):
    return {'data': base64.b64encode(data).decode(), 'filename': filename}


def _secret_body(name='tenant-a', **kw):
    body = {'name': name, 'tenant_id': TENANT_ID, 'client_id': CLIENT_ID, 'auth': 'secret', 'client_secret': SECRET}
    body.update(kw)
    return body


def _cert_body(name='tenant-c', **kw):
    body = {'name': name, 'tenant_id': 'company-a.onmicrosoft.com', 'client_id': CLIENT_ID, 'auth': 'certificate',
            'certificate': _up(_pem())}
    body.update(kw)
    return body


async def _create(c, body):
    return await post(c, f'{BASE}/tenants', body)


def _by_name(data):
    return {(t['name'], t['source']): t for t in data['tenants']}


async def _rows():
    d, conn, _ = await core.get_rethink()
    return {r['id']: r for r in await core.run(d.table('exo_tenants'), conn)}


def _no_secrets(text: str, *extra):
    for s in (SECRET, 'pfx-pass', 'BEGIN PRIVATE KEY', 'BEGIN CERTIFICATE', 'token-123', 's3cr3t', *extra):
        assert s not in text, s


# --- storage, encryption, write-only secrets ----------------------------------------------------------------------

async def test_secret_tenant_is_stored_encrypted_and_never_returned(authed, caplog):
    caplog.set_level(logging.INFO)
    res = await _create(authed, _secret_body(details='all', headers=True))
    assert res.status_code == 201, await res.get_data(as_text=True)
    created = await res.get_json()
    assert created['secret_set'] is True and created['auth'] == 'secret' and created['source'] == 'panel'
    assert created['details'] == 'all' and created['headers'] is True and created['updated_by'] == 'admin'
    listed = await (await authed.get(BASE)).get_data(as_text=True)
    _no_secrets(listed + json.dumps(created))
    row = (await _rows())['tenant-a']
    assert SECRET not in json.dumps(row, default=str) and 'client_secret' not in row
    assert config_store.decrypt(row['enc']) == {'client_secret': SECRET}
    (t,), broken = await exo_tenants.load_panel()
    assert (t.client_secret, t.source, t.auth, broken) == (SECRET, 'panel', 'secret', {})
    assert 'Exchange Online tenant tenant-a added by' in caplog.text
    _no_secrets(caplog.text)


async def test_change_keeps_omitted_secrets_and_logs_field_names(authed, caplog):
    await _create(authed, _secret_body())
    caplog.set_level(logging.INFO)
    res = await post(authed, f'{BASE}/tenants/tenant-a', {'enabled': False, 'client_secret': ''}, method='PUT')
    assert res.status_code == 200 and (await res.get_json())['enabled'] is False
    (t,), _ = await exo_tenants.load_panel()
    assert t.client_secret == SECRET and t.enabled is False
    res = await post(authed, f'{BASE}/tenants/tenant-a', {'client_secret': 'new-value-0123'}, method='PUT')
    assert res.status_code == 200
    (t,), _ = await exo_tenants.load_panel()
    assert t.client_secret == 'new-value-0123'
    assert 'changed by' in caplog.text and 'client_secret' in caplog.text and 'enabled' in caplog.text
    _no_secrets(caplog.text, 'new-value-0123')


@pytest.mark.parametrize('body, field', [
    ({'name': 'bad name'}, 'name'),
    ({'name': '-lead'}, 'name'),
    ({'tenant_id': 'a/b'}, 'tenant_id'),
    ({'client_id': 'not-a-guid'}, 'client_id'),
    ({'details': 'some'}, 'details'),
    ({'enabled': 'yes'}, 'enabled'),
    ({'client_secret': ''}, 'client_secret'),
    ({'client_secret': 'a\nb'}, 'client_secret'),
    ({'auth': 'password'}, 'auth'),
    ({'certificate': {'data': 'AAAA'}}, 'certificate'),
    ({'extra': 1}, 'body'),
])
async def test_validation(authed, body, field):
    res = await _create(authed, _secret_body(**body))
    data = await res.get_json()
    assert res.status_code == 400 and data['error_code'] == 'INVALID_TENANT' and field in data['errors'], data
    assert await _rows() == {}


async def test_duplicate_names_ignore_case(authed):
    assert (await _create(authed, _secret_body())).status_code == 201
    res = await _create(authed, _secret_body(name='Tenant-A'))
    assert res.status_code == 409 and (await res.get_json())['error_code'] == 'TENANT_EXISTS'


async def test_undecryptable_secret_is_shown_and_must_be_set_again(authed, monkeypatch):
    await _create(authed, _secret_body())
    d, conn, _ = await core.get_rethink()
    await d.table('exo_tenants').get('tenant-a').update({'enc': 'garbage'}).run(conn)
    t = _by_name(await (await authed.get(BASE)).get_json())[('tenant-a', 'panel')]
    assert 'set it again' in t['error'] or 'set them again' in t['error']
    tenants, broken = await exo_tenants.load_panel()
    assert tenants == [] and 'tenant-a' in broken
    res = await post(authed, f'{BASE}/tenants/tenant-a', {'enabled': False}, method='PUT')
    assert res.status_code == 400 and 'client_secret' in (await res.get_json())['errors']
    res = await post(authed, f'{BASE}/tenants/tenant-a', {'client_secret': 'again-0123'}, method='PUT')
    assert res.status_code == 200 and (await exo_tenants.load_panel())[1] == {}


async def test_delete_keeps_documents(authed, db):
    d, conn = db
    await _create(authed, _secret_body())
    await d.table('sent_mail').insert({'id': 'tenant-a:X1', 'host': 'tenant-a', 'service': exo.SERVICE,
                                        'queue_id': 'X1', 'timestamp': NOW, 'lines': []}).run(conn)
    res = await post(authed, f'{BASE}/tenants/tenant-a', method='DELETE')
    assert res.status_code == 204 and await _rows() == {}
    d, conn, _ = await core.get_rethink()
    assert await d.table('sent_mail').get('tenant-a:X1').run(conn) is not None
    assert (await post(authed, f'{BASE}/tenants/tenant-a', method='DELETE')).status_code == 404


# --- certificate uploads ------------------------------------------------------------------------------------------

async def test_certificate_pem_with_key_shows_metadata_only(authed):
    res = await _create(authed, _cert_body())
    assert res.status_code == 201, await res.get_data(as_text=True)
    t = await res.get_json()
    cert = t['certificate']
    assert cert['format'] == 'pem' and cert['subject'] == 'CN=mlp-a' and cert['x5t_s256'] == _thumb()
    assert cert['not_after'].startswith((NOW + timedelta(days=20)).strftime('%Y-%m-%d'))
    _no_secrets(json.dumps(t) + await (await authed.get(BASE)).get_data(as_text=True))
    (tenant,), _ = await exo_tenants.load_panel()
    assert tenant.auth == 'certificate' and tenant.certificate_data == _pem() and not tenant.certificate_file
    cred = exo.Credential(tenant)       # loads in memory, no file
    assert cred.x5t_s256 == _thumb()


async def test_certificate_pem_with_separate_key(authed):
    res = await _create(authed, _cert_body(certificate=_up(_pem(with_key=False)), private_key=_up(_key_pem())))
    assert res.status_code == 201, await res.get_data(as_text=True)
    res = await _create(authed, _cert_body(name='tenant-d', certificate=_up(_pem(with_key=False))))
    assert res.status_code == 400 and 'certificate' in (await res.get_json())['errors']


async def test_certificate_pfx_with_password(authed):
    res = await _create(authed, _cert_body(certificate=_up(_pfx(), 'app.pfx'), certificate_password='wrong'))
    assert res.status_code == 400 and 'cannot load' in (await res.get_json())['errors']['certificate']
    res = await _create(authed, _cert_body(certificate=_up(_pfx(), 'app.pfx'), certificate_password='pfx-pass'))
    assert res.status_code == 201, await res.get_data(as_text=True)
    assert (await res.get_json())['certificate']['format'] == 'pfx'
    # a new password alone is checked against the stored certificate; empty = kept
    res = await post(authed, f'{BASE}/tenants/tenant-c', {'certificate_password': 'other'}, method='PUT')
    assert res.status_code == 400
    res = await post(authed, f'{BASE}/tenants/tenant-c', {'certificate_password': '', 'headers': True}, method='PUT')
    assert res.status_code == 200
    (t,), _ = await exo_tenants.load_panel()
    assert t.certificate_password == 'pfx-pass' and t.headers is True


@pytest.mark.parametrize('upload, extra, message', [
    (_up(b'this is not a certificate'), {}, 'cannot load'),
    ({'data': '%%%'}, {}, 'not base64'),
    (_up(b'\0' * (32 * 1024 + 1)), {}, 'larger than 32 KiB'),
    ({'data': 'A' * 50000}, {}, 'larger than 32 KiB'),
    (_up(b''), {}, 'empty'),
    ('plain text', {}, 'expected'),
])
async def test_certificate_garbage_and_oversize(authed, upload, extra, message):
    res = await _create(authed, _cert_body(certificate=upload, **extra))
    data = await res.get_json()
    assert res.status_code == 400 and message in data['errors']['certificate'], data


async def test_a_request_over_the_body_limit_is_refused(authed):
    res = await _create(authed, _cert_body(certificate={'data': 'A' * 200000}))
    assert res.status_code == 413 and await _rows() == {}


async def test_key_of_another_certificate_is_refused(authed):
    res = await _create(authed, _cert_body(certificate=_up(_pem('a', with_key=False)), private_key=_up(_key_pem('b'))))
    assert res.status_code == 400 and 'does not belong' in (await res.get_json())['errors']['certificate']


async def test_switching_the_kind_needs_the_new_secret(authed):
    await _create(authed, _secret_body())
    res = await post(authed, f'{BASE}/tenants/tenant-a', {'auth': 'certificate'}, method='PUT')
    assert res.status_code == 400 and 'certificate' in (await res.get_json())['errors']
    res = await post(authed, f'{BASE}/tenants/tenant-a', {'auth': 'certificate', 'certificate': _up(_pem())},
                     method='PUT')
    assert res.status_code == 200 and (await res.get_json())['auth'] == 'certificate'
    row = (await _rows())['tenant-a']
    assert 'client_secret' not in config_store.decrypt(row['enc'])
    res = await post(authed, f'{BASE}/tenants/tenant-a', {'auth': 'secret'}, method='PUT')
    assert res.status_code == 400 and 'client_secret' in (await res.get_json())['errors']


# --- the TOML file: compatibility and precedence -------------------------------------------------------------------

async def test_file_tenants_are_listed_read_only_and_the_panel_wins(authed, exo_env):
    write_config(exo_env, SECRET_TENANT + SECRET_TENANT.replace('tenant-a', 'tenant-b'))
    data = await (await authed.get(BASE)).get_json()
    assert data['config_file'] == settings.exchange_online_config and data['file_error'] is None
    t = _by_name(data)[('tenant-a', 'file')]
    assert t['overridden'] is False and t['secret_set'] is True and 's3cr3t' not in json.dumps(data)
    await _create(authed, _secret_body())
    data = await (await authed.get(BASE)).get_json()
    by = _by_name(data)
    assert by[('tenant-a', 'file')]['overridden'] is True and by[('tenant-b', 'file')]['overridden'] is False
    assert [t['source'] for t in data['tenants']] == ['panel', 'file', 'file']
    # the import and exotest use the panel's tenant-a and the file's tenant-b
    panel, broken = await exo_tenants.load_panel()
    src = exo.combine(panel, broken)
    assert [(t.name, t.source, t.client_secret) for t in src.tenants] == [
        ('tenant-a', 'panel', SECRET), ('tenant-b', 'file', 's3cr3t')]
    assert [t.name for t in src.overridden] == ['tenant-a']
    # a file tenant cannot be changed or deleted through the panel
    assert (await post(authed, f'{BASE}/tenants/tenant-b', method='DELETE')).status_code == 404
    res = await post(authed, f'{BASE}/tenants/tenant-b', {'enabled': False}, method='PUT')
    assert res.status_code == 404


async def test_broken_file_does_not_hide_panel_tenants(authed, exo_env):
    write_config(exo_env, '[[tenant]]\nname = "x"\n')
    await _create(authed, _secret_body())
    data = await (await authed.get(BASE)).get_json()
    assert 'tenant_id' in data['file_error'] and [t['name'] for t in data['tenants']] == ['tenant-a']
    panel, broken = await exo_tenants.load_panel()
    src = exo.combine(panel, broken)
    assert [t.name for t in src.tenants] == ['tenant-a'] and src.errors


async def test_import_from_the_file_copies_secrets_and_certificates(authed, exo_env, caplog):
    (exo_env / 'app.pfx').write_bytes(_pfx())
    (exo_env / 'pw.txt').write_text('pfx-pass\n', encoding='utf-8')
    write_config(exo_env, SECRET_TENANT + f'''
[[tenant]]
name = "tenant-c"
tenant_id = "{TENANT_ID}"
client_id = "{CLIENT_ID}"
certificate_file = "app.pfx"
certificate_password_file = "pw.txt"
headers = true
''')
    caplog.set_level(logging.INFO)
    res = await post(authed, f'{BASE}/import', {'names': ['tenant-a', 'nope']})
    assert res.status_code == 400 and 'nope' in (await res.get_json())['errors'] and await _rows() == {}
    res = await post(authed, f'{BASE}/import', {'names': ['tenant-a', 'tenant-c']})
    assert res.status_code == 200, await res.get_data(as_text=True)
    by = _by_name(await res.get_json())
    assert by[('tenant-c', 'panel')]['certificate']['x5t_s256'] == _thumb()
    assert by[('tenant-c', 'panel')]['headers'] is True and by[('tenant-c', 'file')]['overridden'] is True
    panel, _ = await exo_tenants.load_panel()
    a, c = sorted(panel, key=lambda t: t.name)
    assert a.client_secret == 's3cr3t' and c.certificate_data == (exo_env / 'app.pfx').read_bytes() and c.certificate_password == 'pfx-pass'
    res = await post(authed, f'{BASE}/import', {'names': ['tenant-a']})
    assert res.status_code == 400 and 'already in the panel' in (await res.get_json())['errors']['tenant-a']
    assert 'imported from the tenants file' in caplog.text
    _no_secrets(caplog.text)


# --- rename --------------------------------------------------------------------------------------------------------

async def test_rename_without_documents_and_refused_with_documents(authed, db):
    d, conn = db
    await _create(authed, _secret_body())
    await _create(authed, _secret_body(name='tenant-b'))
    res = await post(authed, f'{BASE}/tenants/tenant-a', {'name': 'TENANT-B'}, method='PUT')
    assert res.status_code == 409 and (await res.get_json())['error_code'] == 'TENANT_EXISTS'
    res = await post(authed, f'{BASE}/tenants/tenant-a', {'name': 'tenant-x'}, method='PUT')
    assert res.status_code == 200 and (await res.get_json())['name'] == 'tenant-x'
    assert set(await _rows()) == {'tenant-x', 'tenant-b'}
    (x,), _ = [t for t in (await exo_tenants.load_panel())[0] if t.name == 'tenant-x'], None
    assert x.client_secret == SECRET
    d, conn, _ = await core.get_rethink()
    await d.table('sent_mail').insert({'id': 'tenant-b:Q1', 'host': 'tenant-b', 'service': exo.SERVICE,
                                        'queue_id': 'Q1', 'timestamp': NOW, 'lines': []}).run(conn)
    for new in ('tenant-y', 'Tenant-B'):
        res = await post(authed, f'{BASE}/tenants/tenant-b', {'name': new}, method='PUT')
        assert res.status_code == 409 and (await res.get_json())['error_code'] == 'TENANT_HAS_DOCUMENTS'
    assert set(await _rows()) == {'tenant-x', 'tenant-b'}
    # other changes of a tenant with documents are fine
    res = await post(authed, f'{BASE}/tenants/tenant-b', {'name': 'tenant-b', 'details': 'none'}, method='PUT')
    assert res.status_code == 200 and (await res.get_json())['details'] == 'none'


# --- the import reads the panel ------------------------------------------------------------------------------------

async def test_import_uses_panel_tenants_and_stores_their_result(authed, db, exo_env, monkeypatch):
    await _create(authed, _secret_body())
    await _create(authed, _secret_body(name='tenant-off', enabled=False))
    graph = FakeGraph([rec('t-1', 'bob@example.org')])
    real = exo.run_import

    async def run_import(save, **kw):
        return await real(save, now=NOW, transport=graph, clock=lambda: 0.0, **kw)
    monkeypatch.setattr(exo, 'run_import', run_import)
    await mlp_main.import_exchange_online()
    form = urllib.parse.parse_qs(graph.requests[0][2].decode())
    assert form['client_secret'] == [SECRET]
    assert {urllib.parse.urlsplit(u).path.split('/')[1] for m, u, d, h in graph.requests if 'login' in u} == {TENANT_ID}
    data = _by_name(await (await authed.get(BASE)).get_json())
    status = data[('tenant-a', 'panel')]['status']
    assert status['done'] is True and status['records'] == 1 and status['documents'] == 1 and status['error'] == ''
    assert status['at'] and data[('tenant-off', 'panel')]['status'] is None
    d, conn, _ = await core.get_rethink()
    assert await d.table('sent_mail').filter({'host': 'tenant-a'}).count().run(conn) == 1

    # deleted: not read any more, its documents stay
    await post(authed, f'{BASE}/tenants/tenant-a', method='DELETE')
    graph.requests.clear()
    monkeypatch.setattr(settings, 'exchange_online_interval', 0)
    state = json.loads((exo_env / 'state.json').read_text())
    state['last_run'] = '2000-01-01T00:00:00Z'
    (exo_env / 'state.json').write_text(json.dumps(state))
    await mlp_main.import_exchange_online()
    assert graph.requests == []
    d, conn, _ = await core.get_rethink()
    assert await d.table('sent_mail').filter({'host': 'tenant-a'}).count().run(conn) == 1


async def test_kill_switch_stops_panel_tenants(authed, monkeypatch):
    await _create(authed, _secret_body())
    monkeypatch.setattr(settings, 'import_exchange_online', False)
    called = []
    monkeypatch.setattr(exo, 'run_import', lambda *a, **k: called.append(1))
    await mlp_main.import_exchange_online()
    assert called == []


async def test_a_tenant_that_cannot_be_used_keeps_the_state_of_all(exo_env):
    state = {'version': exo.STATE_VERSION, 'tenants': {'tenant-a': {'last_end': '2026-12-14T11:00:00Z'},
                                                         'tenant-gone': {'last_end': '2026-12-14T11:00:00Z'}}}
    (exo_env / 'state.json').write_text(json.dumps(state))
    t = exo.Tenant(name='tenant-b', tenant_id=TENANT_ID, client_id=CLIENT_ID, client_secret='x', source='panel')
    graph = FakeGraph([])
    await exo.run_import(Saver(), now=NOW, transport=graph, clock=lambda: 0.0, panel=[t],
                         broken={'tenant-a': 'cannot be decrypted'})
    kept = json.loads((exo_env / 'state.json').read_text())['tenants']
    assert {'tenant-a', 'tenant-gone', 'tenant-b'} <= set(kept)
    # all sources clean: tenants no longer configured are forgotten
    await exo.run_import(Saver(), now=NOW + timedelta(hours=1), transport=graph, clock=lambda: 0.0, panel=[t],
                         broken={})
    assert set(json.loads((exo_env / 'state.json').read_text())['tenants']) == {'tenant-b'}


# --- test endpoint -------------------------------------------------------------------------------------------------

async def test_test_endpoint_runs_exotest_without_secrets_or_records(authed, monkeypatch):
    await _create(authed, _cert_body(name='tenant-a', headers=False))
    now = exo._iso(exo.datetime.now(exo.timezone.utc) - timedelta(minutes=30))
    graph = FakeGraph([rec('t-1', 'bob@example.org', at=now)])
    monkeypatch.setattr(exo, 'http_request', graph)
    res = await post(authed, f'{BASE}/tenants/tenant-a/test', {})
    data = await res.get_json()
    text = '\n'.join(data['lines'])
    assert data['ok'] is True and 'sign-in: OK' in text and '1 record(s)' in text and _thumb() in text
    assert '"id"' not in text and 'bob@example.org' not in text       # counts only, no records
    form = urllib.parse.parse_qs(graph.requests[0][2].decode())
    assert 'client_assertion' in form
    _no_secrets(text)


async def test_test_endpoint_explains_a_failed_sign_in(authed, monkeypatch):
    await _create(authed, _secret_body())
    monkeypatch.setattr(exo, 'http_request', FakeGraph(token_status=401))
    data = await (await post(authed, f'{BASE}/tenants/tenant-a/test', {})).get_json()
    text = '\n'.join(data['lines'])
    assert data['ok'] is False and 'AADSTS7000215' in text and 'use its value, not its id' in text
    _no_secrets(text)
    assert (await post(authed, f'{BASE}/tenants/nope/test', {})).status_code == 404


async def test_test_endpoint_works_for_file_tenants(authed, exo_env, monkeypatch):
    write_config(exo_env, SECRET_TENANT)
    monkeypatch.setattr(exo, 'http_request', FakeGraph([]))
    data = await (await post(authed, f'{BASE}/tenants/tenant-a/test', {})).get_json()
    assert data['ok'] is True and 'file' in data['lines'][0]


# --- access control and CSRF ---------------------------------------------------------------------------------------

async def _operator_client(app):
    await auth.create_user('op.user', 'password123')
    await access.set_local_role('op.user', 'operator', None)
    c = app.test_client()
    assert (await login(c, 'op.user', 'password123')).status_code == 200
    return c


@pytest.mark.parametrize('method, path, body', [
    ('GET', BASE, None),
    ('POST', f'{BASE}/tenants', _secret_body()),
    ('PUT', f'{BASE}/tenants/tenant-a', {'enabled': False}),
    ('DELETE', f'{BASE}/tenants/tenant-a', None),
    ('POST', f'{BASE}/tenants/tenant-a/test', {}),
    ('POST', f'{BASE}/import', {'names': ['tenant-a']}),
])
async def test_admin_only_and_csrf(app, user, method, path, body):
    c = app.test_client()
    res = await c.open(path, method=method, json=body, headers=CSRF)
    assert res.status_code == 401
    op = await _operator_client(app)
    res = await op.open(path, method=method, json=body, headers=CSRF)
    assert res.status_code == 403 and (await res.get_json())['error_code'] == 'FORBIDDEN'
    if method != 'GET':
        admin = app.test_client()
        await login(admin)
        res = await admin.open(path, method=method, json=body)      # no X-Requested-With
        assert res.status_code == 403 and (await res.get_json())['error_code'] == 'CSRF_FAILED'
        assert await _rows() == {}


# --- flows caps as settings ----------------------------------------------------------------------------------------

async def test_flows_caps_are_panel_settings(authed):
    res = await post(authed, '/api/admin/settings', {'values': {'FLOWS_MAX_DOCS': 1234, 'FLOWS_MAX_DAYS': 7}},
                     method='PUT')
    assert res.status_code == 200, await res.get_data(as_text=True)
    assert flows.caps() == (7, 1234)
    from werkzeug.datastructures import MultiDict
    k1 = flows.cache_key('admin', MultiDict([('host__eq', 'mx08')]))
    await post(authed, '/api/admin/settings', {'values': {'FLOWS_MAX_DOCS': 99}}, method='PUT')
    res = await post(authed, '/api/admin/settings', {'values': {'FLOWS_MAX_DOCS': 99}}, method='PUT')
    assert res.status_code == 400 and 'FLOWS_MAX_DOCS' in (await res.get_json())['errors']
    await post(authed, '/api/admin/settings', {'values': {'FLOWS_MAX_DOCS': 500}}, method='PUT')
    assert flows.cache_key('admin', MultiDict([('host__eq', 'mx08')])) != k1
    await post(authed, '/api/admin/settings', {'reset': ['FLOWS_MAX_DOCS', 'FLOWS_MAX_DAYS']}, method='PUT')
    assert flows.caps() == (31, 50000)
