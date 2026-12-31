"""Monitor state machine (spec §7.1–§7.2): levels, hysteresis, debounce, errors, events and alerts."""

from datetime import datetime, timedelta, timezone

import pytest

from assistantd.config.models import PolicyConfig
from assistantd.config.monitors import MonitorsDocument
from assistantd.monitors.checks import CRIT, ERROR, OK, WARN, CheckResult
from assistantd.monitors.state import UNKNOWN, advance_state, alert_text, compute_level, target_state
from assistantd.store.monitors import MonitorState

T0 = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
CHANNELS = ("desktop", "telegram")


def mon(**spec):
    return MonitorsDocument.model_validate({"monitors": [{"id": "mon", **spec}]}).monitors[0]


def policy(**defaults):
    return PolicyConfig(defaults=defaults) if defaults else PolicyConfig()


def disk(**extra):
    spec = {"type": "disk_usage", "params": {"path": "/"}, "thresholds": {"warn": 85, "crit": 95}}
    spec.update(extra)
    return mon(**spec)


def res(status, value=None, summary="summary", details=None):
    return CheckResult(status, value, summary, details or {})


def step(monitor, state, result, now, channels=CHANNELS, pol=None):
    return advance_state(monitor, pol or policy(), state, result, now, channels=channels)


# --- levels ----------------------------------------------------------------


@pytest.mark.parametrize("current,value,expected", [
    # from ok/unknown: raw thresholds, crit first
    (OK, 84.9, OK), (OK, 85, WARN), (OK, 94.9, WARN), (OK, 95, CRIT), (UNKNOWN, 85, WARN), (UNKNOWN, 95, CRIT),
    # from warn with h=2: crit at crit, recover only at warn - h = 83
    (WARN, 95, CRIT), (WARN, 94, WARN), (WARN, 84, WARN), (WARN, 83.5, WARN), (WARN, 83, OK), (WARN, 80, OK),
    # from crit with h=2: stay above crit - h = 93, then warn until warn - h = 83, then ok
    (CRIT, 96, CRIT), (CRIT, 93, CRIT), (CRIT, 92.9, WARN), (CRIT, 84, WARN), (CRIT, 83, OK), (CRIT, 50, OK),
])
def test_compute_level_higher_is_worse(current, value, expected):
    assert compute_level(value, 85, 95, higher_is_worse=True, current=current, hysteresis=2) == expected


@pytest.mark.parametrize("current,value,expected", [
    # lower is worse: battery warn=30 crit=10, h=5
    (OK, 30.1, OK), (OK, 30, WARN), (OK, 10.1, WARN), (OK, 10, CRIT), (UNKNOWN, 5, CRIT),
    # from warn: crit at <= 10, ok at >= warn + h = 35, else warn
    (WARN, 10, CRIT), (WARN, 10.1, WARN), (WARN, 34.9, WARN), (WARN, 35, OK),
    # from crit: stay while <= crit + h = 15, then warn until >= warn + h = 35
    (CRIT, 4, CRIT), (CRIT, 15, CRIT), (CRIT, 15.1, WARN), (CRIT, 34.9, WARN), (CRIT, 35, OK),
])
def test_compute_level_lower_is_worse(current, value, expected):
    assert compute_level(value, 30, 10, higher_is_worse=False, current=current, hysteresis=5) == expected


def test_equal_thresholds_crit_at_once_and_warn_unreachable():
    assert compute_level(1, 1, 1, higher_is_worse=True, current=OK) == CRIT
    assert compute_level(0.9, 1, 1, higher_is_worse=True, current=OK) == OK
    assert compute_level(1, 1, 1, higher_is_worse=True, current=WARN, hysteresis=0) == CRIT


def test_zero_hysteresis_still_uses_warn_band_from_crit():
    assert compute_level(90, 85, 95, higher_is_worse=True, current=CRIT, hysteresis=0) == WARN
    assert compute_level(85, 85, 95, higher_is_worse=True, current=WARN, hysteresis=0) == OK
    assert compute_level(85.1, 85, 95, higher_is_worse=True, current=WARN, hysteresis=0) == WARN


