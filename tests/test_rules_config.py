"""rules.yaml models and loader (spec §5.4): structure, validation, templates and cross-references."""

import os
from pathlib import Path

import pytest

from assistantd.config.loader import ConfigError, ConfigLoader
from assistantd.config.rules import (
    effective_rule_limits,
    effective_rule_timeout,
    step_name,
)
from assistantd.rules.templates import TemplateError, parse_template, render_template, render_step_args

POLICY = """scripts:
  cleanup:
    path: scripts/cleanup.sh
    timeout: 30s
  longer:
    path: scripts/cleanup.sh
    timeout: 2m
systemctl:
  - {unit: nginx.service, actions: [restart, start], scope: system, sudo: true}
  - {unit: backup.service, actions: [restart], scope: user, sudo: false}
"""

FULL = """rules:
  - id: disk-cleanup
    enabled: false
    mode: confirm
    when:
      event: monitor.state_changed
      match:
        monitor_id: disk-root
        state: crit
        details: {path: /}
    limits:
      max_runs: 2
      per: 30m
      max_consecutive_failures: 4
    timeout: 5m
    steps:
      - name: notify-start
        tool: notify
        args:
          severity: warning
          channels: [telegram, desktop]
          text: "Диск {event.value}% — {definition.id}/{definition.type}"
      - name: cleanup
        tool: run_script
        args: {name: cleanup, args: ["{event.value}", "x"], timeout: 20s}
        on_error: continue
      - tool: systemctl
        args: {unit: nginx.service, action: restart, scope: system}
      - name: notify-done
        tool: notify
        args: {text: "код {steps.cleanup.exit_code}: {steps.notify-start.status}"}
"""


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def prepare(tmp_path: Path, rules_yaml: str | None, *, policy_yaml: str = POLICY, script: bool = True) -> None:
    if script:
        target = tmp_path / "scripts" / "cleanup.sh"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("#!/bin/sh\nexit 0\n")
        os.chmod(target, 0o755)
    write(tmp_path / "policy.yaml", policy_yaml)
    if rules_yaml is not None:
        write(tmp_path / "rules.yaml", rules_yaml)


def load(tmp_path: Path, rules_yaml: str, **kwargs):
    prepare(tmp_path, rules_yaml, **kwargs)
    return ConfigLoader(tmp_path).load_initial()


def failure(tmp_path: Path, rules_yaml: str, **kwargs) -> str:
    prepare(tmp_path, rules_yaml, **kwargs)
    with pytest.raises(ConfigError) as exc:
        ConfigLoader(tmp_path).load_initial()
    return " ".join(exc.value.errors)


def test_missing_rules_file_means_no_rules(tmp_path):
    prepare(tmp_path, None, policy_yaml="")
    assert ConfigLoader(tmp_path).load_initial().rules == ()
    assert load(tmp_path, "rules: []\n", policy_yaml="").rules == ()


def test_full_rule_parses_with_defaults_and_effective_limits(tmp_path):
    snapshot = load(tmp_path, FULL)
    rule = snapshot.rules[0]
    assert rule.id == "disk-cleanup" and rule.enabled is False and rule.mode == "confirm"
    assert rule.when.event == "monitor.state_changed"
    assert rule.when.match == {"monitor_id": "disk-root", "state": "crit", "details": {"path": "/"}}
    assert (rule.limits.max_runs, rule.limits.per, rule.limits.max_consecutive_failures) == (2, "30m", 4)
    assert rule.timeout == "5m"
    assert [step_name(step, index) for index, step in enumerate(rule.steps)] == [
        "notify-start", "cleanup", "step_3", "notify-done"]
    assert [step.tool for step in rule.steps] == ["notify", "run_script", "systemctl", "notify"]
    assert rule.steps[0].args.severity == "warning" and rule.steps[0].args.channels == ["telegram", "desktop"]
    assert rule.steps[1].on_error == "continue" and rule.steps[2].on_error == "stop"
    assert rule.steps[1].args.args == ["{event.value}", "x"] and rule.steps[1].args.timeout == "20s"
    policy = snapshot.policy
    assert effective_rule_limits(rule, policy) == (2.0, 1800.0, 4.0)
    assert effective_rule_timeout(rule, policy) == 300.0


