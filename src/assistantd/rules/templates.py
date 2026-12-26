"""Rule templates (spec §5.4): strict roots and field names validated at load time, rendered per step."""

from __future__ import annotations

import json
import string
from dataclasses import dataclass
from typing import Any

from ..config.rules import EVENT_FIELDS, STEP_FIELDS, RuleConfig, RuleStep, step_name

# Job chains (spec §5.5) see a different event: the job, its trigger and the scheduled moment.
JOB_EVENT_FIELDS = ("job_id", "trigger", "scheduled_for")


class TemplateError(ValueError):
    """A template is malformed, names something unknown, or lacks a value at run time."""


@dataclass(frozen=True)
class TemplateField:
    root: str
    name: str | None
    field: str


def parse_template(text: str, *, event_fields: tuple[str, ...] = EVENT_FIELDS) -> list[TemplateField]:
    """Parse `{root...}` references; only the roots event/definition/steps are allowed."""
    formatter = string.Formatter()
    fields: list[TemplateField] = []
    try:
        parsed = list(formatter.parse(text))
    except ValueError as exc:
        raise TemplateError(f"invalid template: {exc}") from None
    for literal, field_name, format_spec, conversion in parsed:
        if "{" in literal or "}" in literal:
            raise TemplateError("literal braces are not allowed in templates")
        if field_name is None:
            continue
        if conversion is not None or format_spec:
            raise TemplateError("conversions and format specs are not allowed in templates")
        parts = field_name.split(".")
        root = parts[0]
        if root == "event":
            if len(parts) != 2 or parts[1] not in event_fields:
                raise TemplateError(f"unknown event field in template: {field_name}")
            fields.append(TemplateField("event", None, parts[1]))
        elif root == "definition":
            if len(parts) != 2 or parts[1] not in ("id", "type"):
                raise TemplateError(f"unknown definition field in template: {field_name}")
            fields.append(TemplateField("definition", None, parts[1]))
        elif root == "steps":
            if len(parts) != 3 or not parts[1] or parts[2] not in STEP_FIELDS:
                raise TemplateError(f"unknown step field in template: {field_name}")
            fields.append(TemplateField("steps", parts[1], parts[2]))
        else:
            raise TemplateError(f"unknown template root: {root}")
    return fields


def validate_template(
    text: str, *, previous_steps: set[str], event_fields: tuple[str, ...] = EVENT_FIELDS,
) -> None:
    for item in parse_template(text, event_fields=event_fields):
        if item.root == "steps" and item.name not in previous_steps:
            raise TemplateError(f"step '{item.name}' is not an earlier step")


def steps_template_errors(
    steps: Any, *, event_fields: tuple[str, ...] = EVENT_FIELDS,
) -> list[tuple[str, str]]:
    """All template errors of a step chain as (field path under the chain, message)."""
    errors: list[tuple[str, str]] = []
    previous: set[str] = set()
    for index, step in enumerate(steps):
        name = step_name(step, index)
        if step.tool == "notify":
            try:
                validate_template(step.args.text, previous_steps=previous, event_fields=event_fields)
            except TemplateError as exc:
                errors.append((f"steps.{index}.args.text", str(exc)))
        elif step.tool == "run_script":
            for arg_index, argument in enumerate(step.args.args):
                try:
                    validate_template(argument, previous_steps=previous, event_fields=event_fields)
                except TemplateError as exc:
                    errors.append((f"steps.{index}.args.args.{arg_index}", str(exc)))
        previous.add(name)
    return errors


def rule_template_errors(rule: RuleConfig) -> list[tuple[str, str]]:
    """All template errors of a rule as (field path under the rule, message)."""
    return steps_template_errors(rule.steps)


def job_template_errors(job: Any) -> list[tuple[str, str]]:
    """All template errors of a job (its event fields are the job's, spec §5.5)."""
    return steps_template_errors(job.steps, event_fields=JOB_EVENT_FIELDS)


class _Lookup(dict):
    def __missing__(self, key: str) -> Any:
        raise TemplateError(f"missing template value: {key}")


class _Fields:
    """Attribute access over a JSON object for `{root.name.field}` templates."""

    def __init__(self, values: dict[str, Any]) -> None:
        self._values = values

    def __getattr__(self, name: str) -> Any:
        if name not in self._values:
            raise TemplateError(f"missing template value: {name}")
        value = self._values[name]
        return _Fields(value) if isinstance(value, dict) else value

    def __str__(self) -> str:
        return json.dumps(self._values, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    def __format__(self, format_spec: str) -> str:
        if format_spec:
            raise TemplateError("format specs are not allowed in templates")
        return str(self)


def render_template(
    text: str, *, event: dict[str, Any], definition: dict[str, Any], steps: dict[str, dict[str, Any]],
    event_fields: tuple[str, ...] = EVENT_FIELDS,
) -> str:
    parse_template(text, event_fields=event_fields)   # never render an unvalidated format string
    context = _Lookup(event=_Fields(event), definition=_Fields(definition), steps=_Fields(steps))
    try:
        return text.format_map(context)
    except TemplateError:
        raise
    except (KeyError, IndexError, AttributeError, ValueError, TypeError) as exc:
        raise TemplateError(f"missing template value: {exc}") from None


def raw_step_args(step: RuleStep) -> dict[str, Any]:
    """The configured args without rendering (used when a dry-run template cannot be rendered)."""
    if step.tool == "notify":
        return {
            "text": step.args.text,
            "severity": step.args.severity,
            "channels": list(step.args.channels) if step.args.channels is not None else None,
        }
    if step.tool == "run_script":
        return {"name": step.args.name, "args": list(step.args.args), "timeout": step.args.timeout}
    return {"unit": step.args.unit, "action": step.args.action, "scope": step.args.scope}


def render_step_args(
    step: RuleStep, *, event: dict[str, Any], definition: dict[str, Any], steps: dict[str, dict[str, Any]],
    event_fields: tuple[str, ...] = EVENT_FIELDS,
) -> dict[str, Any]:
    if step.tool == "notify":
        return {
            "text": render_template(step.args.text, event=event, definition=definition, steps=steps,
                                   event_fields=event_fields),
            "severity": step.args.severity,
            "channels": list(step.args.channels) if step.args.channels is not None else None,
        }
    if step.tool == "run_script":
        args = [render_template(arg, event=event, definition=definition, steps=steps,
                                event_fields=event_fields)
                for arg in step.args.args]
        for arg in args:
            if len(arg) > 4096:
                raise TemplateError("rendered argument is longer than 4096 characters")
        return {"name": step.args.name, "args": args, "timeout": step.args.timeout}
    return {"unit": step.args.unit, "action": step.args.action, "scope": step.args.scope}