def test_target_state_non_numeric_and_missing_value():
    service = mon(type="service_active", params={"unit": "nginx.service"})
    assert target_state(service, res(OK, True), CRIT) == OK
    assert target_state(service, res(CRIT, False), OK) == CRIT
    missing = mon(type="file_age", params={"path": "/x"}, thresholds={"warn": "1h", "crit": "2h"})
    assert target_state(missing, res(CRIT, None, details={"error": "missing"}), OK) == CRIT
    age = mon(type="file_age", params={"path": "/x"}, thresholds={"warn": "1h", "crit": "2h"})
    assert target_state(age, res(OK, 3601.0), OK) == WARN
    assert target_state(age, res(OK, 7200.0), OK) == CRIT


def test_target_state_ups_nut_combines_tokens_and_charge():
    monitor = mon(type="ups_nut", params={"ups": "ups"}, thresholds={"warn": 40, "crit": 20})
    assert target_state(monitor, res(OK, 35.0, details={"status_level": OK}), OK) == WARN
    assert target_state(monitor, res(OK, 15.0, details={"status_level": OK}), OK) == CRIT
    # on battery is crit regardless of the charge level
    assert target_state(monitor, res(OK, 100.0, details={"status_level": CRIT}), OK) == CRIT
    assert target_state(monitor, res(CRIT, None, details={"status_level": CRIT}), OK) == CRIT
    assert target_state(monitor, res(WARN, 100.0, details={"status_level": WARN}), OK) == WARN
    plain = mon(type="ups_nut")
    assert target_state(plain, res(CRIT, 100.0, details={"status_level": CRIT}), OK) == CRIT
    assert target_state(plain, res(OK, 5.0, details={"status_level": OK}), OK) == OK
    hysteretic = mon(type="ups_nut", thresholds={"warn": 40, "crit": 20}, hysteresis=5)
    assert target_state(hysteretic, res(CRIT, 23.0, details={"status_level": OK}), CRIT) == CRIT
    assert target_state(hysteretic, res(WARN, 26.0, details={"status_level": OK}), CRIT) == WARN


def test_ups_nut_on_battery_alerts_critical_even_at_full_charge():
    monitor = mon(type="ups_nut", params={"ups": "ups"}, thresholds={"warn": 40, "crit": 20})
    t = step(monitor, None, res(OK, 100.0, "ИБП ups: работает от батареи (заряд 100%)",
                                {"status_level": CRIT, "status": "OB"}), T0)
    assert t.state.status == CRIT and t.alert.severity == "critical"
    t = step(monitor, t.state, res(OK, 100.0, "ИБП ups: работает от сети (заряд 100%)",
                                   {"status_level": OK, "status": "OL"}), T0 + timedelta(minutes=1))
    assert t.state.status == OK and t.alert.severity == "info"


# --- transitions, events, alerts -------------------------------------------


def test_first_ok_check_transitions_from_unknown_and_alerts_recovery():
    monitor = disk()
    t = step(monitor, None, res(OK, 50.0, "/: 50% занято", {"path": "/"}), T0)
    assert t.state.status == OK and t.state.since == T0
    assert t.state.value == 50.0 and t.state.details == {"path": "/"}
    assert t.state.last_error is None and t.state.consecutive_errors == 0
    assert t.state.last_notified_level == OK and t.state.last_notified_at == T0
    assert t.event == {
        "monitor_id": "mon", "previous_state": UNKNOWN, "state": OK, "value": 50.0,
        "summary": "/: 50% занято", "details": {"path": "/"},
        "ts": "2026-12-24T12:00:00.000Z",
    }
    assert t.alert.severity == "info"
    assert "mon" in t.alert.text and "ok" in t.alert.text and "восстановлено" in t.alert.text
    assert "/: 50% занято" in t.alert.text and "50.0" in t.alert.text


def test_full_hysteresis_sequence_with_debounce_zero():
    monitor = disk(hysteresis=2)
    t = step(monitor, None, res(OK, 50.0), T0)
    state = t.state
    now = T0
    for value, expected, previous in ((86.0, WARN, OK), (94.0, WARN, None), (95.0, CRIT, WARN),
                                      (93.0, CRIT, None), (92.9, WARN, CRIT), (84.0, WARN, None),
                                      (83.0, OK, WARN)):
        now += timedelta(minutes=1)
        t = step(monitor, state, res(OK, value, f"v={value}"), now)
        assert t.state.status == expected
        if previous is None:
            assert t.event is None and t.alert is None
            assert t.state.value == value
        else:
            assert t.event["previous_state"] == previous and t.event["state"] == expected
            assert t.event["value"] == value and t.state.since == now
            severity = {"ok": "info", "warn": "warning", "crit": "critical"}[expected]
            assert t.alert.severity == severity
            assert t.state.last_notified_at == now and t.state.last_notified_level == expected
        state = t.state