def test_defaults_come_from_policy_and_modes(tmp_path):
    policy = POLICY + """defaults:
  rule_max_runs: 7
  rule_per: 15m
  rule_max_consecutive_failures: 2
  chain_timeout: 90s
"""
    rules = """rules:
  - id: simple
    when:
      event: monitor.state_changed
    steps:
      - tool: notify
        args: {text: hi}
"""
    snapshot = load(tmp_path, rules, policy_yaml=policy)
    rule = snapshot.rules[0]
    assert rule.enabled is True and rule.mode == "auto"
    assert rule.when.match == {} and rule.limits.max_runs is None and rule.timeout is None
    assert rule.steps[0].on_error == "stop" and rule.steps[0].name is None
    assert rule.steps[0].args.severity == "info" and rule.steps[0].args.channels is None
    assert effective_rule_limits(rule, snapshot.policy) == (7.0, 900.0, 2.0)
    assert effective_rule_timeout(rule, snapshot.policy) == 90.0


@pytest.mark.parametrize("text, needle", [
    ("rules: {}\n", "rules"),
    ("rules:\n  - id: one\n    type: nope\n", "type"),
    ("rules:\n  - id: X\n    when: {event: monitor.state_changed}\n    steps: [{tool: notify, args: {text: x}}]\n", "id"),
    ("rules:\n  - id: one\n    when: {event: something}\n    steps: [{tool: notify, args: {text: x}}]\n", "event"),
    ("rules:\n  - id: one\n    when: {event: monitor.state_changed, match: {bogus: 1}}\n"
     "    steps: [{tool: notify, args: {text: x}}]\n", "unknown event field"),
    ("rules:\n  - id: one\n    when: {event: monitor.state_changed, match: {summary: 2026-01-01}}\n"
     "    steps: [{tool: notify, args: {text: x}}]\n", "match values"),
    ("rules:\n  - id: one\n    when: {event: monitor.state_changed}\n    mode: nope\n"
     "    steps: [{tool: notify, args: {text: x}}]\n", "mode"),
    ("rules:\n  - id: one\n    when: {event: monitor.state_changed}\n    bogus: 1\n"
     "    steps: [{tool: notify, args: {text: x}}]\n", "bogus"),
    ("rules:\n  - id: one\n    when: {event: monitor.state_changed}\n    steps: []\n", "steps"),
    ("rules:\n  - id: one\n    when: {event: monitor.state_changed}\n    steps: [{tool: shell, args: {}}]\n", "tool"),
    ("rules:\n  - id: one\n    when: {event: monitor.state_changed}\n"
     "    steps: [{tool: notify, args: {text: x, bogus: 1}}]\n", "bogus"),
    ("rules:\n  - id: one\n    when: {event: monitor.state_changed}\n"
     "    steps: [{tool: notify, args: {severity: nope, text: x}}]\n", "severity"),
    ("rules:\n  - id: one\n    when: {event: monitor.state_changed}\n"
     "    steps: [{tool: notify, args: {text: x, channels: [desktop, desktop]}}]\n", "repeat"),
    ("rules:\n  - id: one\n    when: {event: monitor.state_changed}\n"
     "    steps: [{tool: notify, args: {text: x, channels: [email]}}]\n", "channels"),
    ("rules:\n  - id: one\n    when: {event: monitor.state_changed}\n"
     "    steps: [{tool: run_script, args: {args: []}}]\n", "name"),
    ("rules:\n  - id: one\n    when: {event: monitor.state_changed}\n"
     "    steps: [{tool: run_script, args: {name: cleanup, args: " + "[" + ",".join(["'x'"] * 33) + "]}}]\n", "args"),
    ("rules:\n  - id: one\n    when: {event: monitor.state_changed}\n"
     "    steps: [{tool: run_script, args: {name: cleanup, args: ['" + "x" * 4097 + "']}}]\n", "args"),
    ("rules:\n  - id: one\n    when: {event: monitor.state_changed}\n"
     "    steps: [{tool: systemctl, args: {unit: 'nginx.service', action: nope}}]\n", "action"),
    ("rules:\n  - id: one\n    when: {event: monitor.state_changed}\n"
     "    steps: [{tool: systemctl, args: {unit: 'nginx.service', action: restart, scope: nope}}]\n", "scope"),
    ("rules:\n  - id: one\n    when: {event: monitor.state_changed}\n"
     "    steps: [{tool: systemctl, args: {unit: 'nginx{event.value}', action: restart}}]\n", "templates are not allowed"),
])
def test_structural_errors_are_reported(tmp_path, text, needle):
    errors = failure(tmp_path, text)
    assert needle in errors, errors


