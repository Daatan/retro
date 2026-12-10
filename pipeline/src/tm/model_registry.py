"""The model registry loader (news-indexer#549, umbrella Daatan/platform#60).

Reads `models.yaml` at the repo root and checks it: unknown keys, a provider or param this repo
doesn't know, a quirk rule without a `note`, a role that sends a param its model rejects. One
role's values:

    reg = registry()               # read and checked once per process; raises RegistryError
    role = reg.role("translate")   # provider, model, params as written, region, timeout_ms, ...
    reg.call_params(role)          # the params after the model's quirks: what to send

Call sites map the neutral param names to their own wire names.

This module is the shared loader of platform#60 (decision Q7: one small module, copied into each
Python repo, no cross-repo dependency). Only the block marked "This repo" differs between the
copies; keep the rest identical.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

import yaml

# ---- This repo ------------------------------------------------------------------------------
# retro (retro#1102): models.yaml sits in pipeline/, the nearest one above this file, so the CI
# and deploy path filters (pipeline/**) cover it. tm/model_roles.py maps roles to settings, and
# the stage roles (one per call site) to their parent.
ROLES = frozenset({"gatekeeper", "extractor", "aggregator", "judge", "jev_gate_ab",
                   "calibrate_edges",
                   # under judge
                   "settlement_verifier", "subject_card", "premise_verifier",
                   "event_decomposition", "llm_proxy", "v2_decompose", "anchor_match",
                   "precursor_match",
                   # under gatekeeper
                   "gatekeeper_batch", "gatekeeper_forecast", "relevance", "query_distill",
                   "improve_keywords"})
# One provider: litellm routes on the id's own prefix (bedrock/, vertex_ai/, gemini/, ...).
PROVIDERS = frozenset({"litellm"})
# Providers that take no model id and no params. None in retro.
MODELLESS_PROVIDERS: frozenset[str] = frozenset()
# Providers whose server keeps its own registry and applies the quirks of the models it calls,
# so the id and params pass through unchanged. None in retro.
REMOTE_PROVIDERS: frozenset[str] = frozenset()
# Named quirk hooks for what no rule can express: (value, params being built) -> None, editing
# the params in place. None in retro yet.
HOOKS: dict[str, Callable[[Any, dict[str, Any]], None]] = {}
# ---------------------------------------------------------------------------------------------

FILE_NAME = "models.yaml"
PARAMS = ("temperature", "max_tokens", "reasoning_budget")
_RULES = frozenset({"ok", "ignore", "reject", "rename", "hook"})
_RULE_KEYS = {"ok": {"note"}, "ignore": {"note"}, "reject": {"note"}, "rename": {"note", "to"},
              "hook": {"note", "hook"}}
_ROLE_KEYS = frozenset({"provider", "model", "params", "force", "region", "timeout_ms", "note",
                        "eval", "eval_result"})
_ROUTE_PREFIX = re.compile(r"^(bedrock|vertex_ai|google)/")
_PROFILE_PREFIX = re.compile(r"^(us|eu|apac|global)\.")


class RegistryError(ValueError):
    """models.yaml is malformed, or a role asks for something its model can't take."""


def normalize_model_id(model_id: str) -> str:
    """The id quirks are keyed by: route prefix (`bedrock/`, `vertex_ai/`, `google/`) and
    inference-profile prefix (`us.`, `eu.`, `apac.`, `global.`) removed."""
    return _PROFILE_PREFIX.sub("", _ROUTE_PREFIX.sub("", model_id))


@dataclass(frozen=True)
class EvalResult:
    model: str
    ref: str


@dataclass(frozen=True)
class Role:
    name: str
    provider: str
    model: str | None
    params: dict[str, Any] = field(default_factory=dict)
    force: tuple[str, ...] = ()
    region: str | None = None
    timeout_ms: int | None = None
    note: str | None = None
    eval: str | None = None
    eval_result: EvalResult | None = None


