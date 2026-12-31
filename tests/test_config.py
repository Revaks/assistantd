import dataclasses
import os
from datetime import datetime, timezone

import pytest

from assistantd.config import loader as loader_module
from assistantd.config.loader import ConfigError, ConfigLoader, ConfigSnapshot

T0 = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
SECRET = "SUPER-SECRET-VALUE-0123456789"
API_TOKEN = "t" * 48


def write(path, text, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    os.chmod(path, mode)


def failure(tmp_path):
    with pytest.raises(ConfigError) as exc:
        ConfigLoader(tmp_path).load_initial()
    return exc.value


@pytest.mark.parametrize("field", ["events_days", "runs_days", "audit_days", "outbox_sent_days",
                                    "processed_messages_days"])
def test_a_negative_retention_is_refused(tmp_path, field):
    write(tmp_path / "policy.yaml", f"retention:\n  {field}: -1\n")
    err = failure(tmp_path)
    assert any(line.startswith(f"retention.{field}:") for line in err.errors), err.errors


# --- tests from the plan ---------------------------------------------------


def test_missing_policy_uses_defaults(tmp_path):
    snap = ConfigLoader(tmp_path).load_initial()
    assert snap.policy.network.http.enabled is False
    assert snap.policy.desktop.enabled is True
    assert len(snap.config_hash) == 64 and snap.api_token is None


def test_unknown_field_rejected(tmp_path):
    write(tmp_path / "policy.yaml", "desktop:\n  bogus: 1\n")
    with pytest.raises(ConfigError) as exc:
        ConfigLoader(tmp_path).load_initial()
    assert "desktop" in " ".join(exc.value.errors)


def test_http_enabled_requires_valid_token_file(tmp_path):
    write(tmp_path / "policy.yaml", "network:\n  http:\n    enabled: true\n")
    with pytest.raises(ConfigError):
        ConfigLoader(tmp_path).load_initial()
    tok = "t" * 48
    write(tmp_path / "secrets/api_token", tok + "\n", 0o644)
    with pytest.raises(ConfigError):
        ConfigLoader(tmp_path).load_initial()
    os.chmod(tmp_path / "secrets/api_token", 0o600)
    snap = ConfigLoader(tmp_path).load_initial()
    assert snap.api_token == tok


def test_script_path_escape_and_non_executable_rejected(tmp_path):
    write(tmp_path / "scripts/ok.sh", "#!/bin/sh\n", 0o755)
    write(tmp_path / "policy.yaml", "scripts:\n  ok:\n    path: scripts/ok.sh\n")
    assert "ok" in ConfigLoader(tmp_path).load_initial().policy.scripts
    write(tmp_path / "policy.yaml", "scripts:\n  bad:\n    path: ../evil.sh\n")
    with pytest.raises(ConfigError):
        ConfigLoader(tmp_path).load_initial()
    write(tmp_path / "scripts/noexec.sh", "#!/bin/sh\n", 0o644)
    write(tmp_path / "policy.yaml", "scripts:\n  bad:\n    path: scripts/noexec.sh\n")
    with pytest.raises(ConfigError):
        ConfigLoader(tmp_path).load_initial()


def test_reload_invalid_keeps_snapshot_and_valid_updates(tmp_path):
    loader = ConfigLoader(tmp_path)
    first = loader.load_initial()
    write(tmp_path / "policy.yaml", "desktop:\n  bogus: 1\n")
    with pytest.raises(ConfigError):
        loader.reload()
    assert loader.snapshot == first
    write(tmp_path / "policy.yaml", "desktop:\n  enabled: false\n")
    second = loader.reload()
    assert second.policy.desktop.enabled is False and second.config_hash != first.config_hash


def test_config_error_does_not_include_api_token(tmp_path):
    tok = "Z" * 40
    write(tmp_path / "secrets/api_token", tok + "\n", 0o644)
    write(tmp_path / "policy.yaml", "network:\n  http:\n    enabled: true\n")
    with pytest.raises(ConfigError) as exc:
        ConfigLoader(tmp_path).load_initial()
    assert tok not in " ".join(exc.value.errors)


def test_http_enabled_requires_nonempty_cidrs(tmp_path):
    write(tmp_path / "secrets/api_token", "t" * 48, 0o600)
    write(tmp_path / "policy.yaml", "network:\n  http:\n    enabled: true\n    allowed_cidrs: []\n")
    with pytest.raises(ConfigError):
        ConfigLoader(tmp_path).load_initial()


# --- defaults (spec §5.2) --------------------------------------------------


def test_defaults_follow_spec_section_5_2(tmp_path):
    policy = ConfigLoader(tmp_path).load_initial().policy
    assert policy.telegram is None
    assert policy.desktop.enabled is True
    assert policy.network.tailscale.bin == "tailscale"
    http = policy.network.http
    assert (http.enabled, http.bind, http.port) == (False, "127.0.0.1", 8787)
    assert http.allowed_cidrs == ["127.0.0.1/32", "100.64.0.0/10", "192.168.0.0/16"]
    assert http.token_file == "secrets/api_token"
    assert policy.scripts == {} and policy.systemctl == []
    assert policy.defaults.model_dump() == {
        "run_script_timeout": "120s", "systemctl_timeout": "30s", "chain_timeout": "10m",
        "step_max_output_bytes": 65536, "monitor_max_consecutive_errors": 3,
        "monitor_repeat_every": "6h", "monitor_interval": "60s", "monitor_timeout": "5s",
        "rule_max_runs": 5, "rule_per": "1h", "rule_max_consecutive_failures": 3,
        "confirmation_timeout": "10m", "job_misfire_grace": "2m", "job_max_catch_up": 10,
        "dry_run": False, "llm_confirm_mutating": True,
    }
    assert policy.retention.model_dump() == {
        "events_days": 30, "runs_days": 90, "audit_days": 180,
        "outbox_sent_days": 7, "processed_messages_days": 7,
    }
    assert policy.llm.model_dump() == {
        "enabled": False, "base_url": "http://127.0.0.1:11434", "model": "qwen2.5:7b-instruct",
        "timeout": "30s", "think": None, "num_ctx": None, "num_predict": None,
        "max_tool_calls_per_request": 8, "confirm_mutating": True,
    }


def test_spec_example_document_loads(tmp_path):
    write(tmp_path / "scripts/cleanup_tmp.sh", "#!/bin/sh\n", 0o755)
    write(tmp_path / "policy.yaml", """\
telegram:
  allowed_user_ids: [100000001]
desktop:
  enabled: true
network:
  http:
    enabled: false
    bind: 127.0.0.1
    port: 8787
    allowed_cidrs: ["127.0.0.1/32", "100.64.0.0/10", "192.168.0.0/16"]
    token_file: secrets/api_token
  tailscale:
    bin: tailscale
scripts:
  cleanup_tmp:
    path: scripts/cleanup_tmp.sh
    timeout: 120s
    sandbox:
      read_write_paths: ["/tmp", "/var/tmp"]
      memory_max: 256M
      cpu_quota: "50%"
systemctl:
  - {unit: nginx.service, actions: [restart, start], scope: system, sudo: true}
  - {unit: tailscaled.service, actions: [restart, start], scope: system, sudo: true}
  - {unit: backup.service, actions: [restart], scope: user, sudo: false}
defaults:
  run_script_timeout: 120s
  systemctl_timeout: 30s
  chain_timeout: 10m
  step_max_output_bytes: 65536
  monitor_max_consecutive_errors: 3
  monitor_repeat_every: 6h
  monitor_interval: 60s
  monitor_timeout: 5s
  rule_max_runs: 5
  rule_per: 1h
  rule_max_consecutive_failures: 3
  confirmation_timeout: 10m
  job_misfire_grace: 2m
  job_max_catch_up: 10
  dry_run: false
  llm_confirm_mutating: true
retention:
  events_days: 30
  runs_days: 90
  audit_days: 180
  outbox_sent_days: 7
  processed_messages_days: 7
llm:
  enabled: false
  base_url: http://127.0.0.1:11434
  model: qwen2.5:7b-instruct
  timeout: 30s
  max_tool_calls_per_request: 8
  confirm_mutating: true
""")
    snap = ConfigLoader(tmp_path).load_initial()
    policy = snap.policy
    assert policy.telegram.allowed_user_ids == [100000001]
    script = policy.scripts["cleanup_tmp"]
    assert (script.path, script.timeout) == ("scripts/cleanup_tmp.sh", "120s")
    assert script.sandbox.read_write_paths == ["/tmp", "/var/tmp"]
    assert (script.sandbox.memory_max, script.sandbox.cpu_quota) == ("256M", "50%")
    assert [(r.unit, r.actions, r.scope, r.sudo) for r in policy.systemctl] == [
        ("nginx.service", ["restart", "start"], "system", True),
        ("tailscaled.service", ["restart", "start"], "system", True),
        ("backup.service", ["restart"], "user", False),
    ]
    assert snap.api_token is None and snap.telegram_token is None


# --- structure of the document ---------------------------------------------


@pytest.mark.parametrize("yaml_text, where", [
    ("bogus: 1\n", ""),
    ("desktop:\n  bogus: 1\n", "desktop"),
    ("telegram:\n  allowed_user_ids: [1]\n  bogus: 1\n", "telegram"),
    ("network:\n  tailscale:\n    bogus: 1\n", "network.tailscale"),
    ("network:\n  http:\n    bogus: 1\n", "network.http"),
    ("scripts:\n  ok:\n    path: scripts/ok.sh\n    bogus: 1\n", "scripts.ok"),
    ("scripts:\n  ok:\n    path: scripts/ok.sh\n    sandbox:\n      bogus: 1\n", "scripts.ok.sandbox"),
    ("systemctl:\n  - unit: a.service\n    actions: [start]\n    bogus: 1\n", "systemctl.0"),
    ("defaults:\n  bogus: 1\n", "defaults"),
    ("retention:\n  bogus: 1\n", "retention"),
    ("llm:\n  bogus: 1\n", "llm"),
])
def test_unknown_fields_are_rejected_at_every_level(tmp_path, yaml_text, where):
    write(tmp_path / "scripts/ok.sh", "#!/bin/sh\n", 0o755)
    write(tmp_path / "policy.yaml", yaml_text)
    assert where in " ".join(failure(tmp_path).errors)


@pytest.mark.parametrize("yaml_text", [f"- {SECRET}\n", f"{SECRET}\n", "42\n"])
def test_policy_document_must_be_a_mapping_and_errors_never_echo_it(tmp_path, yaml_text):
    write(tmp_path / "policy.yaml", yaml_text)
    err = failure(tmp_path)
    assert isinstance(err.errors, list) and err.errors
    assert "policy.yaml" in str(err)
    assert SECRET not in str(err)


def test_empty_policy_file_means_defaults(tmp_path):
    write(tmp_path / "policy.yaml", "# nothing configured yet\n")
    policy = ConfigLoader(tmp_path).load_initial().policy
    assert policy.desktop.enabled is True and policy.telegram is None


def test_yaml_syntax_error_reports_position_but_not_contents(tmp_path):
    write(tmp_path / "policy.yaml", f"desktop:\n  enabled: true\ntelegram_token: '{SECRET}\n")
    err = failure(tmp_path)
    assert "policy.yaml:3:" in str(err)
    assert SECRET not in str(err)


def test_duplicate_yaml_keys_are_rejected(tmp_path):
    write(tmp_path / "policy.yaml", "desktop:\n  enabled: true\ndesktop:\n  enabled: false\n")
    assert "policy.yaml:3:" in str(failure(tmp_path))
    write(tmp_path / "policy.yaml", "telegram:\n  allowed_user_ids: [1]\n  allowed_user_ids: [2]\n")
    assert "policy.yaml:3:" in str(failure(tmp_path))


def test_duplicate_yaml_key_error_does_not_echo_the_file(tmp_path):
    write(tmp_path / "policy.yaml", f"telegram:\n  allowed_user_ids: [1]\n  allowed_user_ids: '{SECRET}'\n")
    assert SECRET not in str(failure(tmp_path))


def test_yaml_anchors_and_merge_keys_are_allowed(tmp_path):
    write(tmp_path / "scripts/ok.sh", "#!/bin/sh\n", 0o755)
    write(tmp_path / "policy.yaml", (
        "scripts:\n"
        "  ok: &base\n"
        "    path: scripts/ok.sh\n"
        "    timeout: 5m\n"
        "  ok2:\n"
        "    <<: *base\n"
    ))
    scripts = ConfigLoader(tmp_path).load_initial().policy.scripts
    assert (scripts["ok2"].path, scripts["ok2"].timeout) == ("scripts/ok.sh", "5m")


# --- field validation ------------------------------------------------------


@pytest.mark.parametrize("yaml_text, field", [
    ("defaults:\n  monitor_interval: 60x\n", "defaults.monitor_interval"),
    ("defaults:\n  chain_timeout: -5m\n", "defaults.chain_timeout"),
    ("defaults:\n  job_misfire_grace: ''\n", "defaults.job_misfire_grace"),
    ("llm:\n  timeout: 1.5h\n", "llm.timeout"),
    ("scripts:\n  ok:\n    path: scripts/ok.sh\n    timeout: soon\n", "scripts.ok.timeout"),
])
def test_duration_fields_are_validated(tmp_path, yaml_text, field):
    write(tmp_path / "scripts/ok.sh", "#!/bin/sh\n", 0o755)
    write(tmp_path / "policy.yaml", yaml_text)
    assert field in " ".join(failure(tmp_path).errors)


@pytest.mark.parametrize("yaml_text, field", [
    ("network:\n  http:\n    allowed_cidrs: ['999.0.0.1/8']\n", "network.http.allowed_cidrs"),
    ("network:\n  http:\n    allowed_cidrs: ['10.0.0.0/33']\n", "network.http.allowed_cidrs"),
    ("network:\n  http:\n    allowed_cidrs: ['localhost']\n", "network.http.allowed_cidrs"),
    ("network:\n  http:\n    allowed_cidrs: [42]\n", "network.http.allowed_cidrs"),
    ("network:\n  http:\n    port: 0\n", "network.http.port"),
    ("network:\n  http:\n    port: 65536\n", "network.http.port"),
    ("network:\n  http:\n    port: 8787.5\n", "network.http.port"),
])
def test_http_cidr_and_port_are_validated(tmp_path, yaml_text, field):
    write(tmp_path / "policy.yaml", yaml_text)
    assert field in " ".join(failure(tmp_path).errors)


def test_cidr_with_host_bits_is_normalized_and_ipv6_is_accepted(tmp_path):
    write(tmp_path / "policy.yaml",
          "network:\n  http:\n    allowed_cidrs: ['10.0.0.1/8', 'fd7a:115c:a1e0::1/48']\n")
    cidrs = ConfigLoader(tmp_path).load_initial().policy.network.http.allowed_cidrs
    assert cidrs == ["10.0.0.0/8", "fd7a:115c:a1e0::/48"]


def test_telegram_section_requires_allowed_user_ids(tmp_path):
    write(tmp_path / "policy.yaml", "telegram:\n  allowed_user_ids: []\n")
    assert "telegram.allowed_user_ids" in " ".join(failure(tmp_path).errors)
    write(tmp_path / "policy.yaml", "telegram: {}\n")
    assert "telegram.allowed_user_ids" in " ".join(failure(tmp_path).errors)
    write(tmp_path / "policy.yaml", "telegram:\n  allowed_user_ids: ['abc']\n")
    assert "telegram.allowed_user_ids" in " ".join(failure(tmp_path).errors)


@pytest.mark.parametrize("rule, field", [
    ("    actions: []\n", "systemctl.0.actions"),
    ("    actions: [reload]\n", "systemctl.0.actions"),
    ("    actions: start\n", "systemctl.0.actions"),
    ("    scope: global\n", "systemctl.0.scope"),
])
def test_systemctl_rule_fields_are_validated(rule, field, tmp_path):
    write(tmp_path / "policy.yaml", f"systemctl:\n  - unit: a.service\n{rule}")
    assert field in " ".join(failure(tmp_path).errors)


def test_systemctl_rejects_duplicate_unit_within_scope(tmp_path):
    write(tmp_path / "policy.yaml", (
        "systemctl:\n"
        "  - {unit: a.service, actions: [restart], scope: system}\n"
        "  - {unit: a.service, actions: [start], scope: system}\n"
    ))
    assert "systemctl.1" in " ".join(failure(tmp_path).errors)
    write(tmp_path / "policy.yaml", (
        "systemctl:\n"
        "  - {unit: a.service, actions: [restart], scope: system}\n"
        "  - {unit: a.service, actions: [start], scope: user}\n"
    ))
    assert len(ConfigLoader(tmp_path).load_initial().policy.systemctl) == 2


def test_script_name_must_be_a_valid_id(tmp_path):
    write(tmp_path / "scripts/ok.sh", "#!/bin/sh\n", 0o755)
    for name in ("Bad", "1abc", "a", "has space"):
        write(tmp_path / "policy.yaml", f"scripts:\n  '{name}':\n    path: scripts/ok.sh\n")
        assert "scripts" in " ".join(failure(tmp_path).errors), name


def test_script_path_must_be_relative_and_present(tmp_path):
    write(tmp_path / "scripts/ok.sh", "#!/bin/sh\n", 0o755)
    write(tmp_path / "policy.yaml", f"scripts:\n  ok:\n    path: {tmp_path}/scripts/ok.sh\n")
    assert "scripts.ok.path" in " ".join(failure(tmp_path).errors)
    write(tmp_path / "policy.yaml", "scripts:\n  ok:\n    path: scripts/missing.sh\n")
    assert "scripts.ok.path" in " ".join(failure(tmp_path).errors)
    write(tmp_path / "policy.yaml", "scripts:\n  ok:\n    path: scripts\n")
    assert "scripts.ok.path" in " ".join(failure(tmp_path).errors)


def test_script_symlink_escaping_config_dir_is_rejected(tmp_path):
    outside = tmp_path / "outside.sh"
    write(outside, "#!/bin/sh\n", 0o755)
    config = tmp_path / "config"
    write(config / "policy.yaml", "scripts:\n  ok:\n    path: scripts/ok.sh\n")
    (config / "scripts").mkdir()
    (config / "scripts" / "ok.sh").symlink_to(outside)
    assert "scripts.ok.path" in " ".join(failure(config).errors)


# --- tokens ----------------------------------------------------------------


def test_token_file_must_be_relative_and_inside_config_dir_even_when_http_is_off(tmp_path):
    for value in ("../api_token", "/etc/api_token", "secrets/../../api_token"):
        write(tmp_path / "policy.yaml", f"network:\n  http:\n    token_file: {value}\n")
        assert "network.http.token_file" in " ".join(failure(tmp_path).errors), value


def test_custom_token_file_is_used_when_enabled(tmp_path):
    write(tmp_path / "secrets/lan.token", API_TOKEN + "\n", 0o600)
    write(tmp_path / "policy.yaml", "network:\n  http:\n    enabled: true\n    token_file: secrets/lan.token\n")
    assert ConfigLoader(tmp_path).load_initial().api_token == API_TOKEN


def test_enabled_http_rejects_short_token_without_echoing_it(tmp_path):
    tok = "short-token-0123456789"  # 21 bytes, below the 32-byte minimum
    write(tmp_path / "secrets/api_token", tok + "\n", 0o600)
    write(tmp_path / "policy.yaml", "network:\n  http:\n    enabled: true\n")
    err = failure(tmp_path)
    assert "network.http.token_file" in " ".join(err.errors)
    assert tok not in str(err)


def test_disabled_http_does_not_read_or_require_the_token_file(tmp_path):
    write(tmp_path / "secrets/api_token", "anything\n", 0o644)
    snap = ConfigLoader(tmp_path).load_initial()
    assert snap.api_token is None


def test_telegram_token_is_loaded_from_secret_file(tmp_path):
    write(tmp_path / "policy.yaml", "telegram:\n  allowed_user_ids: [1]\n")
    loader = ConfigLoader(tmp_path)
    assert loader.load_initial().telegram_token is None
    write(tmp_path / "secrets/telegram_token", SECRET + "\n", 0o600)
    assert loader.reload().telegram_token == SECRET


def test_telegram_token_with_unsafe_permissions_is_rejected_without_echo(tmp_path):
    write(tmp_path / "secrets/telegram_token", SECRET + "\n", 0o644)
    err = failure(tmp_path)
    assert "secrets/telegram_token" in " ".join(err.errors)
    assert SECRET not in str(err)


def test_empty_telegram_token_is_rejected(tmp_path):
    write(tmp_path / "secrets/telegram_token", " \n", 0o600)
    assert "secrets/telegram_token" in " ".join(failure(tmp_path).errors)


def test_token_put_in_yaml_is_rejected_without_echo(tmp_path):
    write(tmp_path / "policy.yaml", f"network:\n  http:\n    api_token: '{SECRET}'\n")
    assert SECRET not in str(failure(tmp_path))


def test_snapshot_repr_does_not_expose_tokens(tmp_path):
    write(tmp_path / "secrets/api_token", API_TOKEN + "\n", 0o600)
    write(tmp_path / "secrets/telegram_token", SECRET + "\n", 0o600)
    write(tmp_path / "policy.yaml",
          "telegram:\n  allowed_user_ids: [1]\nnetwork:\n  http:\n    enabled: true\n")
    snap = ConfigLoader(tmp_path).load_initial()
    assert snap.api_token == API_TOKEN and snap.telegram_token == SECRET
    assert API_TOKEN not in repr(snap) and SECRET not in repr(snap)
    assert API_TOKEN not in str(snap) and SECRET not in str(snap)
    assert dataclasses.is_dataclass(snap)
    with pytest.raises(dataclasses.FrozenInstanceError):
        snap.policy = None


# --- loader lifecycle ------------------------------------------------------


def test_snapshot_is_unavailable_before_load(tmp_path):
    with pytest.raises(RuntimeError):
        ConfigLoader(tmp_path).snapshot


def test_missing_config_dir_uses_defaults(tmp_path):
    assert ConfigLoader(tmp_path / "missing").load_initial().policy.desktop.enabled is True


def test_models_are_frozen_and_hash_is_content_derived(tmp_path):
    loader = ConfigLoader(tmp_path, clock=lambda: T0)
    first = loader.load_initial()
    assert first.loaded_at == T0 and first.config_dir == tmp_path
    assert isinstance(first, ConfigSnapshot)
    with pytest.raises(Exception):
        first.policy.desktop.enabled = False
    assert loader.reload().config_hash == first.config_hash
    write(tmp_path / "policy.yaml", "desktop:\n  enabled: false\n")
    second = loader.reload()
    assert second.config_hash != first.config_hash
    assert loader.snapshot is second
    (tmp_path / "policy.yaml").unlink()
    assert loader.reload().config_hash == first.config_hash


def test_errors_are_reported_together_not_one_at_a_time(tmp_path):
    write(tmp_path / "policy.yaml", "network:\n  http:\n    enabled: true\n    allowed_cidrs: []\n"
                                   "systemctl:\n  - {unit: a.service, actions: [start]}\n"
                                   "  - {unit: a.service, actions: [stop]}\n")
    errors = failure(tmp_path).errors
    assert any(e.startswith("network.http.allowed_cidrs") for e in errors)
    assert any(e.startswith("network.http.token_file") for e in errors)
    assert any(e.startswith("systemctl.1") for e in errors)


# --- any bad input is a ConfigError, never a crash --------------------------


@pytest.mark.parametrize("duration", ["999999999999999999999d", "1000000000000000000000000000000s"])
def test_huge_duration_is_a_config_error(tmp_path, duration):
    write(tmp_path / "policy.yaml", f"llm:\n  timeout: {duration}\n")
    err = failure(tmp_path)
    assert "llm.timeout" in " ".join(err.errors)


@pytest.mark.parametrize("section", [
    'scripts:\n  ok:\n    path: "scripts/ok\\0.sh"\n',
    'network:\n  http:\n    token_file: "secrets/\\0"\n',
])
def test_nul_byte_in_a_configured_path_is_a_config_error_without_echoing_it(tmp_path, section):
    write(tmp_path / "policy.yaml", section)
    err = failure(tmp_path)
    assert "policy.yaml" in str(err)
    assert "\0" not in str(err)


def test_only_input_errors_are_wrapped_programming_errors_still_surface(tmp_path, monkeypatch):
    def broken(policy, config_dir):
        raise TypeError("a bug, not bad input")
    monkeypatch.setattr(loader_module, "_validate_policy", broken)
    with pytest.raises(TypeError):
        ConfigLoader(tmp_path).load_initial()
    assert ConfigLoader(tmp_path)._snapshot is None


def test_wrapped_input_error_keeps_the_previous_snapshot(tmp_path):
    loader = ConfigLoader(tmp_path)
    first = loader.load_initial()
    write(tmp_path / "policy.yaml", 'network:\n  http:\n    token_file: "secrets/\\0"\n')
    with pytest.raises(ConfigError):
        loader.reload()
    assert loader.snapshot is first


def test_wrapped_input_error_never_quotes_the_exception_message(tmp_path, monkeypatch):
    def leaking(policy, config_dir):
        raise ValueError(f"cannot convert {SECRET}")
    monkeypatch.setattr(loader_module, "_validate_policy", leaking)
    err = failure(tmp_path)
    assert "ValueError" in str(err)
    assert SECRET not in str(err)


def test_utf8_bom_at_the_start_of_policy_file_is_accepted(tmp_path):
    (tmp_path / "policy.yaml").write_bytes(b"\xef\xbb\xbfdesktop:\n  enabled: false\n")
    assert ConfigLoader(tmp_path).load_initial().policy.desktop.enabled is False


# --- manual control from Telegram (spec §5.2, §10.2) -----------------------


def test_manual_section_defaults_are_confirm_on_and_shell_off(tmp_path):
    write(tmp_path / "policy.yaml", "telegram:\n  allowed_user_ids: [1]\n")
    manual = ConfigLoader(tmp_path).load_initial().policy.telegram.manual
    assert (manual.confirm, manual.shell.enabled, manual.shell.timeout, manual.shell.max_output) == (
        True, False, "60s", 4096)


def test_manual_section_accepts_explicit_values(tmp_path):
    write(tmp_path / "policy.yaml",
          "telegram:\n  allowed_user_ids: [1]\n  manual:\n    confirm: false\n    shell:\n"
          "      enabled: true\n      timeout: 2m\n      max_output: 8192\n")
    manual = ConfigLoader(tmp_path).load_initial().policy.telegram.manual
    assert (manual.confirm, manual.shell.enabled, manual.shell.timeout, manual.shell.max_output) == (
        False, True, "2m", 8192)


@pytest.mark.parametrize("manual, field", [
    ("    confirm: maybe\n", "telegram.manual.confirm"),
    ("    bogus: 1\n", "telegram.manual.bogus"),
    ("    shell:\n      enabled: maybe\n", "telegram.manual.shell.enabled"),
    ("    shell:\n      bogus: 1\n", "telegram.manual.shell.bogus"),
    ("    shell:\n      timeout: 0s\n", "telegram.manual.shell.timeout"),
    ("    shell:\n      timeout: 11m\n", "telegram.manual.shell.timeout"),
    ("    shell:\n      timeout: 60x\n", "telegram.manual.shell.timeout"),
    ("    shell:\n      max_output: 63\n", "telegram.manual.shell.max_output"),
    ("    shell:\n      max_output: 65537\n", "telegram.manual.shell.max_output"),
])
def test_manual_section_bounds_and_unknown_fields(tmp_path, manual, field):
    write(tmp_path / "policy.yaml", "telegram:\n  allowed_user_ids: [1]\n  manual:\n" + manual)
    assert field in " ".join(failure(tmp_path).errors)
