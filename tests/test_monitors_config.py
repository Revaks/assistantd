"""monitors.yaml models and loading (spec §5.3): per-type params, thresholds, ids, defaults, reload."""

import os
from pathlib import Path

import pytest

from assistantd.config.loader import ConfigError, ConfigLoader
from assistantd.config.monitors import (
    effective_interval,
    effective_repeat_every,
    effective_timeout,
    numeric_thresholds,
)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def load(tmp_path: Path, monitors_yaml: str) -> tuple:
    if monitors_yaml is not None:
        write(tmp_path / "monitors.yaml", monitors_yaml)
    snapshot = ConfigLoader(tmp_path).load_initial()
    return snapshot.monitors


def failure(tmp_path: Path, monitors_yaml: str) -> str:
    write(tmp_path / "monitors.yaml", monitors_yaml)
    with pytest.raises(ConfigError) as exc:
        ConfigLoader(tmp_path).load_initial()
    return " ".join(exc.value.errors)


ALL_TYPES = """monitors:
  - id: disk-root
    type: disk_usage
    params: {path: /}
    thresholds: {warn: 85, crit: 95}
    debounce: 2m
    hysteresis: 2
    repeat_every: 1h
  - id: memory-used
    type: memory
    params: {kind: used_percent}
    thresholds: {warn: 80, crit: 90}
  - id: load-15
    type: load
    params: {period: 15m}
    thresholds: {warn: 2, crit: 4}
  - id: cpu-temp
    type: temperature
    params: {chip: coretemp, sensor: Package id 0}
    thresholds: {warn: 70, crit: 90}
  - id: failed-units
    type: systemd_failed
    params: {scope: user}
    thresholds: {warn: 1, crit: 1}
  - id: nginx-active
    type: service_active
    interval: 30s
    params: {unit: nginx.service, scope: system}
  - id: journal-errs
    type: journal_errors
    params: {unit: nginx.service, window: 10m, priority: warning}
    thresholds: {warn: 1, crit: 5}
  - id: web
    type: http_check
    params: {url: "http://127.0.0.1:8080/health", expected_status: 204}
  - id: gateway-tcp
    type: tcp_check
    params: {host: 192.168.1.1, port: 22}
  - id: battery
    type: battery
    thresholds: {warn: 30, crit: 10}
  - id: backup-age
    type: file_age
    params: {path: /var/backups/home.tar.zst}
    thresholds: {warn: 26h, crit: 50h}
  - id: tailscale
    type: tailscale_status
    params: {required_peers: [home-server, router, 100.64.0.1]}
  - id: lan-gateway
    type: ping_check
    params: {host: 192.168.1.1, count: 2, timeout: 3s}
  - id: ups-battery
    type: ups_nut
    params: {ups: powercom, host: 127.0.0.1, port: 3493}
    thresholds: {warn: 40, crit: 20}
"""


def test_missing_monitors_file_means_no_monitors(tmp_path):
    assert load(tmp_path, None) == ()
    assert load(tmp_path, "monitors: []\n") == ()


def test_all_types_parse_with_defaults(tmp_path):
    monitors = load(tmp_path, ALL_TYPES)
    assert [m.id for m in monitors] == [
        "disk-root", "memory-used", "load-15", "cpu-temp", "failed-units", "nginx-active",
        "journal-errs", "web", "gateway-tcp", "battery", "backup-age", "tailscale", "lan-gateway",
        "ups-battery"]
    by_id = {m.id: m for m in monitors}
    assert by_id["disk-root"].debounce == "2m" and by_id["disk-root"].hysteresis == 2
    assert by_id["nginx-active"].interval == "30s"
    assert by_id["nginx-active"].timeout is None and by_id["nginx-active"].debounce == "0s"
    assert by_id["nginx-active"].alert is True
    assert by_id["failed-units"].params.scope == "user"
    assert by_id["journal-errs"].params.window == "10m" and by_id["journal-errs"].params.priority == "warning"
    assert by_id["web"].params.expected_status == 204
    assert by_id["lan-gateway"].params.count == 2 and by_id["lan-gateway"].params.timeout == "3s"
    assert by_id["tailscale"].params.required_peers == ["home-server", "router", "100.64.0.1"]
    assert by_id["ups-battery"].params.ups == "powercom"
    assert by_id["ups-battery"].params.host == "127.0.0.1"
    assert by_id["ups-battery"].params.port == 3493
    # defaults come from policy when the monitor leaves the field out
    snapshot = ConfigLoader(tmp_path).load_initial()
    policy = snapshot.policy
    assert effective_interval(by_id["disk-root"], policy) == 60
    assert effective_timeout(by_id["disk-root"], policy) == 5
    assert effective_repeat_every(by_id["disk-root"], policy) == 3600
    assert effective_interval(by_id["nginx-active"], policy) == 30
    # defaults of the monitor fields
    assert by_id["web"].repeat_every is None and effective_repeat_every(by_id["web"], policy) == 6 * 3600
    # numeric thresholds and direction
    assert numeric_thresholds(by_id["disk-root"]) == (85.0, 95.0)
    assert numeric_thresholds(by_id["backup-age"]) == (26 * 3600.0, 50 * 3600.0)
    assert numeric_thresholds(by_id["ups-battery"]) == (40.0, 20.0)
    assert numeric_thresholds(by_id["nginx-active"]) is None


