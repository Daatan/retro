import hmac
import json
import logging
from dataclasses import dataclass
from functools import lru_cache
from typing import Optional

from fastapi import Header, HTTPException, status
from .config import settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ApiKeyClient:
    """Resolved caller identity for a REST request.

    ``max_articles`` is a hard per-key ceiling on how many articles a forecast
    may fetch/extract — including caller-supplied ``articles``, which previously
    bypassed every cap (docs#57: staging shared the prod key and burned
    unmetered LLM spend). ``None`` = uncapped.
    """

    name: str
    max_articles: Optional[int] = None


_DEFAULT_CLIENT = ApiKeyClient(name="default")

# retro#1082: what 24 random bytes give as base64, or 16 as hex. Advisory: startup only warns.
MIN_API_KEY_LENGTH = 32


@lru_cache(maxsize=8)
def _named_keys(raw: str) -> tuple[tuple[str, ApiKeyClient], ...]:
    """Parse ``ORACLE_API_KEYS`` into ``((key, client), …)``.

    Fail-closed on purpose: a malformed value logs an error and yields no named
    keys, so a config typo can only produce 401s for the named keys — never an
    uncapped bypass. The primary ``ORACLE_API_KEY`` is unaffected either way.
    """
    if not raw:
        return ()
    try:
        entries = []
        for name, entry in json.loads(raw).items():
            key = entry["key"]
            cap = entry.get("max_articles")
            if not isinstance(key, str) or not key:
                raise ValueError(f"client {name!r}: 'key' must be a non-empty string")
            if cap is not None and (not isinstance(cap, int) or cap < 1):
                raise ValueError(f"client {name!r}: 'max_articles' must be a positive int")
            entries.append((key, ApiKeyClient(name=name, max_articles=cap)))
        return tuple(entries)
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        logger.error("ORACLE_API_KEYS is unparseable (%s); named keys disabled", exc)
        return ()


def _same_key(given: str, expected: str) -> bool:
    """Constant-time, so response timing can't leak how much of a key matched.

    Compared as bytes: on ``str``, ``compare_digest`` raises TypeError for any non-ASCII
    character, so such a header was answered 500 instead of 401 (retro#1082).
    """
    return hmac.compare_digest(given.encode(), expected.encode())


def short_key_clients() -> list[str]:
    """Names of the clients whose configured key is shorter than ``MIN_API_KEY_LENGTH``."""
    keys = [(settings.oracle_api_key, _DEFAULT_CLIENT), *_named_keys(settings.oracle_api_keys)]
    return [client.name for key, client in keys if len(key) < MIN_API_KEY_LENGTH]


async def verify_api_key(x_api_key: str = Header(...)) -> ApiKeyClient:
    if _same_key(x_api_key, settings.oracle_api_key):
        return _DEFAULT_CLIENT
    for key, client in _named_keys(settings.oracle_api_keys):
        if _same_key(x_api_key, key):
            return client
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid API key",
    )
