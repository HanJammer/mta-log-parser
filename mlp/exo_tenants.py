"""
Exchange Online tenants managed in the administration panel (2.9). See docs/DESIGN-v2.md, "Exchange Online tenants".

* Table ``exo_tenants``: one row per tenant, ``{id: <name lower case>, name, tenant_id, client_id, auth, enabled,
  details, headers, enc, certificate, created_at, updated_at, updated_by}``. ``enc`` is the Fernet token (the key of
  :mod:`mlp.config_store`) of the secrets: ``{client_secret}`` or ``{certificate, private_key, certificate_password}``
  (file contents base64). ``certificate`` is the plain metadata: format, subject, expiry, x5t#S256.
* Table ``exo_tenant_status``: the last import result of every tenant (written by the import).
* Secrets are write-only: never returned, never logged; certificates are parsed in memory, never written to disk.
* The TOML file (``EXCHANGE_ONLINE_CONFIG``) still works; a name in both places is taken from the panel.
"""
import base64
import binascii
import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from mlp import config_store, settings
from mlp import exchange_online as exo
from mlp.core import get_rethink, run

log = logging.getLogger(__name__)

TABLE = 'exo_tenants'
STATUS_TABLE = 'exo_tenant_status'
EMAILS_TABLE = 'sent_mail'

MAX_FILE = 32 * 1024
"""Largest certificate upload (bytes; a PFX with a chain is a few KiB)"""
MAX_KEY_FILE = 8 * 1024
"""Largest separate private key upload (bytes). Both, base64 in JSON, stay under the request limit of 64 KiB."""
MAX_SECRET = 1024
FIELDS = ('name', 'tenant_id', 'client_id', 'auth', 'enabled', 'details', 'headers', 'client_secret', 'certificate',
          'private_key', 'certificate_password')
GUID_RE = re.compile(r'^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$')
TENANT_ID_RE = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,253}[A-Za-z0-9])?$')
STATUS_FIELDS = ('done', 'records', 'documents', 'unchanged', 'details', 'headers', 'headers_found', 'header_errors',
                 'headers_forbidden', 'headers_no_mailbox', 'header_error', 'error')


class TenantError(ValueError):
    """Invalid values: ``errors`` = {field: message} (``400 INVALID_TENANT``)."""

    def __init__(self, errors: Dict[str, str]):
        super().__init__('; '.join(f'{k}: {v}' for k, v in errors.items()))
        self.errors = errors


