"""Which model ids a caller may name in a request (retro#1082).

The set is derived from what the service is already configured to run, so there is no second
list to keep: every role in ``pipeline/models.yaml``, every ``*_model`` / ``*_models`` setting of
this service and of the pipeline (env and drop-ins included), and both sides of
``REQUEST_MODEL_MAP``. To allow one more id without running it anywhere, map it to itself there.

``REQUEST_MODEL_ALLOWLIST_REFUSE`` is off by default: a refused name is only logged, and the
request runs as before.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from fastapi import HTTPException, status

from tm.config import settings as pipeline_settings
from tm.model_registry import registry

from .auth import ApiKeyClient
from .config import settings
from .settings_groups import grouped

logger = logging.getLogger(__name__)


def _setting_models(source: Any) -> set[str]:
    found: set[str] = set()
    for name in type(source).model_fields:
        if not name.endswith(("_model", "_models")):
            continue
        value = getattr(source, name)
        if isinstance(value, str):
            found.update(part.strip() for part in value.split(",") if part.strip())
    return found


def allowed_models() -> set[str]:
    """Read on each call: the settings can differ per process and between tests."""
    mapping = grouped(settings).core.request_model_map
    return (
        {role.model for role in registry().roles.values() if role.model}
        | _setting_models(settings)
        | _setting_models(pipeline_settings)
        | set(mapping)
        | set(mapping.values())
    )


def check_request_model(
    model: Optional[str], *, route: str, client: Optional[ApiKeyClient] = None
) -> None:
    """Log a caller-named model that is not allowed, and refuse it (400) when the setting is on.

    Two reasons: the id is not in ``allowed_models()``, or the key is spend-capped
    (``max_articles``), which does not get to choose a model. No ``model`` = nothing to check.
    """
    if not model:
        return
    if client is not None and client.max_articles is not None:
        reason = "capped_key"
    elif model not in allowed_models():
        reason = "not_allowed"
    else:
        return
    refuse = grouped(settings).core.request_model_allowlist_refuse
    # %r and the cut: the value is the caller's, and must not forge or flood log lines.
    logger.warning(
        "event=request_model_refused route=%s client=%s reason=%s refusing=%s model=%r",
        route, client.name if client else "unknown", reason, refuse, model[:200],
    )
    if refuse:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Model not allowed")