@dataclass(frozen=True)
class Registry:
    models: dict[str, dict[str, dict[str, Any]]]
    roles: dict[str, Role]

    def role(self, name: str) -> Role:
        try:
            return self.roles[name]
        except KeyError:
            raise RegistryError(f"{FILE_NAME}: no role {name!r}") from None

    def call_params(self, role: Role) -> dict[str, Any]:
        """The role's params after its model's quirks."""
        return self.apply_quirks(role.provider, role.model, role.params, role.force)

    def apply_quirks(self, provider: str, model: str | None, params: dict[str, Any],
                     force: tuple[str, ...] = ()) -> dict[str, Any]:
        """`params` as `model` takes them: `ignore`d ones dropped (unless forced), `rename`d ones
        moved, hooks run. Raises RegistryError on a param the model rejects."""
        if model is None or provider in REMOTE_PROVIDERS:
            return dict(params)
        rules = self.models.get(normalize_model_id(model), {})
        out: dict[str, Any] = {}
        hooks: list[tuple[str, Any]] = []
        for name, value in params.items():
            rule = rules.get(name, {"rule": "ok"})
            kind = rule["rule"]
            if kind == "reject":
                raise RegistryError(f"{model} rejects {name!r}: {rule['note']}")
            if kind == "ok" or name in force:
                out[name] = value
            elif kind == "rename":
                out[rule["to"]] = value
            elif kind == "hook":
                hooks.append((rule["hook"], value))
            # "ignore": dropped
        for hook, value in hooks:
            HOOKS[hook](value, out)
        return out


def eval_problems(reg: Registry) -> list[str]:
    """Roles whose quality gate is out of date: an `eval` with no `eval_result`, or an
    `eval_result` for another model than the role's. CI fails on any (decision Q6); evals
    themselves never run in CI."""
    problems = []
    for role in reg.roles.values():
        if role.eval and role.eval_result is None:
            problems.append(f"{role.name}: has `eval` but no `eval_result`")
        elif role.eval_result and role.eval_result.model != role.model:
            problems.append(
                f"{role.name}: model is {role.model!r} but the last eval ran on "
                f"{role.eval_result.model!r} ({role.eval_result.ref}). Re-run `{role.eval}` and "
                f"update `eval_result`."
            )
    return problems


# ---- Parsing --------------------------------------------------------------------------------

def _fail(where: str, msg: str) -> RegistryError:
    return RegistryError(f"{FILE_NAME}: {where}: {msg}")


def _check_keys(where: str, raw: dict, allowed: frozenset[str] | set[str]) -> None:
    unknown = sorted(set(raw) - set(allowed))
    if unknown:
        raise _fail(where, f"unknown key(s) {unknown}; allowed: {sorted(allowed)}")


def _text(where: str, value: Any) -> str | None:
    """An optional string: absent, or non-empty."""
    return None if value is None else _required_text(where, value)


