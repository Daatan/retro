"""Startup log of the effective configuration (retro#1118).

One line per setting that is off its code default or was set explicitly, with where the value
came from, so "what is this process actually running" is one grep of the log instead of a read
of `.env`, every installed drop-in and the code defaults. Report only: it never changes a value,
and the caller (`main.lifespan`) wraps it so a bug here cannot stop the service from starting.

    event=effective_config scope=api name=jev_gate_threshold source=dropin:jev-gate-enforce.conf value=0.07
    event=effective_config scope=tm name=openrouter_api_key source=env secret=1

Sources:
  * ``dropin:<file>`` the process env holds the value the last installed drop-in assigns.
  * ``env`` the process env, with no drop-in for it. ``dropin_overridden=<file>`` is added when
    a drop-in assigns a DIFFERENT value: systemd's EnvironmentFile (`.env`) outranks a drop-in's
    Environment=, so the drop-in is not what runs.
  * ``set`` set, but not from the process env: pydantic's own `env_file` read, or an assignment
    after startup (pydantic records both the same way, so they cannot be told apart).
  * ``code`` off its default without being set: a validator.

Secrets: a field is secret when it is typed SecretStr/SecretBytes, or when its name has a key,
token, secret, password or credential part and it is not in ``NOT_SECRET``. Neither settings
class uses SecretStr today, so the name rule is what applies, and it fails closed: a new
``*_api_key`` field is secret without anyone remembering to list it. A secret line carries its
name and source only, never the value, its length or a prefix. Every other value also has any
secret field's value masked out of it, and URL userinfo and query values are masked, so a key
pasted into a URL setting does not leak either.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shlex
import typing
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from pydantic import BaseModel, SecretBytes, SecretStr
from pydantic.fields import FieldInfo

DEFAULT_DROPIN_DIR = Path("/etc/systemd/system/oracle-api.service.d")

_SECRET_NAME = re.compile(
    r"(?:^|_)(?:keys?|tokens?|secrets?|passwords?|passwd|credentials?|dsn|private)(?:_|$)",
    re.IGNORECASE,
)

# Names the rule above catches that hold no secret. Each entry needs its reason; a stale entry
# (no such field) fails test_effective_config.
NOT_SECRET: frozenset[str] = frozenset({
    "event_key_dependence_collapse",  # a bool flag; "key" is the event key
    "extractor_max_tokens",  # a token count
    "premise_verifier_max_tokens",  # a token count
    "settlement_verifier_max_tokens",  # a token count
    "settlement_row_verifier_max_tokens",  # a token count
    "subject_gate_max_tokens",  # a token count
})

_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)[^/@\s\"]+@")
_URL_QUERY_VALUE = re.compile(r"([?&][^=&#\s\"]+=)[^&#\s\"]*")
# A secret shorter than this is not masked inside other values: "1" or "x" would mask everything.
_MIN_MASKED_SECRET = 8
MAX_VALUE_CHARS = 160


def _is_secret_type(annotation: Any) -> bool:
    if annotation in (SecretStr, SecretBytes):
        return True
    return any(_is_secret_type(arg) for arg in typing.get_args(annotation))


def is_secret(name: str, field: FieldInfo) -> bool:
    if _is_secret_type(field.annotation):
        return True
    if name in NOT_SECRET:
        return False
    return bool(_SECRET_NAME.search(name))


def secret_fields(settings_cls: type[BaseModel]) -> set[str]:
    return {name for name, field in settings_cls.model_fields.items() if is_secret(name, field)}


def parse_dropins(directory: Path) -> tuple[dict[str, tuple[str, str]], list[str]]:
    """``NAME -> (value, file)`` for the Environment= assignments systemd would apply from
    *directory*, plus the files that could not be read.

    Files in lexical order, later assignments win, only the [Service] section, quoting as
    systemd splits it, and an empty ``Environment=`` clearing everything assigned before it.
    A missing directory is no drop-ins, not an error.
    """
    env: dict[str, tuple[str, str]] = {}
    unreadable: list[str] = []
    if not directory.is_dir():
        return env, unreadable
    for path in sorted(directory.glob("*.conf")):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            unreadable.append(path.name)
            continue
        section = ""
        for raw in lines:
            line = raw.strip()
            if not line or line[0] in "#;":
                continue
            if line.startswith("["):
                section = line
                continue
            key, sep, rhs = line.partition("=")
            if section != "[Service]" or not sep or key.strip() != "Environment":
                continue
            rhs = rhs.strip()
            if not rhs:
                env.clear()
                continue
            try:
                items = shlex.split(rhs)
            except ValueError:
                unreadable.append(path.name)
                continue
            for item in items:
                name, eq, value = item.partition("=")
                if eq and name:
                    env[name.upper()] = (value, path.name)
    return env, unreadable


def _default(field: FieldInfo) -> tuple[bool, Any]:
    """``(has_default, default)``; a required field or a data-dependent factory has none."""
    if field.is_required():
        return False, None
    try:
        return True, field.get_default(call_default_factory=True)
    except Exception:  # noqa: BLE001 - a factory that needs validated data: treat as no default
        return False, None


def _mask(text: str, secrets: Sequence[str]) -> str:
    for secret in secrets:
        text = text.replace(secret, "***")
        escaped = json.dumps(secret, ensure_ascii=False)[1:-1]
        if escaped != secret:
            text = text.replace(escaped, "***")
    text = _URL_USERINFO.sub(r"\1***@", text)
    return _URL_QUERY_VALUE.sub(r"\1***", text)


def format_value(value: Any, secrets: Sequence[str]) -> str:
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    elif isinstance(value, (set, frozenset)):
        value = sorted(value, key=str)
    text = _mask(json.dumps(value, default=str, ensure_ascii=False, sort_keys=True), secrets)
    if len(text) > MAX_VALUE_CHARS:
        text = text[:MAX_VALUE_CHARS] + "..."
    return text


def _secret_values(scoped: Sequence[tuple[str, BaseModel]]) -> list[str]:
    values: set[str] = set()
    for _, settings in scoped:
        for name in secret_fields(type(settings)):
            raw = getattr(settings, name, None)
            if isinstance(raw, (SecretStr, SecretBytes)):
                raw = raw.get_secret_value()
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", "replace")
            if isinstance(raw, str) and len(raw) >= _MIN_MASKED_SECRET:
                values.add(raw)
    # Longest first, so a secret that contains another is masked whole.
    return sorted(values, key=len, reverse=True)


def effective_config_lines(
    scope: str,
    settings: BaseModel,
    *,
    environ: Mapping[str, str],
    dropins: Mapping[str, tuple[str, str]],
    secrets: Sequence[str],
) -> list[str]:
    env_upper = {k.upper(): v for k, v in environ.items()}
    fields_set = settings.model_fields_set
    lines: list[str] = []
    for name, field in sorted(type(settings).model_fields.items()):
        value = getattr(settings, name, None)
        has_default, default = _default(field)
        try:
            at_default = has_default and bool(value == default)
        except Exception:  # noqa: BLE001 - an uncomparable value counts as changed
            at_default = False
        if at_default and name not in fields_set:
            continue
        env_name = name.upper()
        dropin = dropins.get(env_name)
        if env_name in env_upper:
            if dropin is not None and env_upper[env_name] == dropin[0]:
                source = f"dropin:{dropin[1]}"
            elif dropin is not None:
                source = f"env dropin_overridden={dropin[1]}"
            else:
                source = "env"
        elif name in fields_set:
            source = "set"
        else:
            source = "code"
        parts = [f"event=effective_config scope={scope} name={name} source={source}"]
        if is_secret(name, field):
            parts.append("secret=1")
        else:
            parts.append(f"value={format_value(value, secrets)}")
        if at_default:
            parts.append("same_as_default=1")
        lines.append(" ".join(parts))
    return lines


def log_effective_config(
    logger: logging.Logger,
    scoped: Iterable[tuple[str, BaseModel]],
    *,
    environ: Mapping[str, str] | None = None,
    dropin_dir: Path = DEFAULT_DROPIN_DIR,
) -> None:
    scoped = list(scoped)
    env = os.environ if environ is None else environ
    dropins, unreadable = parse_dropins(dropin_dir)
    secrets = _secret_values(scoped)
    for scope, settings in scoped:
        lines = effective_config_lines(scope, settings, environ=env, dropins=dropins, secrets=secrets)
        for line in lines:
            logger.info("%s", line)
        logger.info(
            "event=effective_config_summary scope=%s fields=%d logged=%d dropin_dir=%s "
            "dropin_vars=%d dropin_unreadable=%s",
            scope, len(type(settings).model_fields), len(lines), dropin_dir, len(dropins),
            ",".join(unreadable) or "-",
        )
