"""The Oracul's model roles: which setting each `pipeline/models.yaml` role is the default of, and
the startup line that says what a process runs (retro#1102, umbrella Daatan/platform#60).

Where the rollout stands: a role's registry model is the DEFAULT of one setting (`Field(
default_factory=default_model(role))` in tm/config.py and the api's config.py), and the env still
wins over it, as it won over the old literal. So the stages that fall back to that setting
(`settlement_verifier_model or judge_model`, ...) and every reader of it are unchanged.

The startup line, one per role a process calls:

    event=model_config role=judge provider=litellm setting=judge_model model=vertex_ai/... source=env registry_model=bedrock/...
    event=model_config role=jev_gate_ab provider=litellm setting=jev_gate_ab_model model=bedrock/... source=registry

``source=env`` when the env or the `.env` file set the setting at startup (``registry_model`` is
added when that differs from the registry), ``source=registry`` when the setting is on its
default. The stages that inherit a role through their own optional setting are not listed: their
own knobs (RELEVANCE_MODEL, QUERY_DISTILL_MODEL, ...) are in the `event=effective_config` lines.

Stage roles (step 3a): one registry role per call site of `judge` and `gatekeeper`, so that each
call site's params can move into its own role (step 3b). STAGE_PARENT maps each to its parent.
Nothing reads a stage role's model yet: the call site still takes today's chain
(`settlement_verifier_model or judge_model`, ...), so the stage role's model must equal its
parent's (a CI test enforces it) and has no startup line. Its own model is first read in step 7.

Call params (step 3b): the roles in PARAM_ROLES hold their call site's params, and the call site
reads them here: `role_params(role)` (temperature, max_tokens) and `role_timeout_s(role)` (the
`timeout` in whole seconds). Where a setting already held the value (the stage timeouts, the
extractor's `extractor_max_tokens`), the setting's default comes from the role
(`default_timeout_s`, `default_param`), the call site reads the setting, and the env still wins,
as in step 2.
The params are passed as written: tm/llm.py drops what the model actually called rejects (the
model can come from the env or the request, not the role). pipeline/models.yaml's `models:`
records that rule per model id (step 4a), and tm/llm.py reads it there (step 4b), keeping its
name lists for ids the registry does not list.
"""
from __future__ import annotations

from typing import Any, Callable, Iterable, Mapping

from tm.model_registry import RegistryError, registry

# role -> (scope, setting). The scope names the settings object: "tm" is tm.config.settings, "api"
# is forecast_api.config.settings. calibrate_edges has no setting: bayesoracle/calibrate_edges.py
# reads CALIBRATE_EDGES_MODEL itself and falls back to model("calibrate_edges").
SETTINGS: dict[str, tuple[str, str]] = {
    "gatekeeper": ("tm", "gatekeeper_model"),
    "extractor": ("tm", "extractor_model"),
    "aggregator": ("tm", "aggregator_model"),
    "judge": ("api", "judge_model"),
    "jev_gate_ab": ("api", "jev_gate_ab_model"),
}
# The roles each long-running process calls: oracle-api (the /forecast live gate, the extractor,
# the judge-backed stages, the Jev A/B rewrite) and the batch truthmachine loop.
API_ROLES = ("gatekeeper", "extractor", "judge", "jev_gate_ab")
BATCH_ROLES = ("gatekeeper", "extractor", "aggregator")

# Stage role -> the role whose setting its call site falls back to today. The call site and its
# model chain are in each role's `note` in models.yaml.
STAGE_PARENT: dict[str, str] = {
    "settlement_verifier": "judge",
    "subject_card": "judge",
    "premise_verifier": "judge",
    "event_decomposition": "judge",
    "llm_proxy": "judge",
    "v2_decompose": "judge",
    "anchor_match": "judge",
    "precursor_match": "judge",
    "gatekeeper_batch": "gatekeeper",
    "gatekeeper_forecast": "gatekeeper",
    "relevance": "gatekeeper",
    "query_distill": "gatekeeper",
    "improve_keywords": "gatekeeper",
}

