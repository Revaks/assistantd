# Local Assistant Stage 1 — Foundation, Reminders, Control API Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Deliver Stage 1 of the local assistant: an autonomous systemd user daemon with validated YAML policy, SQLite state, reminders delivered to Telegram and desktop, Unix-socket JSON-RPC CLI, optional authenticated LAN/Tailscale HTTP API, retrying outbox, startup reconciliation, and tests.

**Architecture:** Single asyncio process `assistantd` composing focused modules: pydantic/YAML config loader, SQLite migrations/repositories, generic `Scheduler` with `DueHandler`s, `ReminderService`, `OutboxSender` with pluggable transports, JSON-RPC dispatcher served over a Unix socket and optional loopback HTTP (bearer token, CIDR allowlist, rate limiting), aiogram Telegram channel, and a thin CLI. The daemon is the only SQLite writer; CLI, Telegram, and HTTP all use the same service layer.

**Tech Stack:** Python ≥ 3.12, asyncio, pydantic v2, PyYAML, SQLite (stdlib), aiogram 3.x + aiohttp, pytest + pytest-asyncio.

**Spec:** `docs/superpowers/specs/2026-12-19-local-assistant-design.md`

**Scope:** This plan implements only Stage 1 (spec §1.3, §15, first row). Stages 2–6 (monitors, rules, jobs, LLM, hardening) get separate plans after Stage 1 ships. `monitors.yaml`, `rules.yaml`, and `jobs.yaml` parsing are not part of this plan; the full database schema from spec §6.2 is created now so later stages add repositories, not migrations. This repository already contains the spec and this plan; Task 1 initializes `.venv` and runs `git init` idempotently.

## Global Constraints

- Python ≥ 3.12; package `assistantd` in `src/`; console scripts `assistantd` (daemon entry) and `assistant` (CLI).
- All timestamps stored as TEXT ISO 8601 UTC with milliseconds and trailing `Z` (e.g. `2026-12-19T09:30:00.000Z`); all datetimes in code are timezone-aware UTC unless explicitly local.
- Durations format `<int><s|m|h|d>`; `0s` is valid; negative, fractional, unknown units reject with `ValueError`.
- Config models: pydantic v2, `ConfigDict(extra="forbid", frozen=True)`; validation errors raise `ConfigError`.
- `network.http.enabled` defaults `false`, bind `127.0.0.1`, port `8787`. When enabled: `allowed_cidrs` non-empty, `token_file` inside config dir, mode `0600`, token at least 32 random bytes.
- `api_token` and `telegram_token` never appear in logs, audit rows, error messages, or YAML.
- Telegram channel accepts only private chats from `policy.telegram.allowed_user_ids`; all other updates are ignored silently.
- Reminder statuses: `pending`, `notified`, `done`, `cancelled`. Snooze returns to `pending`, increments `snooze_count`, clears `notified_at` and `misfire`.
- Outbox statuses: `pending`, `sent`, `dead`. Telegram retries up to 10 attempts with exponential backoff 5s → 1h and honors 429 `retry_after`; permanent 400/401/403 errors go `dead` immediately; desktop has one attempt; `dead` rows are never auto-deleted.
- Reminder misfire = lateness strictly greater than 60 seconds.
- Unix socket `$XDG_RUNTIME_DIR/assistantd/control.sock`, dir 0700, socket 0600, peer UID must equal daemon UID.
- systemd unit: `Type=notify`, `Restart=always`, `RestartSec=5`, `WatchdogSec=60`; `READY=1` after startup reconciliation; `WATCHDOG=1` every 20 seconds; `STOPPING=1` on shutdown.
- Defaults from spec §5.2 are used verbatim (ports, timeouts, retention, limits).

## Review Focus

Uncovered input classes / failure modes implied by the spec; each has a test in the owning task.

1. **Wall-clock jump or laptop suspend:** a reminder that became due during a clock jump must fire promptly rather than after the previously computed sleep expires — `Scheduler.run` caps waits at `max_sleep_seconds` and re-evaluates wall clock (spec §9.1). Test in Task 5.
2. **Malformed or oversized RPC/HTTP input:** invalid JSON, wrong shapes, huge lines/bodies must return JSON-RPC errors or HTTP 413/401 and must not crash the server or leak tracebacks. Tests in Tasks 8 and 9.
3. **Duplicate Telegram update after crash or offset loss:** the same `update_id` must not create a second reminder or reply (`processed_messages` dedup in the same transaction; offset saved after commit). Test in Task 10.
4. **Blank/overlong reminder text and malformed schedule arguments:** must return a clear error and create no reminder or outbox row. Tests in Tasks 6, 10, and 12.
5. **Secret leakage:** `api_token`/`telegram_token` must stay out of config error messages, logs, HTTP auth failure details, and audit rows. Tests in Tasks 2, 3, and 9.
