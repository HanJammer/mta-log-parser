"""
Settings stored in the administration panel (2.8): table ``app_settings``, applied on top of env / defaults.

* Rows: ``{id: KEY, value: <typed JSON>, updated_at, updated_by}``; secrets ``{id, enc: <Fernet token>, ...}``. The row
  ``{id: "__revision__", rev: n}`` is incremented on every change, so a process only reads the cheap revision row to
  learn whether anything changed.
* Precedence: panel value > env > default (see :mod:`mlp.settings_registry`). Only keys whose panel value appeared,
  changed or disappeared are re-applied to :mod:`mlp.settings`; other attributes are never touched.
* Web app: :func:`refresh` at most every :data:`CHECK_INTERVAL` seconds per worker (before a request); the worker that
  saved applies at once. Import: :func:`refresh` with ``force=True`` at the start of every run.
* Secrets are encrypted with Fernet; the key is derived (HKDF-SHA256) from the app's secret key. They are never
  returned by the API and never logged.
"""
import asyncio
import base64
import json
import logging
import time
from typing import Any, Dict, Iterable, List, Tuple

from mlp import settings
from mlp import settings_registry as reg
from mlp.core import get_rethink, run

log = logging.getLogger(__name__)

TABLE = 'app_settings'
REV_ID = '__revision__'
CHECK_INTERVAL = 2.0
_HKDF_INFO = b'mlp-settings-v1'
_MISSING = object()

_state: Dict[str, Any] = {
    'rev': None,          # revision of the rows applied last
    'applied': {},        # {KEY: typed panel value} installed in mlp.settings
    'errors': {},         # {KEY: message} stored rows that could not be used
    'checked': 0.0,       # monotonic time of the last revision check
    'started': {},        # {KEY: typed} values of "applies: restart" keys when the process started
}


# --- encryption -----------------------------------------------------------------------------------

_fernet_cache: Dict[str, Any] = {}


def _fernet():
    from cryptography.fernet import Fernet
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from mlp.security import resolve_secret_key
    secret = resolve_secret_key(warn=False)
    f = _fernet_cache.get(secret)
    if f is None:
        key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_HKDF_INFO).derive(secret.encode('utf-8'))
        f = Fernet(base64.urlsafe_b64encode(key))
        _fernet_cache.clear()
        _fernet_cache[secret] = f
    return f


def encrypt(value: Any) -> str:
    return _fernet().encrypt(json.dumps(value).encode('utf-8')).decode('ascii')


def decrypt(token: str) -> Any:
    """Raises ValueError when the token cannot be decrypted (e.g. the secret key changed)."""
    from cryptography.fernet import InvalidToken
    try:
        return json.loads(_fernet().decrypt(token.encode('ascii')).decode('utf-8'))
    except (InvalidToken, ValueError, TypeError, AttributeError) as e:
        raise ValueError('cannot be decrypted (was the secret key changed?) - set it again') from e


# --- reading and applying -----------------------------------------------------------------------------

async def _table():
    db, conn, _ = await get_rethink()
    return db.table(TABLE), conn


async def _rows() -> Dict[str, dict]:
    tbl, conn = await _table()
    rows = await run(tbl, conn)
    return {row['id']: row for row in rows if isinstance(row, dict) and row.get('id') != REV_ID}


def _decode(row: dict) -> Any:
    """Typed, validated value of a stored row; ValueError when it is unusable."""
    s = reg.BY_KEY.get(row.get('id'))
    if s is None or s.bootstrap:
        raise ValueError('not a panel setting')
    if s.secret:
        if not isinstance(row.get('enc'), str):
            raise ValueError('missing encrypted value')
        value = decrypt(row['enc'])
    else:
        value = row.get('value')
    return s.validate(value)


def _panel_values(rows: Dict[str, dict]) -> Tuple[Dict[str, Any], Dict[str, str]]:
    values, errors = {}, {}
    for key, row in rows.items():
        if key not in reg.BY_KEY:
            continue
        try:
            values[key] = _decode(row)
        except ValueError as e:
            errors[key] = str(e)
    return values, errors


def env_or_default(key: str) -> Any:
    typed, _, _ = reg.env_typed(key)
    return typed


def _apply(values: Dict[str, Any], errors: Dict[str, str]) -> List[str]:
    """Install ``values`` (the complete set of usable panel values); returns the keys that changed."""
    applied = _state['applied']
    changed = []
    for key, typed in values.items():
        if applied.get(key, _MISSING) != typed:
            settings.apply_value(key, typed)
            changed.append(key)
    for key in [k for k in applied if k not in values]:
        settings.apply_value(key, env_or_default(key))
        changed.append(key)
    for key, msg in errors.items():
        if _state['errors'].get(key) != msg:
            log.warning('Setting %s stored in the panel is ignored: %s', key, msg)
    _state['applied'] = dict(values)
    _state['errors'] = dict(errors)
    if changed:
        log.info('Settings applied from the panel: %s', ', '.join(sorted(changed)))
    return changed