def test_step_count_and_names_are_bounded(tmp_path):
    step = "      - {tool: notify, args: {text: x}}\n"
    too_many = "rules:\n  - id: one\n    when: {event: monitor.state_changed}\n    steps:\n" + "".join(
        f"      - {{name: s{i}, tool: notify, args: {{text: x}}}}\n" for i in range(21))
    assert "steps" in failure(tmp_path, too_many)
    duplicate = failure(tmp_path, "rules:\n  - id: one\n    when: {event: monitor.state_changed}\n    steps:\n"
                                   "      - {name: notify-start, tool: notify, args: {text: x}}\n"
                                   "      - {name: notify-start, tool: notify, args: {text: y}}\n")
    assert "duplicate step name 'notify-start'" in duplicate
    generated = failure(tmp_path, "rules:\n  - id: one\n    when: {event: monitor.state_changed}\n    steps:\n"
                                  "      - {name: step_2, tool: notify, args: {text: x}}\n"
                                  + step)
    assert "duplicate step name 'step_2'" in generated
    bad_name = failure(tmp_path, "rules:\n  - id: one\n    when: {event: monitor.state_changed}\n    steps:\n"
                                 "      - {name: Bad-Name, tool: notify, args: {text: x}}\n")
    assert "name" in bad_name


@pytest.mark.parametrize("limits, needle", [
    ("{max_runs: 0}", "max_runs"),
    ("{max_runs: -1}", "max_runs"),
    ("{per: 0s}", "per"),
    ("{max_consecutive_failures: 0}", "max_consecutive_failures"),
])
def test_limits_are_validated(tmp_path, limits, needle):
    text = ("rules:\n  - id: one\n    when: {event: monitor.state_changed}\n"
            f"    limits: {limits}\n    steps: [{{tool: notify, args: {{text: x}}}}]\n")
    errors = failure(tmp_path, text)
    assert needle in errors, errors


def test_rule_timeout_and_duplicates_are_validated(tmp_path):
    assert "timeout" in failure(
        tmp_path, "rules:\n  - id: one\n    when: {event: monitor.state_changed}\n    timeout: 0s\n"
                  "    steps: [{tool: notify, args: {text: x}}]\n")
    errors = failure(tmp_path, "rules:\n"
                              "  - id: one\n    when: {event: monitor.state_changed}\n"
                              "    steps: [{tool: notify, args: {text: x}}]\n"
                              "  - id: one\n    when: {event: monitor.state_changed}\n"
                              "    steps: [{tool: notify, args: {text: y}}]\n")
    assert "duplicate rule id 'one'" in errors


def test_scripts_and_systemctl_are_checked_against_policy(tmp_path):
    base = "rules:\n  - id: one\n    when: {event: monitor.state_changed}\n    steps:\n"
    unknown_script = failure(tmp_path, base +
                             "      - {tool: run_script, args: {name: missing}}\n")
    assert "unknown script 'missing'" in unknown_script
    too_long = failure(tmp_path, base +
                       "      - {tool: run_script, args: {name: cleanup, timeout: 31s}}\n")
    assert "must not exceed script timeout" in too_long
    allowed_longer = load(tmp_path / "ok", base + "      - {tool: run_script, args: {name: longer, timeout: 90s}}\n")
    assert allowed_longer.rules[0].steps[0].args.name == "longer"
    unknown_action = failure(tmp_path, base +
                             "      - {tool: systemctl, args: {unit: nginx.service, action: stop}}\n")
    assert "not allowed by policy.systemctl" in unknown_action
    wrong_scope = failure(tmp_path, base +
                          "      - {tool: systemctl, args: {unit: backup.service, action: restart, scope: system}}\n")
    assert "not allowed by policy.systemctl" in wrong_scope
    allowed = load(tmp_path / "sys", base +
                   "      - {tool: systemctl, args: {unit: backup.service, action: restart, scope: user}}\n")
    assert allowed.rules[0].steps[0].args.unit == "backup.service"


@pytest.mark.parametrize("step_yaml, needle", [
    ("{tool: notify, args: {text: '{bogus.value}'}}", "unknown template root"),
    ("{tool: notify, args: {text: '{event.bogus}'}}", "unknown event field"),
    ("{tool: notify, args: {text: '{definition.bogus}'}}", "unknown definition field"),
    ("{tool: notify, args: {text: '{steps.missing.exit_code}'}}", "not an earlier step"),
    ("{tool: notify, args: {text: '{steps.cleanup.bogus}'}}", "unknown step field"),
    ("{tool: notify, args: {text: '{{literal}}'}}", "literal braces"),
    ("{tool: notify, args: {text: '{event.value:.1f}'}}", "format specs"),
    ("{tool: notify, args: {text: '{event.value!r}'}}", "conversions"),
    ("{tool: notify, args: {text: '{event.value'}}", "invalid template"),
    ("{name: cleanup, tool: run_script, args: {name: cleanup, args: ['{steps.later.exit_code}']}}",
     "not an earlier step"),
])
def test_template_errors_have_paths(tmp_path, step_yaml, needle):
    rules = ("rules:\n  - id: one\n    when: {event: monitor.state_changed}\n    steps:\n"
             f"      - {step_yaml}\n"
             "      - {name: later, tool: notify, args: {text: x}}\n")
    errors = failure(tmp_path, rules)
    assert needle in errors, errors
    assert "rules.0.steps." in errors