def test_policy_monitor_defaults_are_used_when_fields_are_omitted(tmp_path):
    write(tmp_path / "policy.yaml", "defaults:\n  monitor_interval: 15s\n  monitor_timeout: 2s\n  monitor_repeat_every: 30m\n")
    monitors = load(tmp_path, "monitors:\n  - id: mon\n    type: tcp_check\n    params: {host: example.org, port: 443}\n")
    snapshot = ConfigLoader(tmp_path).load_initial()
    assert effective_interval(monitors[0], snapshot.policy) == 15
    assert effective_timeout(monitors[0], snapshot.policy) == 2
    assert effective_repeat_every(monitors[0], snapshot.policy) == 1800


def test_monitor_fields_override_policy_defaults(tmp_path):
    write(tmp_path / "policy.yaml", "defaults:\n  monitor_interval: 15s\n  monitor_timeout: 2s\n  monitor_repeat_every: 30m\n")
    monitors = load(tmp_path, "monitors:\n  - id: mon\n    type: tcp_check\n    params: {host: example.org, port: 443}\n"
                              "    interval: 40s\n    timeout: 7s\n    repeat_every: 0s\n")
    snapshot = ConfigLoader(tmp_path).load_initial()
    assert effective_interval(monitors[0], snapshot.policy) == 40
    assert effective_timeout(monitors[0], snapshot.policy) == 7
    assert effective_repeat_every(monitors[0], snapshot.policy) == 0


@pytest.mark.parametrize("yaml_text, needle", [
    ("monitors: {}\n", "monitors"),
    ("monitors:\n  - id: mon\n    type: nope\n", "type"),
    ("monitors:\n  - id: mon\n    type: disk_usage\n    params: {path: /}\n", "thresholds"),
    ("monitors:\n  - id: mon\n    type: service_active\n    params: {unit: a.service}\n    thresholds: {warn: 1, crit: 2}\n", "thresholds"),
    ("monitors:\n  - id: mon\n    type: service_active\n    params: {unit: a.service, bogus: 1}\n", "bogus"),
    ("bogus: []\n", "bogus"),
    ("monitors:\n  - id: X_bad\n    type: tcp_check\n    params: {host: a, port: 1}\n", "id"),
])
def test_structural_errors_are_reported(tmp_path, yaml_text, needle):
    errors = failure(tmp_path, yaml_text)
    assert needle in errors, errors