async def refresh(force: bool = False) -> List[str]:
    """
    Apply the panel values if they changed since the last call. Without ``force`` the revision row is read at most
    every :data:`CHECK_INTERVAL` seconds. Returns the keys that changed.
    """
    now = time.monotonic()
    if not force and now - _state['checked'] < CHECK_INTERVAL:
        return []
    _state['checked'] = now
    tbl, conn = await _table()
    rev_row = await run(tbl.get(REV_ID), conn)
    rev = (rev_row or {}).get('rev', 0)
    if not force and rev == _state['rev']:
        return []
    if not _state['started']:
        _state['started'] = {s.key: _effective_attr(s) for s in reg.editable() if s.applies == 'restart'}
    values, errors = _panel_values(await _rows())
    _state['rev'] = rev
    return _apply(values, errors)


async def refresh_quietly(force: bool = False) -> List[str]:
    """:func:`refresh` that never fails a request: on a database error the current values stay."""
    try:
        return await refresh(force)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.warning('Could not read the settings stored in the panel (%s) - keeping the current values', e)
        return []


def reset_overlay():
    """Go back to env / defaults for every applied panel value and forget the state (tests, new database)."""
    for key in list(_state['applied']):
        settings.apply_value(key, env_or_default(key))
    _state.update(rev=None, applied={}, errors={}, checked=0.0, started={})


def _effective_attr(s: reg.Setting):
    if s.attr and hasattr(settings, s.attr):
        return getattr(settings, s.attr)
    return None


# --- describing (admin API) ------------------------------------------------------------------------

def _json_value(s: reg.Setting, v):
    if s.kind == 'list':
        return list(v or [])
    return v


def _bootstrap_value(s: reg.Setting):
    import os
    if s.shell or not s.attr:
        text = os.environ.get(s.key)
        return text if text not in (None, '') else s.default, text not in (None, '')
    v = getattr(settings, s.attr, None)
    return v, reg.env_text(s.key) is not None


async def describe() -> dict:
    rows = await _rows()
    values, errors = _panel_values(rows)
    items = []
    for s in reg.REGISTRY:
        d = s.describe()
        row = rows.get(s.key)
        env_value, from_env, env_error = reg.env_typed(s.key)
        if s.bootstrap:
            value, is_env = _bootstrap_value(s)
            d.update(source='env' if is_env else 'default', value=None if s.secret else value,
                     is_set=bool(value) if s.secret else None, default=None if s.secret else s.default,
                     env=None, env_set=is_env, restart_pending=False, updated_at=None, updated_by=None, error=None)
            items.append(d)
            continue
        if s.key in values:
            source, value = 'panel', values[s.key]
        elif from_env:
            source, value = 'env', env_value
        else:
            source, value = 'default', s.default
        started = _state['started'].get(s.key, _MISSING)
        d.update(
            source=source,
            value=None if s.secret else _json_value(s, value),
            is_set=bool(value) if s.secret else None,
            default=None if s.secret else _json_value(s, s.default),
            env=None if s.secret or not from_env else _json_value(s, env_value),
            env_set=from_env,
            restart_pending=s.applies == 'restart' and started is not _MISSING and started != s.to_attr(value),
            updated_at=row.get('updated_at') if row else None,
            updated_by=row.get('updated_by') if row else None,
            error=errors.get(s.key) or env_error,
        )
        items.append(d)
    return {'groups': list(reg.GROUPS), 'settings': items}


# --- changing --------------------------------------------------------------------------------------

class SettingsError(ValueError):
    def __init__(self, errors: Dict[str, str]):
        super().__init__('; '.join(f'{k}: {v}' for k, v in errors.items()))
        self.errors = errors


def _effective_typed(key: str, values: Dict[str, Any]):
    return values[key] if key in values else env_or_default(key)


