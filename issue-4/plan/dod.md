## Stage 1 Definition of Done

- `.venv/bin/pytest` passes all tests.
- `python -m assistantd version` prints `0.1.0`.
- With a temporary XDG dir, `Daemon.start()` creates the socket and SQLite schema, accepts `reminders.add`, delivers via enabled channels, and survives stop/start; overdue reminders arrive prefixed `⏰ Пропущено`, and an unclean shutdown produces the restart notification.
- Enabling `network.http` without a valid 0600 token or with an empty CIDR list fails config validation; HTTP requests require the bearer token and an allowed source CIDR; repeated bad tokens return 429 and are audited without the token.
- `systemd/assistantd.service` matches spec §4.2 (`Type=notify`, `Restart=always`, `RestartSec=5`, `WatchdogSec=60`).
- All Review Focus tests exist and pass: clock-jump wake (Task 5), malformed/oversized RPC and HTTP input (Tasks 8, 9), duplicate Telegram updates (Task 10), reminder input validation (Tasks 6, 10, 12), secret non-leakage (Tasks 2, 3, 9).