def test_lower_is_worse_transition_sequence():
    monitor = mon(type="battery", thresholds={"warn": 30, "crit": 10}, hysteresis=2)
    t = step(monitor, None, res(OK, 55.0), T0)
    assert t.state.status == OK
    t = step(monitor, t.state, res(OK, 25.0), T0 + timedelta(minutes=1))
    assert t.state.status == WARN and t.alert.severity == "warning"
    t = step(monitor, t.state, res(OK, 12.0), T0 + timedelta(minutes=2))
    assert t.state.status == WARN and t.event is None
    t = step(monitor, t.state, res(OK, 9.0), T0 + timedelta(minutes=3))
    assert t.state.status == CRIT and t.alert.severity == "critical"
    t = step(monitor, t.state, res(OK, 11.0), T0 + timedelta(minutes=4))
    assert t.state.status == CRIT and t.event is None
    t = step(monitor, t.state, res(OK, 12.1), T0 + timedelta(minutes=5))
    assert t.state.status == WARN and t.event["previous_state"] == CRIT
    t = step(monitor, t.state, res(OK, 32.0), T0 + timedelta(minutes=6))
    assert t.state.status == OK and t.alert.severity == "info"


def test_alert_text_contains_fields_and_redacts_secrets():
    text = alert_text("disk-root", WARN, "token 123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi", None)
    assert "disk-root" in text and "warn" in text and "—" in text
    assert "ABCDEFGHIJKLMNOPQRSTUVWXYZ" not in text and "***" in text


def test_alert_false_writes_event_but_no_alert():
    monitor = disk(alert=False)
    t = step(monitor, None, res(WARN, 90.0), T0)
    assert t.event is not None and t.event["state"] == WARN
    assert t.alert is None
    assert t.state.last_notified_at is None and t.state.last_notified_level is None
    t2 = step(monitor, t.state, res(WARN, 91.0), T0 + timedelta(days=2))
    assert t2.event is None and t2.alert is None


def test_no_channels_means_no_alert_and_no_notification_mark():
    monitor = disk()
    t = step(monitor, None, res(WARN, 90.0), T0, channels=())
    assert t.event is not None and t.alert is None
    assert t.state.last_notified_at is None and t.state.last_notified_level is None
    t2 = step(monitor, t.state, res(WARN, 91.0), T0 + timedelta(days=2), channels=())
    assert t2.alert is None


def test_channels_only_require_one_enabled():
    monitor = disk()
    t = step(monitor, None, res(CRIT, 99.0), T0, channels=("telegram",))
    assert t.alert is not None and t.alert.severity == "critical"
    t2 = step(monitor, None, res(CRIT, 99.0), T0, channels=())
    assert t2.alert is None


# --- debounce --------------------------------------------------------------


def test_debounce_waits_resets_and_survives_state_roundtrip():
    monitor = disk(debounce="2m")
    state = MonitorState(monitor_id="mon", status=OK, since=T0, value=50.0)

    t = step(monitor, state, res(WARN, 90.0, "first"), T0 + timedelta(minutes=1))
    assert t.state.status == OK and t.event is None and t.alert is None
    assert t.state.pending_status == WARN and t.state.pending_since == T0 + timedelta(minutes=1)
    state = t.state                                               # pending candidate is in the state row

    t = step(monitor, state, res(WARN, 91.0, "second"), T0 + timedelta(minutes=2, seconds=59))
    assert t.state.status == OK and t.state.pending_status == WARN
    assert t.state.pending_since == T0 + timedelta(minutes=1)   # same target keeps the start

    t = step(monitor, t.state, res(WARN, 92.0, "third"), T0 + timedelta(minutes=3))
    assert t.state.status == WARN and t.event["previous_state"] == OK and t.event["summary"] == "third"
    assert t.state.pending_status is None and t.state.pending_since is None
    state = t.state

    # a different target resets the candidate; returning to it starts a fresh wait
    t = step(monitor, state, res(CRIT, 96.0), T0 + timedelta(minutes=4))
    assert t.state.pending_status == CRIT and t.state.pending_since == T0 + timedelta(minutes=4)
    t = step(monitor, t.state, res(OK, 50.0), T0 + timedelta(minutes=5))
    assert t.state.status == WARN and t.state.pending_status == OK
    assert t.state.pending_since == T0 + timedelta(minutes=5)
    t = step(monitor, t.state, res(WARN, 90.0), T0 + timedelta(minutes=6))
    assert t.state.status == WARN and t.state.pending_status is None and t.state.pending_since is None
    # once back at the current target, the same instant would not transition
    t = step(monitor, t.state, res(OK, 50.0), T0 + timedelta(minutes=7))
    assert t.state.status == WARN and t.state.pending_status == OK
    t = step(monitor, t.state, res(OK, 50.0), T0 + timedelta(minutes=8, seconds=59))
    assert t.state.status == WARN and t.event is None
    t = step(monitor, t.state, res(OK, 50.0), T0 + timedelta(minutes=9))
    assert t.state.status == OK and t.event["previous_state"] == WARN


