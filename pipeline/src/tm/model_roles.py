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


def model(role: str) -> str:
    """The registry's model id for `role`."""
    model_id = registry().role(role).model
    if model_id is None:  # only a MODELLESS_PROVIDERS role has none, and retro has no such provider
        raise RegistryError(f"models.yaml: roles.{role} has no model")
    return model_id


def default_model(role: str) -> Callable[[], str]:
    """A pydantic `default_factory`: the setting's default is the role's registry model."""
    return lambda: model(role)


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
