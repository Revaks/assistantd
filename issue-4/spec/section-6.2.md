### 6.2. Схема

| Таблица | Поля (основные) | Назначение |
|---------|-----------------|------------|
| `schema_migrations` | `version PK`, `applied_at` | Версия схемы |
| `meta` | `key PK`, `value` | `last_shutdown_clean`, `telegram_offset`, `config_hash`, `first_started_at` |
| `monitor_state` | `monitor_id PK`, `status`, `since`, `value_json`, `details_json`, `last_checked_at`, `last_error`, `consecutive_errors`, `pending_status`, `pending_since`, `last_notified_level`, `last_notified_at` | Текущее состояние и дебаунс мониторов |
| `reminders` | `id PK autoincrement`, `text`, `due_at`, `created_at`, `created_by`, `status`, `misfire`, `snooze_count`, `notified_at`, `done_at`, `cancelled_at` | Напоминания; индекс `(status, due_at)` |
| `events` | `id PK`, `ts`, `type`, `payload_json` | События (переходы мониторов), индекс по `ts` |
| `runs` | `id PK (uuid)`, `def_type`, `def_id`, `trigger_type`, `trigger_event_id`, `dedup_key UNIQUE`, `status`, `params_json`, `error`, `created_at`, `started_at`, `finished_at` | Запуски правил и jobs |
| `run_steps` | `id PK`, `run_id FK`, `step_index`, `name`, `tool`, `args_json`, `status`, `exit_code`, `stdout_tail`, `stderr_tail`, `error`, `started_at`, `finished_at`, `duration_ms` | Шаги запусков |
| `definition_state` | `def_type`, `def_id`, `disabled`, `disabled_reason`, `consecutive_failures`, `last_run_at`, `anchor_at`, `PK(def_type, def_id)` | Breaker, счётчики, якорь расписаний |
| `pending_confirmations` | `id PK`, `kind`, `def_type`, `def_id`, `run_payload_json`, `channel`, `user_id`, `created_at`, `expires_at`, `status`, `resolved_at` | Подтверждения в Telegram |
| `outbox` | `id PK`, `channel`, `payload_json`, `dedup_key UNIQUE`, `status`, `attempts`, `next_attempt_at`, `last_error`, `created_at`, `sent_at` | Исходящие сообщения; индекс `(status, next_attempt_at)` |
| `audit_log` | `id PK`, `ts`, `actor`, `actor_id`, `action`, `target`, `args_redacted_json`, `result`, `detail`, `run_id` | Аудит действий и событий политики |
| `processed_messages` | `channel`, `external_id`, `processed_at`, `PK(channel, external_id)` | Дедупликация входящих сообщений Telegram |

Статусы:
- `reminders.status`: `pending → notified → done | cancelled`, `snoozed` не хранится как состояние (snooze возвращает в `pending` с новым `due_at` и увеличивает `snooze_count`).
- `runs.status`: `queued`, `running`, `succeeded`, `failed`, `interrupted`, `dry_run`, `cancelled`.
- `run_steps.status`: `succeeded`, `failed`, `skipped`, `dry_run`.
- `outbox.status`: `pending`, `sent`, `dead`.
- `pending_confirmations.status`: `pending`, `approved`, `denied`, `expired`.