def test_config_hash_covers_rules_and_reload_keeps_known_good(tmp_path):
    first_yaml = "rules:\n  - id: ma\n    when: {event: monitor.state_changed}\n    steps: [{tool: notify, args: {text: a}}]\n"
    second_yaml = "rules:\n  - id: mb\n    when: {event: monitor.state_changed}\n    steps: [{tool: notify, args: {text: b}}]\n"
    prepare(tmp_path, first_yaml)
    loader = ConfigLoader(tmp_path)
    first = loader.load_initial()
    write(tmp_path / "rules.yaml", second_yaml)
    second = loader.reload()
    assert second.config_hash != first.config_hash
    assert [rule.id for rule in second.rules] == ["mb"]
    write(tmp_path / "rules.yaml", "rules:\n  - id: broken\n    when: {event: nope}\n    steps: []\n")
    with pytest.raises(ConfigError):
        loader.reload()
    assert loader.snapshot == second


@pytest.mark.parametrize("defaults, needle", [
    ("  rule_max_runs: 0\n", "rule_max_runs"),
    ("  rule_per: 0s\n", "rule_per"),
    ("  rule_max_consecutive_failures: 0\n", "rule_max_consecutive_failures"),
    ("  chain_timeout: 0s\n", "chain_timeout"),
    ("  systemctl_timeout: 0s\n", "systemctl_timeout"),
    ("  step_max_output_bytes: 0\n", "step_max_output_bytes"),
    ("  confirmation_timeout: 0s\n", "confirmation_timeout"),
    ("  rule_per: 999999999d\n", "rule_per"),
    ("  confirmation_timeout: 999999999d\n", "confirmation_timeout"),
    ("  chain_timeout: 999999999d\n", "chain_timeout"),
    ("  monitor_interval: 999999999d\n", "monitor_interval"),
    ("  monitor_repeat_every: 999999999d\n", "monitor_repeat_every"),
])
def test_policy_rule_defaults_are_validated(tmp_path, defaults, needle):
    errors = failure(tmp_path, "rules: []\n", policy_yaml=POLICY + "defaults:\n" + defaults)
    assert needle in errors, errors


# --- templates and matcher --------------------------------------------------


def test_templates_render_event_definition_and_previous_steps():
    assert [field.root for field in parse_template("x {event.value} {definition.id}")] == ["event", "definition"]
    steps = {"cleanup": {"status": "succeeded", "exit_code": 0}}
    rendered = render_template(
        "{definition.type}:{definition.id} {event.value} {steps.cleanup.exit_code}",
        event={"value": 96.5}, definition={"id": "disk-cleanup", "type": "rule"}, steps=steps)
    assert rendered == "rule:disk-cleanup 96.5 0"


def test_hyphenated_step_names_work_in_templates(tmp_path):
    rules = """rules:
  - id: one
    when: {event: monitor.state_changed}
    steps:
      - name: notify-start
        tool: notify
        args: {text: "v={event.value}"}
      - name: done
        tool: notify
        args: {text: "s={steps.notify-start.status}"}
"""
    snapshot = load(tmp_path, rules)
    assert [step.name for step in snapshot.rules[0].steps] == ["notify-start", "done"]
    assert parse_template("s={steps.notify-start.status}")[0].name == "notify-start"
    assert render_template("s={steps.notify-start.status}", event={}, definition={},
                           steps={"notify-start": {"status": "succeeded"}}) == "s=succeeded"


def test_template_dict_event_fields_render_as_deterministic_json():
    rendered = render_template(
        "{event.details}", event={"details": {"path": "/", "b": [1, 2]}},
        definition={"id": "x", "type": "rule"}, steps={})
    assert rendered == '{"b":[1,2],"path":"/"}'
    joined = render_template(
        "{steps.cleanup.status} {event.details}",
        event={"details": {"path": "/"}}, definition={},
        steps={"cleanup": {"status": "succeeded"}})
    assert joined == 'succeeded {"path":"/"}'