def test_debounce_applies_to_non_numeric_and_to_unknown_recovery():
    service = mon(type="service_active", params={"unit": "nginx.service"}, debounce="30s", hysteresis=99)
    t = step(service, None, res(CRIT, False), T0)
    assert t.state.status == UNKNOWN and t.event is None and t.state.pending_status == CRIT
    t = step(service, t.state, res(CRIT, False), T0 + timedelta(seconds=30))
    assert t.state.status == CRIT and t.event["previous_state"] == UNKNOWN
    assert t.alert.severity == "critical"

    t = step(service, t.state, res(OK, True), T0 + timedelta(seconds=40))
    assert t.state.status == CRIT and t.state.pending_status == OK
    t = step(service, t.state, res(OK, True), T0 + timedelta(seconds=70))
    assert t.state.status == OK and t.event["previous_state"] == CRIT and t.alert.severity == "info"


def test_debounce_zero_transitions_at_once():
    monitor = disk(debounce="0s")
    t = step(monitor, None, res(WARN, 90.0), T0)
    assert t.state.status == WARN and t.state.pending_status is None and t.event is not None


def test_debounce_candidate_survives_non_transition_error():
    monitor = disk(debounce="2m")
    state = MonitorState(monitor_id="mon", status=OK, since=T0, value=50.0)
    state = step(monitor, state, res(WARN, 90.0), T0 + timedelta(minutes=1)).state
    assert state.pending_status == WARN and state.pending_since == T0 + timedelta(minutes=1)
    t = step(monitor, state, res(ERROR, None, "boom"), T0 + timedelta(minutes=2))
    assert t.state.status == OK and t.state.last_error == "boom"
    assert t.state.pending_status == WARN and t.state.pending_since == T0 + timedelta(minutes=1)
    # the target did not change, so the original candidate deadline still counts
    t = step(monitor, t.state, res(WARN, 90.0), T0 + timedelta(minutes=3))
    assert t.state.status == WARN and t.event["previous_state"] == OK
    assert t.state.pending_status is None and t.state.pending_since is None


def test_errors_do_not_reset_a_candidate_until_unknown():
    monitor = disk(debounce="10m")
    state = MonitorState(monitor_id="mon", status=OK, since=T0, value=50.0)
    state = step(monitor, state, res(WARN, 90.0), T0).state
    assert state.pending_status == WARN
    for index in range(1, 3):
        t = step(monitor, state, res(ERROR, None, "boom"), T0 + timedelta(minutes=index))
        assert t.state.pending_status == WARN and t.state.status == OK
        state = t.state
    t = step(monitor, state, res(ERROR, None, "boom"), T0 + timedelta(minutes=3))
    assert t.state.status == UNKNOWN and t.state.pending_status is None and t.state.pending_since is None
    assert t.event["previous_state"] == OK and t.event["state"] == UNKNOWN


def test_details_are_redacted_in_state_event_and_alert():
    monitor = disk()
    secret_url = "http://nas/health?api_key=abc123"
    result = CheckResult(
        OK, 50.0, f"checked {secret_url} password=hunter2",
        {"url": secret_url, "password": "hunter2", "nested": {"token": "tok"}, "note": "secret=zzz", "n": 1})
    t = step(monitor, None, result, T0)
    assert t.state.details == {
        "url": "http://nas/health?api_key=***", "password": "***", "nested": {"token": "***"},
        "note": "secret=***", "n": 1}
    assert t.event["details"] == t.state.details
    assert "abc123" not in t.event["summary"] and "hunter2" not in t.event["summary"]
    assert "abc123" not in t.alert.text and "hunter2" not in t.alert.text and "tok" not in t.alert.text


