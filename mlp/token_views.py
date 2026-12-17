"""
API token management (2.10): the caller's own tokens and, for admins, everyone's. Session endpoints on the blueprint of
:mod:`mlp.views` (same CSRF guard, request scope and error handling); a bearer token never authenticates them.
See docs/DESIGN-v2.md, "REST API and MCP".
"""
import logging

from quart import Response, g, jsonify

from mlp import api, auth, settings, tokens
from mlp.queries import host_scope
from mlp.views import _json_body, admin_required, bp, login_required

log = logging.getLogger(__name__)


def _switches_on() -> bool:
    return bool(settings.api_enabled or settings.mcp_enabled)


@bp.route('/api/tokens', methods=['GET'])
@login_required
async def tokens_own():
    if not _switches_on() and g.mlp_role != 'admin':
        return api.error('NOT_FOUND', 'Unknown API endpoint.', 404)
    return jsonify({
        'tokens': await tokens.list_tokens(auth.auth_mode(), g.mlp_key),
        'may_create': tokens.may_manage(g.mlp_role),
        'max_days': int(settings.api_token_max_days or 0),
        'api_enabled': bool(settings.api_enabled), 'mcp_enabled': bool(settings.mcp_enabled),
    })


@bp.route('/api/tokens', methods=['POST'])
@login_required
async def tokens_create():
    if not _switches_on():
        return api.error('NOT_FOUND', 'Unknown API endpoint.', 404)
    if not tokens.may_manage(g.mlp_role):
        return api.error('TOKENS_NOT_ALLOWED', 'Operators may not create API tokens here.', 403)
    body = await _json_body()
    try:
        mode = auth.auth_mode()
        value, entry = await tokens.create(mode, g.mlp_key, body, host_scope(), g.mlp_login,
                                           display=g.mlp_login if mode == 'entra' else None)
    except tokens.InvalidInput as e:
        return api.error('INVALID_TOKEN', 'Some values are not valid.', 400, extra={'errors': e.errors})
    except OverflowError as e:
        return api.error('TOO_MANY_TOKENS', str(e), 409)
    resp = jsonify({'token': value, 'entry': entry})
    resp.headers['Cache-Control'] = 'no-store'
    return resp, 201


@bp.route('/api/tokens/<token_id>', methods=['DELETE'])
@login_required
async def tokens_revoke(token_id):
    row = await tokens.get(token_id)
    mine = row is not None and row.get('owner') == tokens.owner_id(auth.auth_mode(), g.mlp_key)
    if row is None or not (mine or g.mlp_role == 'admin'):
        return api.error('NOT_FOUND', 'No such token.', 404)
    await tokens.revoke(row, g.mlp_login)
    return Response('', status=204)


@bp.route('/api/admin/tokens', methods=['GET'])
@admin_required
async def tokens_all():
    return jsonify({'tokens': await tokens.list_tokens()})