def test_rule_fingerprint_ignores_enabled_but_tracks_behavior():
    from assistantd.config.rules import RulesDocument, rule_fingerprint
    base = {"id": "one", "when": {"event": "monitor.state_changed"},
            "steps": [{"tool": "notify", "args": {"text": "x"}}]}
    plain = RulesDocument.model_validate({"rules": [base]}).rules[0]
    disabled = RulesDocument.model_validate({"rules": [{**base, "enabled": False}]}).rules[0]
    assert rule_fingerprint(plain) == rule_fingerprint(disabled)
    changed_step = RulesDocument.model_validate({"rules": [{**base, "steps": [
        {"tool": "notify", "args": {"text": "y"}}]}]}).rules[0]
    assert rule_fingerprint(plain) != rule_fingerprint(changed_step)
    changed_mode = RulesDocument.model_validate({"rules": [{**base, "mode": "dry_run"}]}).rules[0]
    assert rule_fingerprint(plain) != rule_fingerprint(changed_mode)


def test_template_missing_value_is_a_runtime_error():
    with pytest.raises(TemplateError, match="missing template value"):
        render_template("{event.value}", event={}, definition={"id": "x", "type": "rule"}, steps={})
    with pytest.raises(TemplateError, match="missing template value"):
        render_template("{steps.cleanup.exit_code}", event={}, definition={}, steps={})
    with pytest.raises(TemplateError, match="missing template value"):
        render_template("{event.summary}", event={}, definition={}, steps={})


def test_render_step_args_shapes_and_arg_length():
    from assistantd.config.rules import RulesDocument
    rule = RulesDocument.model_validate({"rules": [{
        "id": "one", "when": {"event": "monitor.state_changed"},
        "steps": [
            {"tool": "notify", "args": {"text": "v {event.value}"}},
            {"tool": "run_script", "args": {"name": "cleanup", "args": ["{event.value}"]}},
            {"tool": "systemctl", "args": {"unit": "nginx.service", "action": "restart"}},
        ]}]}).rules[0]
    context = {"event": {"value": 5}, "definition": {"id": "one", "type": "rule"}, "steps": {}}
    assert render_step_args(rule.steps[0], **context) == {"text": "v 5", "severity": "info", "channels": None}
    assert render_step_args(rule.steps[1], **context) == {"name": "cleanup", "args": ["5"], "timeout": None}
    assert render_step_args(rule.steps[2], **context) == {
        "unit": "nginx.service", "action": "restart", "scope": "system"}
    huge = RulesDocument.model_validate({"rules": [{
        "id": "one", "when": {"event": "monitor.state_changed"},
        "steps": [{"tool": "run_script", "args": {"name": "cleanup", "args": ["{event.value}"]}}]}]}).rules[0]
    with pytest.raises(TemplateError, match="4096"):
        render_step_args(huge.steps[0], event={"value": "x" * 4097},
                         definition={"id": "one", "type": "rule"}, steps={})


def test_matcher_uses_exact_json_equality():
    from assistantd.config.rules import RulesDocument
    from assistantd.rules.matcher import json_equal, rule_matches

    def rule(match):
        return RulesDocument.model_validate({"rules": [{
            "id": "one", "when": {"event": "monitor.state_changed", "match": match},
            "steps": [{"tool": "notify", "args": {"text": "x"}}]}]}).rules[0]

    assert json_equal(1, 1.0) and json_equal(True, True)
    assert not json_equal(True, 1) and not json_equal([1], [True])
    assert json_equal({"a": [1, {"b": None}]}, {"a": [1, {"b": None}]})
    assert not json_equal(1, "1")
    event = {"monitor_id": "disk-root", "state": "crit", "value": 95.0,
             "details": {"path": "/", "units": ["a", "b"]}, "ts": "2026-12-24T12:00:00.000Z"}
    assert rule_matches(rule({}), "monitor.state_changed", event)
    assert rule_matches(rule({"monitor_id": "disk-root", "state": "crit"}), "monitor.state_changed", event)
    assert rule_matches(rule({"value": 95}), "monitor.state_changed", event)
    assert rule_matches(rule({"details": {"path": "/", "units": ["a", "b"]}}), "monitor.state_changed", event)
    assert not rule_matches(rule({"details": {"path": "/etc"}}), "monitor.state_changed", event)
    assert not rule_matches(rule({"value": True}), "monitor.state_changed", {"value": 1})
    assert not rule_matches(rule({"monitor_id": "disk-root"}), "monitor.state_changed", {"state": "crit"})
    assert not rule_matches(rule({}), "other.event", event)