# --- errors and unknown ----------------------------------------------------


def test_three_errors_go_unknown_and_recover_by_raw_thresholds():
    monitor = disk(debounce="0s", hysteresis=2)
    state = step(monitor, None, res(OK, 50.0), T0).state
    t1 = step(monitor, state, res(ERROR, None, "boom", {"error": "boom"}), T0 + timedelta(minutes=1))
    assert t1.state.status == OK and t1.state.consecutive_errors == 1
    assert t1.state.last_error == "boom" and t1.event is None and t1.alert is None
    assert t1.state.since == T0 and t1.state.value == 50.0
    t2 = step(monitor, t1.state, res(ERROR, None, "boom2"), T0 + timedelta(minutes=2))
    assert t2.state.status == OK and t2.state.consecutive_errors == 2 and t2.event is None
    t3 = step(monitor, t2.state, res(ERROR, None, "boom3", {"error": "boom3"}), T0 + timedelta(minutes=3))
    assert t3.state.status == UNKNOWN and t3.state.since == T0 + timedelta(minutes=3)
    assert t3.state.value is None and t3.state.details == {"error": "boom3"}
    assert t3.state.last_error == "boom3" and t3.state.consecutive_errors == 3
    assert t3.event == {
        "monitor_id": "mon", "previous_state": OK, "state": UNKNOWN, "value": None,
        "summary": "boom3", "details": {"error": "boom3"}, "ts": "2026-12-24T12:03:00.000Z",
    }
    assert t3.alert.severity == "critical"
    assert "unknown" in t3.alert.text and "boom3" in t3.alert.text
    assert t3.state.last_notified_level == UNKNOWN and t3.state.last_notified_at == T0 + timedelta(minutes=3)

    t4 = step(monitor, t3.state, res(ERROR, None, "boom4"), T0 + timedelta(minutes=4))
    assert t4.state.status == UNKNOWN and t4.state.consecutive_errors == 4
    assert t4.event is None and t4.alert is None and t4.state.since == T0 + timedelta(minutes=3)

    # recovery from unknown uses raw thresholds (no hysteresis): 86 is warn, not crit
    t5 = step(monitor, t4.state, res(OK, 86.0, "back"), T0 + timedelta(minutes=5))
    assert t5.state.status == WARN and t5.state.consecutive_errors == 0 and t5.state.last_error is None
    assert t5.event["previous_state"] == UNKNOWN and t5.event["state"] == WARN
    assert t5.alert.severity == "warning" and t5.state.last_notified_level == WARN


def test_error_summary_is_redacted_in_state_and_event():
    monitor = disk()
    secret = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
    state = step(monitor, None, res(OK, 50.0), T0).state
    t = step(monitor, state, res(ERROR, None, f"failed with {secret}"), T0 + timedelta(seconds=1))
    assert secret not in t.state.last_error and "***" in t.state.last_error
    t = step(monitor, t.state, res(ERROR, None, f"failed with {secret}"), T0 + timedelta(seconds=2))
    t = step(monitor, t.state, res(ERROR, None, f"failed with {secret}"), T0 + timedelta(seconds=3))
    assert secret not in t.event["summary"] and secret not in t.alert.text
    assert "***" in t.event["summary"] and "***" in t.alert.text


def test_success_summary_is_redacted_in_event_and_alert():
    monitor = disk()
    secret = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
    t = step(monitor, None, res(OK, 50.0, f"fine {secret}"), T0)
    assert secret not in t.event["summary"] and "***" in t.event["summary"]
    assert secret not in t.alert.text and "***" in t.alert.text


def test_initial_errors_stay_unknown_without_transition():
    monitor = disk()
    state = None
    for index in range(1, 5):
        t = step(monitor, state, res(ERROR, None, "denied"), T0 + timedelta(seconds=index))
        assert t.state.status == UNKNOWN and t.state.consecutive_errors == index
        assert t.event is None and t.alert is None
        state = t.state


def test_policy_max_consecutive_errors_override():
    monitor = disk()
    state = step(monitor, None, res(OK, 50.0), T0).state
    t = step(monitor, state, res(ERROR, None, "boom"), T0 + timedelta(seconds=1), pol=policy(monitor_max_consecutive_errors=2))
    assert t.state.status == OK and t.event is None
    t = step(monitor, t.state, res(ERROR, None, "boom"), T0 + timedelta(seconds=2), pol=policy(monitor_max_consecutive_errors=2))
    assert t.state.status == UNKNOWN and t.event is not None


