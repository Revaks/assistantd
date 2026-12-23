# Статус по NEXT_STEPS.md — веб-стенд Этапа 1

Документ отвечает на `NEXT_STEPS.md` в части, которую можно закрыть в Next.js-срезе, и фиксирует, что остаётся за Python-ядром. Встроенное эталонное ядро на TypeScript (`src/core/`) повторяет контракты Этапа 1 и служит исполняемым стендом; боевой демон по-прежнему Python (`src/assistantd/`).

Источник истины по контрактам: `docs/superpowers/specs/2026-12-19-local-assistant-design.md` и `docs/superpowers/plans/2026-12-19-local-assistant-stage1.md`.

## P0

| # | Замечание | Статус | Где |
|---|-----------|--------|-----|
| 1 | Расхождение среза с планом/спекой | закрыто для веб-части: имена методов `reminders.*`, `config.*`, `system.status`, `doctor`; коды ошибок `-32700/-32600/-32601/-32602/-32001/-32002`; лимит текста 4096 из policy; схема 12 таблиц; сокетный клиент умеет несколько запросов подряд | `src/core/engine.ts`, `src/lib/rpc.ts`, `src/core/migrations.ts`, `src/core/socket.ts` |
| 2 | Гонка при остановке (закрытие БД до завершения доставки) | закрыто для стенда: `shutdown()` сначала гасит тик-цикл, ждёт завершения текущей итерации, пишет аудит, и только потом закрывает хранилище. Для Python — правка в `daemon.py` остаётся | `src/core/engine.ts` (`shutdown`) |
| 3 | Нет ретраев в outbox | закрыто: backoff `5s · 2^n` с потолком 1ч, максимум 10 попыток, `429 retry_after` соблюдается, permanent 400/401/403 → `dead` сразу, `dead` не удаляется автоматически. Проверено selftest'ом | `src/core/services.ts`, `src/core/transports.ts`, selftest-кейсы `outbox/*` |
| 4 | `npm ci` без lock-файла | закрыто: `package-lock.json` добавлен, `RUNNING.md` использует `npm ci` | `package-lock.json`, `RUNNING.md` |
| 5 | Next.js требует `DATABASE_URL` даже в режиме демона | закрыто: `@/db` больше не бросает на импорте, пул создаётся лениво; в режиме демона PostgreSQL не используется вовсе | `src/db/index.ts`, `src/core/engine.ts` |
| 6 | Потерянные клики в UI | закрыто: пользовательские действия идут в сериализуемую очередь (`createActionQueue`), фоновое обновление — отдельный слот с коалесингом; плюс SSE вместо поллинга | `src/lib/panel.ts`, `src/components/Panel.tsx`, `src/app/api/events/route.ts` |

## P1

| # | Замечание | Статус |
|---|-----------|--------|
| 7 | Захардкоженные dev-креды | закрыто: `drizzle.config.json` удалён, `drizzle.config.ts` читает `DATABASE_URL` из env |
| 8 | Время в аудите `sent`/`dead` | закрыто: все таймстемпы приходят из инъектируемых часов (`Clock`), `AuditLogger` пишет время события |
| 9 | Миграции и AUTOINCREMENT | закрыто: `schema_migrations` + версии (v1 полная схема, v2 индексы дедупликации), отказ на схеме новее поддерживаемой (`UnsupportedSchemaError`) |
| 10 | Несогласованность валидации | закрыто: `due_at >= now` для обоих полей, `in: "0s"` разрешён, прошедший `at` отклоняется; лимит текста — из policy (default 4096) |
| 11 | Журнал растёт без ограничения | закрыто: `Housekeeping.runOnce()` по `retention` (events 30д, runs 90д, audit 180д, outbox sent 7д, processed 7д), автозапуск по циклу ядра + кнопка в панели |
| 12 | Панель — только локальный клиент | закрыто для веб-стенда: HTTP API `/api/rpc` по умолчанию выключен; включается policy; bearer-токен `timingSafeEqual`, CIDR по реальному peer IP от `server.mjs` (`X-Forwarded-For` игнорируется), 401/403/429/413, аудит с редакцией; панель `/`, `/api/control`, `/api/events` — только loopback (opt-in `ASSISTANTD_ALLOW_REMOTE_PANEL=1`); `system.api_token` только из loopback; `ASSISTANTD_WEB_TOKEN` fail-closed; cookie валидируется как UUID |
| 13 | Тестов нет | закрыто для стенда: `npm test` (Vitest, 55 тестов) — 22 selftest-кейса отдельными тестами, HTTP API `/api/rpc` (401/403/429/413, подделка XFF), валидация policy с вложенным `extra=forbid`, редакция секретов, snooze-outbox; браузерных тестов UI нет |