def _required_text(where: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _fail(where, "must be a non-empty string")
    return value


def _parse_models(raw: Any) -> dict[str, dict[str, dict[str, Any]]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise _fail("models", "must be a mapping of model id to quirk rules")
    models: dict[str, dict[str, dict[str, Any]]] = {}
    for model_id, rules in raw.items():
        where = f"models.{model_id}"
        if not isinstance(model_id, str) or normalize_model_id(model_id) != model_id:
            raise _fail(where, f"key by the normalised id ({normalize_model_id(str(model_id))!r}), "
                               "or the quirk never matches another route to the same model")
        if not isinstance(rules, dict) or not rules:
            raise _fail(where, "must map params to rules")
        models[model_id] = {}
        for param, rule in rules.items():
            pwhere = f"{where}.{param}"
            if param not in PARAMS:
                raise _fail(pwhere, f"unknown param; known: {list(PARAMS)}")
            if not isinstance(rule, dict) or rule.get("rule") not in _RULES:
                raise _fail(pwhere, f"needs `rule:` one of {sorted(_RULES)}")
            kind = rule["rule"]
            _check_keys(pwhere, rule, _RULE_KEYS[kind] | {"rule"})
            _required_text(f"{pwhere}.note", rule.get("note"))
            if kind == "rename" and (rule.get("to") not in PARAMS or rule["to"] == param):
                raise _fail(pwhere, f"`to:` must be another param of {list(PARAMS)}")
            if kind == "hook" and rule.get("hook") not in HOOKS:
                raise _fail(pwhere, f"unknown hook {rule.get('hook')!r}; known: {sorted(HOOKS)}")
            models[model_id][param] = dict(rule)
    return models


def _parse_param(where: str, name: str, value: Any) -> Any:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise _fail(where, "must be a number")
    if name == "temperature":
        if value < 0:
            raise _fail(where, "must be >= 0")
        return float(value)
    if not isinstance(value, int) or value < (1 if name == "max_tokens" else 0):
        raise _fail(where, "must be a whole number" + (" > 0" if name == "max_tokens" else " >= 0"))
    return value


def _parse_role(name: str, raw: Any) -> Role:
    where = f"roles.{name}"
    if not isinstance(raw, dict):
        raise _fail(where, "must be a mapping")
    _check_keys(where, raw, _ROLE_KEYS)
    provider = raw.get("provider")
    if provider not in PROVIDERS:
        raise _fail(f"{where}.provider", f"{provider!r} is not one of {sorted(PROVIDERS)}")
    params_raw = raw.get("params") or {}
    if not isinstance(params_raw, dict):
        raise _fail(f"{where}.params", "must be a mapping")
    if provider in MODELLESS_PROVIDERS:
        if raw.get("model") is not None or params_raw:
            raise _fail(where, f"provider {provider!r} takes no model and no params")
        model = None
    else:
        model = _required_text(f"{where}.model", raw.get("model"))
    params = {}
    for pname, value in params_raw.items():
        if pname not in PARAMS:
            raise _fail(f"{where}.params.{pname}", f"unknown param; known: {list(PARAMS)}")
        params[pname] = _parse_param(f"{where}.params.{pname}", pname, value)
    force = raw.get("force") or []
    if not isinstance(force, list) or any(p not in PARAMS for p in force):
        raise _fail(f"{where}.force", f"must be a list of params from {list(PARAMS)}")
    timeout_ms = raw.get("timeout_ms")
    if timeout_ms is not None and (isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int)
                                   or timeout_ms <= 0):
        raise _fail(f"{where}.timeout_ms", "must be a whole number of milliseconds > 0")
    eval_result = None
    if raw.get("eval_result") is not None:
        er = raw["eval_result"]
        if not isinstance(er, dict):
            raise _fail(f"{where}.eval_result", "must be a mapping with `model` and `ref`")
        _check_keys(f"{where}.eval_result", er, {"model", "ref"})
        eval_result = EvalResult(
            model=_required_text(f"{where}.eval_result.model", er.get("model")),
            ref=_required_text(f"{where}.eval_result.ref", er.get("ref")),
        )
    return Role(
        name=name,
        provider=provider,
        model=model,
        params=params,
        force=tuple(force),
        region=_text(f"{where}.region", raw.get("region")),
        timeout_ms=timeout_ms,
        note=_text(f"{where}.note", raw.get("note")),
        eval=_text(f"{where}.eval", raw.get("eval")),
        eval_result=eval_result,
    )


def parse(data: Any) -> Registry:
    """Check a loaded models.yaml and build the registry. Raises RegistryError."""
    if not isinstance(data, dict):
        raise RegistryError(f"{FILE_NAME}: must be a mapping with `models` and `roles`")
    _check_keys("top level", data, {"models", "roles"})
    models = _parse_models(data.get("models"))
    roles_raw = data.get("roles")
    if not isinstance(roles_raw, dict):
        raise RegistryError(f"{FILE_NAME}: `roles` must be a mapping")
    missing, unknown = sorted(ROLES - set(roles_raw)), sorted(set(roles_raw) - ROLES)
    if missing or unknown:
        raise RegistryError(
            f"{FILE_NAME}: roles must be exactly {sorted(ROLES)}; missing {missing}, unknown {unknown}"
        )
    reg = Registry(models=models, roles={n: _parse_role(n, r) for n, r in roles_raw.items()})
    for role in reg.roles.values():
        reg.call_params(role)  # a rejected param fails here, at startup and in CI
    return reg


def find_file() -> Path:
    """models.yaml at the repo root, found from this file (never the cwd), the way sources.yaml
    is found."""
    p = Path(__file__).resolve().parent
    for _ in range(8):
        candidate = p / FILE_NAME
        if candidate.exists():
            return candidate
        p = p.parent
    raise RegistryError(f"{FILE_NAME} not found above {Path(__file__).resolve().parent}")


def load(path: Path) -> Registry:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as e:
        raise RegistryError(f"cannot read {path}: {e}") from e
    return parse(data)


@lru_cache(maxsize=1)
def registry() -> Registry:
    """The repo's registry, read once per process."""
    return load(find_file())