class Conflict(Exception):
    """``409``: ``code`` TENANT_EXISTS or TENANT_HAS_DOCUMENTS."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class NotFound(Exception):
    pass


async def _tables():
    db, conn, _ = await get_rethink()
    return db.table(TABLE), db.table(STATUS_TABLE), conn


def _id(name: str) -> str:
    return name.lower()


# --- secrets --------------------------------------------------------------------------------------

def _secrets(row: dict) -> dict:
    """The decrypted secrets of a row (ValueError when they cannot be decrypted)."""
    value = config_store.decrypt(row.get('enc') or '')
    if not isinstance(value, dict):
        raise ValueError('the stored secrets are not usable - set them again')
    return value


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode('ascii')


def _unb64(text: str) -> bytes:
    return base64.b64decode(text or '') if text else b''


def to_tenant(row: dict, secrets: Optional[dict] = None) -> exo.Tenant:
    """The :class:`mlp.exchange_online.Tenant` of a row (secrets decrypted in memory)."""
    sec = _secrets(row) if secrets is None else secrets
    cert = row.get('auth') == 'certificate'
    return exo.Tenant(
        name=row['name'], tenant_id=row['tenant_id'], client_id=row['client_id'],
        client_secret='' if cert else str(sec.get('client_secret') or ''),
        certificate_data=_unb64(sec.get('certificate')) if cert else b'',
        private_key_data=_unb64(sec.get('private_key')) if cert else b'',
        certificate_password=str(sec.get('certificate_password') or '') if cert else '',
        enabled=bool(row.get('enabled', True)), details=row.get('details') or 'failed',
        headers=bool(row.get('headers')), source='panel')


# --- validation -----------------------------------------------------------------------------------

def _one_line(value: Any, field: str, errors: Dict[str, str], limit: int) -> Optional[str]:
    if not isinstance(value, str):
        errors[field] = 'must be text'
        return None
    if len(value) > limit:
        errors[field] = f'at most {limit} characters'
        return None
    if any(c in value for c in '\x00\r\n'):
        errors[field] = 'must be one line'
        return None
    return value


def _upload(value: Any, field: str, errors: Dict[str, str], limit: int = MAX_FILE) -> Optional[bytes]:
    """The bytes of an upload ``{data: <base64>, filename?}`` (size checked before decoding)."""
    if not isinstance(value, dict) or not isinstance(value.get('data'), str):
        errors[field] = 'expected {"data": "<base64 of the file>"}'
        return None
    text = value['data'].strip()
    if len(text) > (limit + 2) // 3 * 4 + 4:
        errors[field] = f'the file is larger than {limit // 1024} KiB'
        return None
    try:
        data = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        errors[field] = 'not base64'
        return None
    if not data:
        errors[field] = 'the file is empty'
        return None
    if len(data) > limit:
        errors[field] = f'the file is larger than {limit // 1024} KiB'
        return None
    return data


def validate(body: dict, current: Optional[dict] = None, current_secrets: Optional[dict] = None) -> Tuple[dict, dict]:
    """
    ``(row fields, secrets)`` of a new tenant (``current`` None) or of a change of ``current`` (omitted fields and
    secrets are kept). Raises :class:`TenantError`. The certificate is loaded in memory to check it.
    """
    errors: Dict[str, str] = {}
    if not isinstance(body, dict):
        raise TenantError({'body': 'must be an object'})
    unknown = sorted(str(k)[:40] for k in body if k not in FIELDS)
    if unknown:
        errors['body'] = f'unknown field(s): {", ".join(unknown)}'
    cur = current or {}
    out: Dict[str, Any] = {}

    def text(field, default=''):
        if field not in body:
            return cur.get(field, default)
        v = _one_line(body[field], field, errors, 255)
        return v.strip() if v is not None else None

    name = text('name')
    if name is not None and not exo.NAME_RE.match(name or ''):
        errors['name'] = '1-63 letters, digits, ".", "_" or "-", starting with a letter or digit'
    tenant_id = text('tenant_id')
    if tenant_id is not None and not (GUID_RE.match(tenant_id or '') or TENANT_ID_RE.match(tenant_id or '')):
        errors['tenant_id'] = 'the directory (tenant) id: a GUID or a domain such as company-a.onmicrosoft.com'
    client_id = text('client_id')
    if client_id is not None and not GUID_RE.match(client_id or ''):
        errors['client_id'] = 'the application (client) id: a GUID'
    out.update(name=name, tenant_id=tenant_id, client_id=client_id)

    for field, default in (('enabled', True), ('headers', False)):
        v = body.get(field, cur.get(field, default))
        if not isinstance(v, bool):
            errors[field] = 'must be true or false'
        out[field] = v
    details = body.get('details', cur.get('details', 'failed'))
    if not isinstance(details, str) or details.strip().lower() not in exo.DETAIL_STATUSES:
        errors['details'] = 'must be failed, all or none'
    else:
        details = details.strip().lower()
    out['details'] = details

    auth = body.get('auth', cur.get('auth') or ('certificate' if 'certificate' in body else 'secret'))
    if auth not in ('secret', 'certificate'):
        errors['auth'] = 'must be secret or certificate'
    out['auth'] = auth
    same_kind = cur.get('auth') == auth
    old = current_secrets if same_kind and current_secrets else {}
    secrets: Dict[str, str] = {}
    out['certificate'] = None
    if auth == 'secret':
        for f in ('certificate', 'private_key', 'certificate_password'):
            if body.get(f) not in (None, ''):
                errors[f] = 'only used with a certificate (auth "certificate")'
        secret = body.get('client_secret')
        if secret in (None, ''):
            secret = old.get('client_secret') or ''
        else:
            secret = _one_line(secret, 'client_secret', errors, MAX_SECRET) or ''
        if not secret and 'client_secret' not in errors:
            errors['client_secret'] = 'required (the value of the client secret, not its id)'
        secrets = {'client_secret': secret}
    elif auth == 'certificate':
        if body.get('client_secret') not in (None, ''):
            errors['client_secret'] = 'only used with a client secret (auth "secret")'
        new_cert = _upload(body['certificate'], 'certificate', errors) if body.get('certificate') is not None else None
        new_key = (_upload(body['private_key'], 'private_key', errors, MAX_KEY_FILE)
                   if body.get('private_key') is not None else None)
        cert = new_cert if new_cert is not None else _unb64(old.get('certificate'))
        # a new certificate replaces the key and the password too
        key = new_key if new_key is not None else (b'' if new_cert is not None else _unb64(old.get('private_key')))
        if body.get('certificate_password') not in (None, ''):
            password = _one_line(body['certificate_password'], 'certificate_password', errors, MAX_SECRET) or ''
        else:   # empty = kept (a new certificate comes with its own password, or none)
            password = '' if new_cert is not None else str(old.get('certificate_password') or '')
        if not cert and 'certificate' not in errors:
            errors['certificate'] = 'required: upload the certificate (PEM with the private key, or PFX / PKCS#12)'
        elif cert and 'certificate' not in errors and 'private_key' not in errors:
            if new_key is not None and not exo.is_pem(new_key):
                errors['private_key'] = 'must be a PEM private key'
            else:
                try:
                    info = exo.parse_certificate(cert, key, password)
                    out['certificate'] = {'format': info.format, 'subject': info.subject,
                                          'not_after': info.not_after.isoformat(), 'x5t_s256': info.x5t_s256}
                except exo.ConfigError as e:
                    errors['certificate'] = str(e)
        secrets = {'certificate': _b64(cert), 'private_key': _b64(key), 'certificate_password': password}
    if errors:
        raise TenantError(errors)
    return out, secrets


# --- reading --------------------------------------------------------------------------------------

async def panel_rows() -> List[dict]:
    tbl, _, conn = await _tables()
    return list(await run(tbl.order_by('id'), conn))


async def load_panel() -> Tuple[List[exo.Tenant], Dict[str, str]]:
    """The panel tenants (secrets decrypted in memory) and the names of entries that cannot be used, with the reason.
    Database errors are raised (the import then skips Exchange Online for this run)."""
    tenants, broken = [], {}
    for row in await panel_rows():
        try:
            tenants.append(to_tenant(row))
        except (ValueError, KeyError, TypeError, binascii.Error) as e:
            broken[str(row.get('name') or row.get('id'))] = str(e) or 'cannot be used'
    return tenants, broken


async def has_documents(name: str) -> bool:
    db, conn, _ = await get_rethink()
    q = db.table(EMAILS_TABLE).get_all(name, index='host').filter({'service': exo.SERVICE}).limit(1).count()
    return bool(await run(q, conn))


def _file_info(t: exo.Tenant) -> Tuple[Optional[dict], Optional[str]]:
    """Certificate metadata of a file tenant (it loads the files) and its error."""
    if t.auth != 'certificate':
        return None, None
    try:
        cred = exo.Credential(t)
    except exo.ConfigError as e:
        return None, str(e)
    return {'format': cred.format, 'subject': cred.subject, 'not_after': cred.not_after.isoformat(),
            'x5t_s256': cred.x5t_s256}, None


def _iso(v) -> Optional[str]:
    return v.isoformat() if hasattr(v, 'isoformat') else v


def _status(row: Optional[dict]) -> Optional[dict]:
    if not row:
        return None
    return {'at': _iso(row.get('at')), **{k: row.get(k) for k in STATUS_FIELDS}}


def entry(row: dict, status: Optional[dict] = None, error: Optional[str] = None) -> dict:
    """The API entry of a panel tenant (never a secret)."""
    return {
        'name': row['name'], 'source': 'panel', 'overridden': False, 'tenant_id': row['tenant_id'],
        'client_id': row['client_id'], 'auth': row['auth'], 'enabled': bool(row.get('enabled', True)),
        'details': row.get('details') or 'failed', 'headers': bool(row.get('headers')),
        'secret_set': bool(row.get('enc')), 'certificate': row.get('certificate'), 'error': error,
        'status': _status(status), 'updated_at': _iso(row.get('updated_at')), 'updated_by': row.get('updated_by'),
    }


async def describe() -> dict:
    tbl, stbl, conn = await _tables()
    rows = list(await run(tbl.order_by('id'), conn))
    statuses = {s['id']: s for s in await run(stbl, conn)}
    items = []
    for row in rows:
        error = None
        try:
            _secrets(row)
        except ValueError as e:
            error = str(e)
        items.append(entry(row, statuses.get(row['id']), error))
    path = settings.exchange_online_config
    exists = bool(path) and os.path.exists(path)
    file_error = None
    if exists:
        taken = {r['id'] for r in rows}
        try:
            file_tenants = exo.load_tenants(path)
        except exo.ConfigError as e:
            file_tenants, file_error = [], str(e)
        for t in file_tenants:
            cert, error = _file_info(t)
            items.append({
                'name': t.name, 'source': 'file', 'overridden': _id(t.name) in taken, 'tenant_id': t.tenant_id,
                'client_id': t.client_id, 'auth': t.auth, 'enabled': t.enabled, 'details': t.details,
                'headers': t.headers, 'secret_set': bool(t.client_secret or t.certificate_file), 'certificate': cert,
                'error': error, 'status': _status(statuses.get(_id(t.name))) if _id(t.name) not in taken else None,
                'updated_at': None, 'updated_by': None,
            })
    return {'import_enabled': bool(settings.import_exchange_online), 'config_file': path if exists else None,
            'file_error': file_error, 'tenants': items}


async def get_entry(name: str) -> dict:
    tbl, stbl, conn = await _tables()
    row = await run(tbl.get(_id(name)), conn)
    if row is None:
        raise NotFound(name)
    return entry(row, await run(stbl.get(_id(name)), conn))


async def effective(name: str) -> exo.Tenant:
    """The tenant of that name the import uses (the panel's, else the file's); ``NotFound``, ``ValueError`` (a panel
    entry whose secrets cannot be decrypted) or ``exo.ConfigError`` (a broken file)."""
    tbl, _, conn = await _tables()
    row = await run(tbl.get(_id(name)), conn)
    if row is not None:
        return to_tenant(row)
    path = settings.exchange_online_config
    if path and os.path.exists(path):
        for t in exo.load_tenants(path):
            if t.name.lower() == name.lower():
                return t
    raise NotFound(name)


# --- changing -------------------------------------------------------------------------------------

def _changed(old: dict, new: dict, old_secrets: dict, new_secrets: dict) -> List[str]:
    fields = [f for f in ('name', 'tenant_id', 'client_id', 'auth', 'enabled', 'details', 'headers')
              if old.get(f) != new.get(f)]
    fields += [f for f in ('client_secret', 'certificate', 'private_key', 'certificate_password')
               if (old_secrets.get(f) or '') != (new_secrets.get(f) or '')]
    return fields


async def create(body: dict, user: str) -> dict:
    fields, secrets = validate(body)
    from rethinkdb import r
    tbl, _, conn = await _tables()
    row = dict(fields, id=_id(fields['name']), enc=config_store.encrypt(secrets), created_at=r.now(),
               updated_at=r.now(), updated_by=user)
    res = await run(tbl.insert(row, conflict='error'), conn)
    if res.get('errors'):
        raise Conflict('TENANT_EXISTS', f'A tenant named "{fields["name"]}" exists already.')
    log.info('Exchange Online tenant %s added by %r (%s, secrets not logged)', fields['name'], user, fields['auth'])
    return await get_entry(fields['name'])


async def update(name: str, body: dict, user: str) -> dict:
    from rethinkdb import r
    tbl, stbl, conn = await _tables()
    row = await run(tbl.get(_id(name)), conn)
    if row is None:
        raise NotFound(name)
    try:
        old_secrets = _secrets(row)
    except ValueError:
        old_secrets = {}            # cannot be decrypted: the change must give the secret again
    fields, secrets = validate(body, row, old_secrets)
    changed = _changed(row, fields, old_secrets if row.get('auth') == fields['auth'] else {}, secrets)
    new_name = fields['name']
    if new_name != row['name']:
        if _id(new_name) != row['id'] and await run(tbl.get(_id(new_name)), conn) is not None:
            raise Conflict('TENANT_EXISTS', f'A tenant named "{new_name}" exists already.')
        if await has_documents(row['name']):
            raise Conflict('TENANT_HAS_DOCUMENTS', f'"{row["name"]}" has documents, and its name is their server: it '
                           'cannot be renamed. Add a new tenant instead (the documents stay under the old name).')
    if not changed:
        return await get_entry(row['name'])
    new_row = dict(row, **fields, id=_id(new_name), enc=config_store.encrypt(secrets), updated_at=r.now(),
                   updated_by=user)
    if new_row['id'] != row['id']:
        res = await run(tbl.insert(new_row, conflict='error'), conn)
        if res.get('errors'):
            raise Conflict('TENANT_EXISTS', f'A tenant named "{new_name}" exists already.')
        await run(tbl.get(row['id']).delete(), conn)
        await run(stbl.get(row['id']).delete(), conn)
    else:
        await run(tbl.get(row['id']).replace(new_row), conn)
    if new_name != row['name']:
        log.info('Exchange Online tenant %s renamed to %s by %r', row['name'], new_name, user)
    log.info('Exchange Online tenant %s changed by %r: %s (secret values not logged)', new_name, user,
             ', '.join(changed))
    return await get_entry(new_name)


async def delete(name: str, user: str) -> None:
    tbl, stbl, conn = await _tables()
    res = await run(tbl.get(_id(name)).delete(), conn)
    if not res.get('deleted'):
        raise NotFound(name)
    await run(stbl.get(_id(name)).delete(), conn)
    log.info('Exchange Online tenant %s deleted by %r (its documents stay)', name, user)


def _file_body(t: exo.Tenant) -> dict:
    """The API body of a file tenant, its secrets read from the files it names."""
    body = {'name': t.name, 'tenant_id': t.tenant_id, 'client_id': t.client_id, 'enabled': t.enabled,
            'details': t.details, 'headers': t.headers, 'auth': t.auth}
    if t.auth == 'secret':
        body['client_secret'] = t.client_secret
        return body
    try:
        with open(t.certificate_file, 'rb') as f:
            cert = f.read(MAX_FILE + 1)
        key = b''
        if t.private_key_file:
            with open(t.private_key_file, 'rb') as f:
                key = f.read(MAX_KEY_FILE + 1)
    except OSError as e:
        raise TenantError({'certificate': f'cannot read the file: {e.strerror}'})
    if exo.is_pem(cert) != (not t.certificate_file.lower().endswith(('.pfx', '.p12'))):
        raise TenantError({'certificate': 'the file extension does not match its content (PEM or PFX)'})
    body['certificate'] = {'data': _b64(cert)}
    if key:
        body['private_key'] = {'data': _b64(key)}
    if t.certificate_password:
        body['certificate_password'] = t.certificate_password
    return body


async def import_from_file(names: List[str], user: str) -> List[str]:
    """Copy the file tenants ``names`` (secrets included) into the panel: all validated first, then stored."""
    if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
        raise TenantError({'names': 'a list of tenant names'})
    path = settings.exchange_online_config
    if not path or not os.path.exists(path):
        raise TenantError({'names': 'there is no tenants file'})
    try:
        by_name = {t.name.lower(): t for t in exo.load_tenants(path)}
    except exo.ConfigError as e:
        raise TenantError({'names': str(e)})
    tbl, _, conn = await _tables()
    taken = {r['id'] for r in await run(tbl.pluck('id'), conn)}
    errors, ready = {}, []
    for n in dict.fromkeys(names):
        t = by_name.get(n.lower())
        if t is None:
            errors[n[:80]] = 'not in the tenants file'
        elif _id(t.name) in taken:
            errors[t.name] = 'already in the panel'
        else:
            try:
                ready.append(validate(_file_body(t)))
            except TenantError as e:
                errors[t.name] = '; '.join(f'{k}: {v}' for k, v in e.errors.items())
    if errors:
        raise TenantError(errors)
    from rethinkdb import r
    for fields, secrets in ready:
        row = dict(fields, id=_id(fields['name']), enc=config_store.encrypt(secrets), created_at=r.now(),
                   updated_at=r.now(), updated_by=user)
        await run(tbl.insert(row, conflict='error'), conn)
        log.info('Exchange Online tenant %s imported from the tenants file by %r (secrets not logged)',
                 fields['name'], user)
    return [f['name'] for f, _ in ready]


# --- import results -------------------------------------------------------------------------------

async def save_status(result: 'exo.TenantResult') -> None:
    """The last import result of a tenant (``report`` of :func:`mlp.exchange_online.run_import`)."""
    from rethinkdb import r
    _, stbl, conn = await _tables()
    row = {'id': _id(result.name), 'name': result.name, 'at': r.now(),
           **{k: getattr(result, k) for k in STATUS_FIELDS}}
    row['error'] = (row['error'] or '')[:1000]
    await run(stbl.insert(row, conflict='replace'), conn)


async def configured() -> bool:
    """Any tenant in the panel."""
    tbl, _, conn = await _tables()
    return bool(await run(tbl.limit(1).count(), conn))