@pytest.mark.parametrize("yaml_text, needle", [
    ("monitors:\n  - id: mon\n    type: disk_usage\n    params: {path: relative}\n    thresholds: {warn: 1, crit: 2}\n", "absolute path"),
    ("monitors:\n  - id: mon\n    type: disk_usage\n    params: {path: /, extra: 1}\n    thresholds: {warn: 1, crit: 2}\n", "extra"),
    ("monitors:\n  - id: mon\n    type: memory\n    params: {kind: nope}\n    thresholds: {warn: 1, crit: 2}\n", "kind"),
    ("monitors:\n  - id: mon\n    type: load\n    params: {period: 2m}\n    thresholds: {warn: 1, crit: 2}\n", "period"),
    ("monitors:\n  - id: mon\n    type: battery\n    params: {}\n    thresholds: {warn: 20, crit: 30}\n", "warn >= crit"),
    ("monitors:\n  - id: mon\n    type: disk_usage\n    params: {path: /}\n    thresholds: {warn: 95, crit: 85}\n", "warn <= crit"),
    ("monitors:\n  - id: mon\n    type: file_age\n    params: {path: /x}\n    thresholds: {warn: 50h, crit: 26h}\n", "warn <= crit"),
    ("monitors:\n  - id: mon\n    type: file_age\n    params: {path: /x}\n    thresholds: {warn: 26x, crit: 50h}\n", "duration"),
    ("monitors:\n  - id: mon\n    type: http_check\n    params: {url: ftp://host/x}\n", "http(s) URL"),
    ("monitors:\n  - id: mon\n    type: http_check\n    params: {url: \"http://user:pass@host/x\"}\n", "credentials"),
    ("monitors:\n  - id: mon\n    type: http_check\n    params: {url: \"http://host:99999/x\"}\n", "http(s) URL"),
    ("monitors:\n  - id: mon\n    type: http_check\n    params: {url: \"http://host:abc/x\"}\n", "http(s) URL"),
    ("monitors:\n  - id: mon\n    type: http_check\n    params: {url: \"http://host:0/x\"}\n", "http(s) URL"),
    ("monitors:\n  - id: mon\n    type: disk_usage\n    params: {path: /}\n    thresholds: {warn: .nan, crit: 95}\n", "finite"),
    ("monitors:\n  - id: mon\n    type: disk_usage\n    params: {path: /}\n    thresholds: {warn: 80, crit: .inf}\n", "finite"),
    ("monitors:\n  - id: mon\n    type: battery\n    thresholds: {warn: -inf, crit: 10}\n", "finite"),
    ("monitors:\n  - id: mon\n    type: tcp_check\n    params: {host: \"-bad\", port: 1}\n", "hostname or IP"),
    ("monitors:\n  - id: mon\n    type: ups_nut\n    params: {ups: \"-bad\"}\n", "dash"),
    ("monitors:\n  - id: mon\n    type: ups_nut\n    params: {ups: \"a@b\"}\n", "UPS name"),
    ("monitors:\n  - id: mon\n    type: ups_nut\n    params: {host: \"-bad\"}\n", "hostname or IP"),
    ("monitors:\n  - id: mon\n    type: ups_nut\n    params: {port: 0}\n", "port"),
    ("monitors:\n  - id: mon\n    type: ups_nut\n    thresholds: {warn: 20, crit: 40}\n", "warn >= crit"),
    ("monitors:\n  - id: mon\n    type: tcp_check\n    params: {host: host, port: 0}\n", "port"),
    ("monitors:\n  - id: mon\n    type: tcp_check\n    params: {host: host, port: 70000}\n", "port"),
    ("monitors:\n  - id: mon\n    type: ping_check\n    params: {host: host, count: 0}\n", "count"),
    ("monitors:\n  - id: mon\n    type: ping_check\n    params: {host: host, count: 21}\n", "count"),
    ("monitors:\n  - id: mon\n    type: ping_check\n    params: {host: host, timeout: 0s}\n", "positive duration"),
    ("monitors:\n  - id: mon\n    type: service_active\n    params: {unit: \"-bad\"}\n", "dash"),
    ("monitors:\n  - id: mon\n    type: tcp_check\n    params: {host: host, port: 1}\n    debounce: -1s\n", "duration"),
    ("monitors:\n  - id: mon\n    type: tcp_check\n    params: {host: host, port: 1}\n    hysteresis: -1\n", ">= 0"),
    ("monitors:\n  - id: mon\n    type: tcp_check\n    params: {host: host, port: 1}\n    interval: 0s\n", "positive duration"),
])
def test_field_validation(tmp_path, yaml_text, needle):
    errors = failure(tmp_path, yaml_text)
    if needle:
        assert needle in errors, errors
    else:
        assert errors