## Что исправлено при интеграции zip1

- `validatePolicy`: проверка неизвестных полей во всех вложенных секциях (`extra=forbid`), исправлено чтение `watchdog_interval_seconds` из корня, исправлено падение при отсутствии секции `network`, `network.http.enabled` по умолчанию `false`.
- `dispatchRpc`: `ASSISTANTD_WEB_TOKEN` проверяется fail-closed в режиме демона для панели; HTTP API с bearer-токеном не требует web-токен.
- Реальный peer IP: `server.mjs` перезаписывает внутренний заголовок `x-assistantd-peer-ip` из `req.socket.remoteAddress`; `X-Forwarded-For`/`X-Real-IP` больше не используются. `/api/rpc` возвращает 401 при неверном токене и 429 после 10 неудачных попыток.
- `system.api_token` доступен только из loopback; панель и SSE ограничены loopback.
- `redactText` редактирует секреты и в строках длиннее 480 символов.
- Snooze удаляет pending-записи outbox старой generation (MemoryStore и PgStore), `reconcileDue` корректно считает `misfired`.
- В режиме демона ядро не подключает PostgreSQL и использует встроенное хранилище только для policy/аудита панели; `doctor` считает выключенный HTTP API нормой.
- Selftest: исправлены незавершённые `assertRejects`, ожидания backoff (5с/10с), `ScriptedTransport`, проверка пакетного ответа на вложенный массив, реальная проверка lease через `renewLeaseInStore`; добавлены проверки snooze-outbox, длинной редакции и watchdog.
- Добавлены `package-lock.json`, `server.mjs`, `.env.example` (больше не игнорируется), обновлён `RUNNING.md`.

## Проверено

- `npm test` (Vitest): 55 тестов в `tests/web/` — 22 selftest-кейса, `/api/rpc`, policy, редакция секретов, snooze-outbox; без PostgreSQL и сети.

- `npm install` (сгенерирован `package-lock.json`) + `npx next typegen` + `npm run typecheck` + `npm run lint` + `npm run build` — успешно.
- `system.selftest` через запущенный `server.mjs` — 22/22 passed.
- curl: `/api/rpc` выключен → 503; с включённой policy: валидный токен → 200, без токена → 401, подделка `X-Forwarded-For`/`x-assistantd-peer-ip` → 403, 10 неверных токенов → 401×10, затем 429; режим демона без `ASSISTANTD_WEB_TOKEN` → 401.

## Что остаётся за Python-ядром

1. Перенос среза в структуру плана: `config/`, `store/`, `rpc.py`, `channels/`, `outbox_sender.py`, `api.py`, `daemon.py` — Tasks 1–15.
2. `policy.yaml` + pydantic-валидация + reload с last-known-good (в стенде — JSON-документ и та же семантика отказа, переносится напрямую).
3. Telegram-канал: в стенде только исходящий `sendMessage`/`getMe`; входящий polling, allowlist-команды и callback-кнопки не реализованы.
4. Мониторинг, правила, jobs (Этапы 2–4) и LLM-слой (Этап 5).
5. Убрать дублирующее TS-ядро стенда, когда панель станет клиентом HTTP JSON-RPC Python-демона; в режиме демона сейчас проксируются только напоминания/outbox, а policy/аудит HTTP-панели остаются в памяти Next-процесса.
6. Тесты: Vitest-набор (`npm test`) есть; браузерных тестов UI нет.