def test_error_while_active_repeats_after_repeat_every():
    monitor = disk(repeat_every="1h")
    t = step(monitor, None, res(WARN, 90.0), T0)
    state = t.state
    t = step(monitor, state, res(ERROR, None, "oops"), T0 + timedelta(minutes=30))
    assert t.state.status == WARN and t.alert is None
    t = step(monitor, t.state, res(ERROR, None, "oops"), T0 + timedelta(hours=1))
    assert t.state.status == WARN and t.alert is not None and t.alert.severity == "warning"
    assert "oops" in t.alert.text
    assert t.state.last_notified_at == T0 + timedelta(hours=1)


# --- repeat alerts ---------------------------------------------------------


def test_repeat_every_default_and_override():
    monitor = disk()
    t = step(monitor, None, res(WARN, 90.0, "disk 90"), T0)
    state = t.state
    assert t.alert.severity == "warning"
    assert t.state.last_notified_at == T0

    t = step(monitor, state, res(WARN, 91.0, "disk 91"), T0 + timedelta(hours=5, minutes=59))
    assert t.event is None and t.alert is None and t.state.last_notified_at == T0
    assert t.state.value == 91.0

    t = step(monitor, t.state, res(WARN, 92.0, "disk 92"), T0 + timedelta(hours=6))
    assert t.event is None                                         # repeat is not a transition
    assert t.alert is not None and t.alert.severity == "warning"
    assert "disk 92" in t.alert.text and "92.0" in t.alert.text
    assert t.state.last_notified_at == T0 + timedelta(hours=6)
    assert t.state.last_notified_level == WARN

    t = step(monitor, t.state, res(WARN, 93.0, "disk 93"), T0 + timedelta(hours=8))
    assert t.alert is None

    custom = disk(repeat_every="10m")
    state = step(custom, None, res(CRIT, 99.0, "full"), T0).state
    t = step(custom, state, res(CRIT, 99.0, "still full"), T0 + timedelta(minutes=10))
    assert t.alert is not None and t.alert.severity == "critical"
    assert "still full" in t.alert.text


def test_repeat_every_zero_disables_repeats_and_ok_never_repeats():
    monitor = disk(repeat_every="0s")
    state = step(monitor, None, res(WARN, 90.0), T0).state
    t = step(monitor, state, res(WARN, 90.0), T0 + timedelta(days=7))
    assert t.alert is None and t.event is None
    calm = disk()
    state = step(calm, None, res(OK, 50.0), T0).state
    t = step(calm, state, res(OK, 50.0), T0 + timedelta(days=7))
    assert t.alert is None


def test_unknown_status_also_repeats():
    monitor = disk(repeat_every="1h")
    state = step(monitor, None, res(OK, 50.0), T0).state
    for index in range(1, 4):
        t = step(monitor, state, res(ERROR, None, "boom"), T0 + timedelta(seconds=index))
        state = t.state
    assert state.status == UNKNOWN and state.last_notified_at == T0 + timedelta(seconds=3)
    t = step(monitor, state, res(ERROR, None, "boom"), T0 + timedelta(seconds=3, hours=1))
    assert t.alert is not None and t.alert.severity == "critical" and "unknown" in t.alert.text


def test_repeat_every_from_policy_defaults():
    monitor = disk()                                               # repeat_every is None: policy default
    pol = policy(monitor_repeat_every="30m")
    state = step(monitor, None, res(CRIT, 99.0), T0, pol=pol).state
    t = step(monitor, state, res(CRIT, 99.0), T0 + timedelta(minutes=29), pol=pol)
    assert t.alert is None
    t = step(monitor, state, res(CRIT, 99.0), T0 + timedelta(minutes=30), pol=pol)
    assert t.alert is not None and t.alert.severity == "critical"


def test_same_state_update_keeps_last_notified_and_since():
    monitor = disk()
    state = step(monitor, None, res(WARN, 90.0), T0).state
    t = step(monitor, state, res(WARN, 91.0, "new summary"), T0 + timedelta(minutes=1))
    assert t.event is None
    assert t.state.since == T0
    assert t.state.last_notified_at == T0
    assert t.state.last_notified_level == WARN
    assert t.state.value == 91.0
    assert t.state.last_checked_at == T0 + timedelta(minutes=1)
