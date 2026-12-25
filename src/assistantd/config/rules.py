"""rules.yaml models (spec §5.4): strict rule chains, tool args and match conditions."""

import hashlib
import json
import math
from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from ..timeutil import parse_duration
from .models import ID_PATTERN, PositiveDuration, ScriptId
from .monitors import Name

EVENT_FIELDS = ("monitor_id", "state", "previous_state", "value", "summary", "details", "ts")
STEP_FIELDS = ("status", "exit_code", "stdout_tail", "stderr_tail", "error", "duration_ms")


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


RuleId = Annotated[str, StringConstraints(pattern=ID_PATTERN)]
StepName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]*$", max_length=64)]
ArgStr = Annotated[str, Field(max_length=4096)]


def _json_value(value: Any) -> None:
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("match values must be finite JSON values")
        return
    if isinstance(value, list):
        for item in value:
            _json_value(item)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("match object keys must be strings")
            _json_value(item)
        return
    raise ValueError("match values must be JSON values")


class RuleWhen(_Model):
    event: Literal["monitor.state_changed"]
    match: dict[str, Any] = Field(default_factory=dict)

    @field_validator("match")
    @classmethod
    def _known_fields_and_json(cls, value: dict[str, Any]) -> dict[str, Any]:
        unknown = sorted(key for key in value if key not in EVENT_FIELDS)
        if unknown:
            raise ValueError(f"unknown event field(s): {', '.join(unknown)}")
        for item in value.values():
            _json_value(item)
        return value


class RuleLimits(_Model):
    max_runs: Annotated[int, Field(ge=1)] | None = None
    per: PositiveDuration | None = None
    max_consecutive_failures: Annotated[int, Field(ge=1)] | None = None


class NotifyArgs(_Model):
    text: str
    severity: Literal["info", "warning", "critical"] = "info"
    channels: list[Literal["telegram", "desktop"]] | None = None

    @field_validator("channels")
    @classmethod
    def _unique_channels(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and len(set(value)) != len(value):
            raise ValueError("channels must not repeat")
        return value


class RunScriptArgs(_Model):
    name: ScriptId
    args: Annotated[list[ArgStr], Field(max_length=32)] = Field(default_factory=list)
    timeout: PositiveDuration | None = None


class SystemctlArgs(_Model):
    unit: Name
    action: Literal["start", "stop", "restart"]
    scope: Literal["system", "user"] = "system"

    @field_validator("unit")
    @classmethod
    def _no_template_braces(cls, value: str) -> str:
        if "{" in value or "}" in value:
            raise ValueError("templates are not allowed in systemctl args")
        return value


class _StepBase(_Model):
    name: StepName | None = None
    on_error: Literal["stop", "continue"] = "stop"


class NotifyStep(_StepBase):
    tool: Literal["notify"]
    args: NotifyArgs


class RunScriptStep(_StepBase):
    tool: Literal["run_script"]
    args: RunScriptArgs


class SystemctlStep(_StepBase):
    tool: Literal["systemctl"]
    args: SystemctlArgs


RuleStep = Annotated[Union[NotifyStep, RunScriptStep, SystemctlStep], Field(discriminator="tool")]


class RuleConfig(_Model):
    id: RuleId
    enabled: bool = True
    mode: Literal["auto", "confirm", "dry_run"] = "auto"
    when: RuleWhen
    limits: RuleLimits = RuleLimits()
    timeout: PositiveDuration | None = None
    steps: Annotated[list[RuleStep], Field(min_length=1, max_length=20)]

    @model_validator(mode="after")
    def _unique_step_names(self) -> "RuleConfig":
        names = [step_name(step, index) for index, step in enumerate(self.steps)]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"duplicate step name '{duplicates[0]}'")
        return self


class RulesDocument(_Model):
    rules: list[RuleConfig] = Field(default_factory=list)


def rule_fingerprint(rule: RuleConfig) -> str:
    """Stable identity of a rule's behavior (steps/when/limits/timeout/mode); `enabled` is operational."""
    data = rule.model_dump(mode="json")
    data.pop("enabled", None)
    canonical = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def step_name(step: Any, index: int) -> str:
    """The name a step is known by in templates and run_steps; unnamed steps get step_1, step_2…."""
    return step.name if step.name is not None else f"step_{index + 1}"


def effective_rule_limits(rule: RuleConfig, policy: Any) -> tuple[int, float, int]:
    """(max_runs, per seconds, max_consecutive_failures) with the policy defaults filled in."""
    limits = rule.limits
    max_runs = limits.max_runs if limits.max_runs is not None else policy.defaults.rule_max_runs
    per = limits.per if limits.per is not None else policy.defaults.rule_per
    max_failures = (limits.max_consecutive_failures if limits.max_consecutive_failures is not None
                    else policy.defaults.rule_max_consecutive_failures)
    return int(max_runs), parse_duration(per).total_seconds(), int(max_failures)


def effective_rule_timeout(rule: RuleConfig, policy: Any) -> float:
    value = rule.timeout if rule.timeout is not None else policy.defaults.chain_timeout
    return parse_duration(value).total_seconds()