def test_optional_params_can_be_omitted(tmp_path):
    monitors = load(tmp_path, "monitors:\n"
                              "  - id: load-mon\n    type: load\n    thresholds: {warn: 1, crit: 2}\n"
                              "  - id: temp-mon\n    type: temperature\n    thresholds: {warn: 70, crit: 90}\n"
                              "  - id: failed-mon\n    type: systemd_failed\n    thresholds: {warn: 1, crit: 2}\n"
                              "  - id: journal-mon\n    type: journal_errors\n    thresholds: {warn: 1, crit: 2}\n"
                              "  - id: tail-mon\n    type: tailscale_status\n"
                              "  - id: battery-mon\n    type: battery\n    thresholds: {warn: 30, crit: 10}\n"
                              "  - id: ups-mon\n    type: ups_nut\n")
    by_id = {monitor.id: monitor for monitor in monitors}
    assert by_id["load-mon"].params.period == "1m"
    assert by_id["temp-mon"].params.chip is None and by_id["temp-mon"].params.sensor is None
    assert by_id["failed-mon"].params.scope == "system"
    assert by_id["journal-mon"].params.window == "5m" and by_id["journal-mon"].params.priority == "err"
    assert by_id["tail-mon"].params.required_peers == []
    assert by_id["battery-mon"].params.model_dump() == {}
    assert by_id["ups-mon"].params.ups == "ups" and by_id["ups-mon"].params.host == "127.0.0.1"
    assert by_id["ups-mon"].params.port is None and by_id["ups-mon"].thresholds is None
    assert numeric_thresholds(by_id["ups-mon"]) is None


@pytest.mark.parametrize("policy_yaml, needle", [
    ("defaults:\n  monitor_interval: 0s\n", "monitor_interval"),
    ("defaults:\n  monitor_timeout: 0s\n", "monitor_timeout"),
    ("defaults:\n  monitor_max_consecutive_errors: 0\n", "monitor_max_consecutive_errors"),
])
def test_policy_monitor_defaults_are_validated(tmp_path, policy_yaml, needle):
    write(tmp_path / "policy.yaml", policy_yaml)
    write(tmp_path / "monitors.yaml", "monitors: []\n")
    with pytest.raises(ConfigError) as exc:
        ConfigLoader(tmp_path).load_initial()
    errors = " ".join(exc.value.errors)
    assert needle in errors, errors


def test_policy_monitor_repeat_every_may_be_zero(tmp_path):
    write(tmp_path / "policy.yaml", "defaults:\n  monitor_repeat_every: 0s\n")
    write(tmp_path / "monitors.yaml", "monitors: []\n")
    snapshot = ConfigLoader(tmp_path).load_initial()
    assert snapshot.policy.defaults.monitor_repeat_every == "0s"


def test_equal_thresholds_are_allowed(tmp_path):
    monitors = load(tmp_path, "monitors:\n  - id: mon\n    type: disk_usage\n    params: {path: /}\n"
                             "    thresholds: {warn: 85, crit: 85}\n")
    assert numeric_thresholds(monitors[0]) == (85.0, 85.0)


def test_duplicate_monitor_ids_are_refused(tmp_path):
    errors = failure(tmp_path, "monitors:\n"
                              "  - id: one\n    type: tcp_check\n    params: {host: a, port: 1}\n"
                              "  - id: one\n    type: tcp_check\n    params: {host: b, port: 2}\n")
    assert "duplicate monitor id 'one'" in errors


def test_bad_yaml_never_echoes_the_line(tmp_path):
    errors = failure(tmp_path, "monitors: [SECRET_VALUE\n")
    assert "monitors.yaml" in errors and "SECRET_VALUE" not in errors


def test_config_hash_covers_monitors_and_reload_keeps_last_known_good(tmp_path):
    write(tmp_path / "monitors.yaml", "monitors:\n  - id: ma\n    type: tcp_check\n    params: {host: a, port: 1}\n")
    loader = ConfigLoader(tmp_path)
    first = loader.load_initial()
    write(tmp_path / "monitors.yaml", "monitors:\n  - id: mb\n    type: tcp_check\n    params: {host: b, port: 2}\n")
    second = loader.reload()
    assert second.config_hash != first.config_hash
    assert [m.id for m in second.monitors] == ["mb"]
    write(tmp_path / "monitors.yaml", "monitors:\n  - id: broken\n    type: nope\n")
    with pytest.raises(ConfigError):
        loader.reload()
    assert loader.snapshot == second