async def save(changes: Dict[str, Any], resets: Iterable[str], user: str) -> List[str]:
    """
    Validate everything, then store ``changes`` and delete ``resets`` (back to env / default) in one go. Raises
    :class:`SettingsError` with ``{KEY: message}``. Returns the keys that changed. Every change is logged (who, which
    key; never the value of a secret).
    """
    if not isinstance(changes, dict):
        raise SettingsError({'values': 'must be an object'})
    resets = list(resets or [])
    errors: Dict[str, str] = {}
    to_store: Dict[str, Any] = {}
    to_delete = set()
    for key in resets:
        s = reg.BY_KEY.get(key) if isinstance(key, str) else None
        if s is None:
            errors[str(key)[:80]] = 'unknown setting'
        elif s.bootstrap:
            errors[key] = 'can only be set in the environment (.env)'
        else:
            to_delete.add(key)
    for key, value in changes.items():
        s = reg.BY_KEY.get(key)
        if s is None:
            errors[str(key)[:80]] = 'unknown setting'
            continue
        if s.bootstrap:
            errors[key] = 'can only be set in the environment (.env)'
            continue
        if key in to_delete:
            errors[key] = 'cannot be changed and reset at once'
            continue
        if s.secret and (value is None or value == ''):
            to_delete.add(key)          # an empty secret = unset in the panel
            continue
        try:
            to_store[key] = s.validate(value)
        except ValueError as e:
            errors[key] = str(e)
    rows = await _rows()
    current, _ = _panel_values(rows)
    # a new server or account for the stored password: the password must be entered again (it would be sent there)
    for key, guard in reg.SECRET_GUARDS.items():
        if key in to_store and to_store[key] != _effective_typed(key, current) and guard not in to_store \
                and guard not in to_delete and _effective_typed(guard, current):
            errors[key] = f'enter {guard} again in the same save (it would be sent to the new server or account)'

    # the login method must stay usable (2.11): checked on the merged result of this save
    def after(key):
        if key in to_store:
            return to_store[key]
        if key in to_delete:
            return env_or_default(key)
        return _effective_typed(key, current)
    for key, msg in reg.cross_check(after, set(to_store) | to_delete).items():
        errors.setdefault(key, msg)
    if errors:
        raise SettingsError(errors)

    from rethinkdb import r
    tbl, conn = await _table()
    changed = []
    for key, typed in to_store.items():
        s = reg.BY_KEY[key]
        if not s.secret and key in current and current[key] == typed:
            continue
        row = {'id': key, 'updated_at': r.now(), 'updated_by': user}
        if s.secret:
            row['enc'] = encrypt(typed)
        else:
            row['value'] = typed
        await run(tbl.insert(row, conflict='replace'), conn)
        changed.append(key)
        if s.secret:
            log.info('Setting %s changed by %r (panel, secret value not logged)', key, user)
        else:
            log.info('Setting %s changed by %r (panel): %s', key, user, s.to_text(typed)[:200])
    for key in sorted(to_delete):
        res = await run(tbl.get(key).delete(), conn)
        if res.get('deleted'):
            changed.append(key)
            log.info('Setting %s reset by %r (env / default applies again)', key, user)
    if changed:
        await run(tbl.insert({'id': REV_ID, 'rev': 1},
                             conflict=lambda _id, old, new: old.merge({'rev': old['rev'].default(0).add(1)})), conn)
        await refresh(force=True)
    return changed


# --- command line (manage.py settings) ------------------------------------------------------------

async def cli_list(out=print) -> None:
    data = await describe()
    for d in data['settings']:
        if d['bootstrap']:
            continue
        if d['secret']:
            shown = '(set)' if d['is_set'] else '(not set)'
        else:
            shown = reg.BY_KEY[d['key']].to_text(d['value'])
        flag = f"  ! {d['error']}" if d['error'] else ''
        out(f"{d['key']:34} {d['source']:8} {shown}{flag}")


def _cli_typed(s: reg.Setting, text: str):
    """A command-line value as the panel would send it (``KEY=`` = empty text / empty list / unset secret)."""
    if text.strip() == '':
        return [] if s.kind == 'list' else '' if s.kind == 'str' else None
    return s.from_text(text)


async def cli_set(items: List[str], out=print, ask_secret=None) -> bool:
    """
    ``KEY=value`` pairs stored as panel values, validated like the panel (all or nothing). A secret given as a bare
    ``KEY`` is asked for without echo, so it does not end up in the shell history.
    """
    if not items:
        out('Give KEY=value pairs, e.g. settings set LDAP_DEFAULT_ROLE=operator')
        return False
    values: Dict[str, Any] = {}
    errors: Dict[str, str] = {}
    for item in items:
        key, sep, text = item.partition('=')
        key = key.strip().upper()
        s = reg.BY_KEY.get(key)
        if s is None or s.bootstrap:
            errors[key] = 'unknown setting' if s is None else 'can only be set in the environment (.env)'
            continue
        if not sep:
            if not s.secret:
                errors[key] = f'give a value: {key}=...'
                continue
            if ask_secret is None:
                import getpass
                ask_secret = getpass.getpass
            text = ask_secret(f'{key} (not shown, Enter = unset): ')
        try:
            values[key] = _cli_typed(s, text)
        except ValueError as e:
            errors[key] = str(e) or 'not a valid value'
    if not errors:
        try:
            changed = await save(values, [], 'cli')
        except SettingsError as e:
            errors = e.errors
    if errors:
        for k, v in errors.items():
            out(f'  {k}: {v}')
        out('Nothing was changed.')
        return False
    for key in changed:
        s = reg.BY_KEY[key]
        shown = '(set)' if s.secret and key in values and values[key] not in (None, '') else \
            '(unset)' if s.secret else s.to_text(values[key])
        out(f'  {key} = {shown}')
    out(f'Changed: {", ".join(changed) or "nothing (the same values are already set)"}. The running application '
        f'applies them within a few seconds.')
    return True


async def cli_reset(keys: List[str], everything: bool = False, out=print) -> bool:
    rows = await _rows()
    if everything:
        keys = sorted(rows)
    unknown = [k for k in keys if k not in reg.BY_KEY or reg.BY_KEY[k].bootstrap]
    if unknown:
        out(f'Unknown or env-only settings: {", ".join(unknown)}')
        return False
    changed = await save({}, keys, 'cli')
    out(f'Reset: {", ".join(changed) or "nothing (no panel values)"}')
    return True