# The roles whose params their call site reads (step 3b, a few roles per PR). Every other
# role (gatekeeper, judge: no call site of their own) sets no params and no timeout:
# pipeline/tests/test_model_registry.py checks both.
PARAM_ROLES = frozenset({
    # under judge
    "settlement_verifier", "subject_card", "premise_verifier", "event_decomposition",
    "llm_proxy", "v2_decompose", "anchor_match", "precursor_match",
    # under gatekeeper: tm/gatekeeper.py's call line, named by its caller's `role`
    "gatekeeper_batch", "gatekeeper_forecast", "relevance",
    # under gatekeeper: their own call sites
    "query_distill", "improve_keywords",
    # their own roles, one call site each
    "aggregator", "jev_gate_ab", "calibrate_edges",
    # tm/extractor.py's call line, for both lanes (its max_tokens through extractor_max_tokens)
    "extractor",
})


def model(role: str) -> str:
    """The registry's model id for `role`."""
    model_id = registry().role(role).model
    if model_id is None:  # only a MODELLESS_PROVIDERS role has none, and retro has no such provider
        raise RegistryError(f"models.yaml: roles.{role} has no model")
    return model_id


def default_model(role: str) -> Callable[[], str]:
    """A pydantic `default_factory`: the setting's default is the role's registry model."""
    return lambda: model(role)


def role_params(role: str) -> dict[str, Any]:
    """The role's params as written in models.yaml (neutral names, which are also tm.llm's kwarg
    names), for the call site to pass on: `complete_text_once(model, ..., **role_params(role))`."""
    return dict(registry().role(role).params)


def stage_call_params(
    role: str, *, max_tokens: int | None = None, reasoning_effort: str | None = None,
) -> dict[str, Any]:
    """`role_params(role)` with a stage's two optional overrides (retro#1225), for a judge stage
    that can be pointed at a Gemini model by its own `*_model` setting. A Gemini 3.x model thinks
    by default and spends the thoughts out of `max_tokens`, so such a stage needs a thinking level
    and a larger cap than the role's. Both come from the stage's settings; unset (None, 0 or "")
    they add nothing, so the call is the role's own."""
    params = role_params(role)
    if max_tokens:
        params["max_tokens"] = max_tokens
    if reasoning_effort:
        params["reasoning_effort"] = reasoning_effort
    return params


def role_timeout_s(role: str) -> int:
    """The role's `timeout_ms` as the call's `timeout`: whole seconds, an int, as the call sites
    always sent it."""
    timeout_ms = registry().role(role).timeout_ms
    if timeout_ms is None or timeout_ms % 1000:
        raise RegistryError(f"models.yaml: roles.{role}.timeout_ms must be set, in whole seconds "
                            f"(got {timeout_ms!r})")
    return timeout_ms // 1000


def default_timeout_s(role: str) -> Callable[[], int]:
    """A pydantic `default_factory`: the setting's default is the role's timeout, in seconds."""
    return lambda: role_timeout_s(role)


def default_param(role: str, name: str) -> Callable[[], Any]:
    """A pydantic `default_factory`: the setting's default is the role's param `name`."""
    def factory() -> Any:
        params = registry().role(role).params
        if name not in params:
            raise RegistryError(f"models.yaml: roles.{role}.params.{name} must be set")
        return params[name]
    return factory


def model_config_lines(roles: Iterable[str], settings: Mapping[str, Any],
                       set_at_start: Mapping[str, frozenset[str]]) -> list[str]:
    """One `event=model_config` line per role. `settings` and `set_at_start` are keyed by scope
    ("tm", "api"); `set_at_start` is the settings object's `model_fields_set` taken when it was
    built, before anything assigned a field."""
    lines = []
    for role in roles:
        scope, setting = SETTINGS[role]
        value = getattr(settings[scope], setting)
        registry_model = model(role)
        line = f"event=model_config role={role} provider=litellm setting={setting} model={value}"
        if setting in set_at_start[scope]:
            line += " source=env"
            if value != registry_model:
                line += f" registry_model={registry_model}"
        else:
            line += " source=registry"
        lines.append(line)
    return lines
