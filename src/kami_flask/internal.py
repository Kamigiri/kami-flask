"""Credential check for an app's internal routes (Docker network only; the proxy answers 404 for them).

Use it in a blueprint's ``before_request`` together with ``auth.exempt(app, prefix)``::

    bp = Blueprint("hub_internal", __name__, url_prefix="/api/internal/notifications")
    bp.before_request(internal.require_internal_token)

Only Bearer ``INTERNAL_TOKEN`` opens these routes; a session, ``API_TOKEN`` or the gateway never do.
"""

from __future__ import annotations

from flask import current_app, jsonify, request
from flask.typing import ResponseReturnValue

from .auth import same


def require_internal_token() -> ResponseReturnValue | None:
    """``None`` when the request carries the internal token; otherwise 404 (no token configured) or a JSON 401."""
    token = current_app.extensions["kami"].settings.internal_token
    if not token:
        return jsonify({"error": "Not Found"}), 404
    header = request.headers.get("Authorization", "")
    if not same(header, f"Bearer {token}"):
        return jsonify({"error": "Not authenticated"}), 401
    return None
