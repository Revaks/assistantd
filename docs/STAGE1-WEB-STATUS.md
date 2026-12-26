# Веб-стенд Этапа 1: история замечаний и текущий статус

Документ фиксирует, как закрывались замечания стартового веб-среза (файл `NEXT_STEPS.md` удалён после закрытия всех его пунктов), и что остаётся за рамками Этапа 1. Актуальный обзор и инструкции — [README.md](../README.md) и [RUNNING.md](../RUNNING.md). Встроенное эталонное ядро на TypeScript (`src/core/`) повторяет контракты Этапа 1 и оставлено только для demo-режима и локального `system.selftest`; боевой режим панели — HTTP JSON-RPC Python-демона (`POST /rpc`), legacy Unix-сокет — fallback. Боевой демон — Python (`src/assistantd/`): Этап 1 и ручное управление из Telegram (уровни 2–3) реализованы полностью.

Источник истины по контрактам: `docs/superpowers/specs/2026-12-19-local-assistant-design.md` и `docs/superpowers/plans/2026-12-19-local-assistant-stage1.md`.

## P0

| # | Замечание | Статус | Где |
|---|-----------|--------|-----|
| 1 | Расхождение среза с планом/спекой | закрыто для веб-части: имена методов `reminders.*`, `config.*`, `system.status`, `doctor`; коды ошибок `-32700/-32600/-32601/-32602/-32001/-32002`; лимит текста 4096 из policy; схема 12 таблиц; сокетный клиент умеет несколько запросов подряд | `src/core/engine.ts`, `src/lib/rpc.ts`, `src/core/migrations.ts`, `src/core/socket.ts` |
| 2 | Гонка при остановке (закрытие БД до завершения доставки) | закрыто для стенда: `shutdown()` сначала гасит тик-цикл, ждёт завершения текущей итерации, пишет аудит, и только потом закрывает хранилище; в Python-демоне (`daemon.py`) остановка тоже корректно упорядочена | `src/core/engine.ts` (`shutdown`) |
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
| 13 | Тестов нет | закрыто для стенда: `npm test` (Vitest, 92 теста) — 22 selftest-кейса отдельными тестами, HTTP API `/api/rpc` (401/403/429/413, подделка XFF), валидация policy с вложенным `extra=forbid`, редакция секретов, snooze-outbox, режим демона (адаптация `reminders.*`/`system.status`/`doctor`/`config.reload`, коды HTTP, таймаут, legacy-сокет), GET `/api/control` и SSR (fail-closed токен); браузерных тестов UI нет |

## Что исправлено в веб-срезе (история)

- `validatePolicy`: проверка неизвестных полей во всех вложенных секциях (`extra=forbid`), исправлено чтение `watchdog_interval_seconds` из корня, исправлено падение при отсутствии секции `network`, `network.http.enabled` по умолчанию `false`.
- `dispatchRpc`: `ASSISTANTD_WEB_TOKEN` проверяется fail-closed в режиме демона для панели; HTTP API с bearer-токеном не требует web-токен.
- Реальный peer IP: `server.mjs` перезаписывает внутренний заголовок `x-assistantd-peer-ip` из `req.socket.remoteAddress`; `X-Forwarded-For`/`X-Real-IP` больше не используются. `/api/rpc` возвращает 401 при неверном токене и 429 после 10 неудачных попыток.
- `system.api_token` доступен только из loopback; панель и SSE ограничены loopback.
- `redactText` редактирует секреты и в строках длиннее 480 символов.
- Snooze удаляет pending-записи outbox старой generation (MemoryStore и PgStore), `reconcileDue` корректно считает `misfired`.
- В режиме демона ядро не подключает PostgreSQL и использует встроенное хранилище только для policy/аудита панели; `doctor` считает выключенный HTTP API нормой.
- Selftest: исправлены незавершённые `assertRejects`, ожидания backoff (5с/10с), `ScriptedTransport`, проверка пакетного ответа на вложенный массив, реальная проверка lease через `renewLeaseInStore`; добавлены проверки snooze-outbox, длинной редакции и watchdog.
- Добавлены `package-lock.json`, `server.mjs`, `.env.example` (больше не игнорируется), обновлён `RUNNING.md`.

## Интеграция с Python-демоном (часть 2 #8)

- Режим демона включается `ASSISTANTD_RPC_URL` (+ `ASSISTANTD_RPC_TOKEN` — bearer-токен HTTP API демона из `network.http.token_file`); панель обращается к `POST <URL>/rpc`. URL нормализуется при загрузке (`.../rpc`, без credentials и query); исходная строка env никуда не отдаётся, некорректный URL/токен даёт понятную ошибку без значения. `ASSISTANTD_SOCKET` — legacy fallback, используется только без `ASSISTANTD_RPC_URL`; если задан только сокет, протокол и адаптация те же.
- `src/core/daemon.ts`: HTTP-клиент (`httpRpcCall`), проба доступности OPTIONS без траты попыток аутентификации, отображение HTTP-статусов в коды стенда (401/403 → `-32002`, 413 → `-32600`, 429/5xx/сеть → `-32003`), таймаут, запрет редиректов (токен не уходит на чужой адрес), сообщения об ошибках без цитирования токена/тела ответа, адаптация параметров (строгие `id`/`minutes`, `after` → `in` и для snooze, `status`, отказ `at` в прошлом) и результатов. Ошибки Python `-32002`/`-32003` сохраняют код и получают подпись `INVALID_STATE`/`CONFIG_ERROR`. `system.selftest` остаётся локальной проверкой TS-ядра (22/22).
- `GET /api/control` и SSR-загрузка страницы в daemon-режиме отдают состояние демона (адаптированный `system.status`) только после проверки `ASSISTANTD_WEB_TOKEN` (fail-closed); без валидного токена — только транспортные метаданные (`worker: "locked"`, без counts/hash). Клиент шлёт `x-assistantd-token` и получает списки/состояние после ввода токена (ввод с debounce). В daemon-режиме панель опрашивает состояние каждые 5 с (SSE-событий от Python-демона нет), `doctor` вызывается один раз на открытие/смену токена, а заведомо неподдерживаемые `outbox.list`/`audit.list` не шлются — разделы «Исходящие»/«Журнал» показывают явное уведомление; редактор policy в daemon-режиме заменён карточкой с `config.reload`.
- В снимке статуса есть явный `daemon_transport` (`http`/`socket`), поэтому некорректный `ASSISTANTD_RPC_URL` показывается как HTTP-режим с текстом `rpc.error`, а не маскируется под unix-сокет. Панель различает транспорт в бейджах: «демон (HTTP JSON-RPC)» / «демон (unix socket)» / «встроенное ядро».

## Проверено

- `npm test` (Vitest): 92 теста в `tests/web/` — 22 selftest-кейса, `/api/rpc`, policy, редакция секретов, snooze-outbox, режим демона (локальный фейковый HTTP-сервер на `127.0.0.1` и Unix-сокет во временном каталоге), GET `/api/control` и SSR; без PostgreSQL и внешней сети.

- `npm install` (сгенерирован `package-lock.json`) + `npx next typegen` + `npm run typecheck` + `npm run lint` + `npm run build` — успешно.
- `system.selftest` через запущенный `server.mjs` — 22/22 passed.
- curl: `/api/rpc` выключен → 503; с включённой policy: валидный токен → 200, без токена → 401, подделка `X-Forwarded-For`/`x-assistantd-peer-ip` → 403, 10 неверных токенов → 401×10, затем 429; режим демона без `ASSISTANTD_WEB_TOKEN` → 401.
- Интеграция с настоящим Python-демоном (`python -m assistantd run` с `network.http.enabled: true`, собранный Next `server.mjs` с `ASSISTANTD_RPC_URL`/`ASSISTANTD_RPC_TOKEN`/`ASSISTANTD_WEB_TOKEN`): `GET /api/control` → `mode: daemon`, реальные counts/version/config_hash демона и `rpc: {url, reachable: true, token_configured: true}`; POST без `x-assistantd-token` → 401; `reminders.add` → адаптированный Reminder (`dueAt`, `createdBy`), `reminders.list` с `status: all`, `limit`, `search` → отфильтрованный список, `reminders.snooze` → `snoozeCount: 1`, `reminders.done` → запись в `status: done`, `system.status` → снимок панели, `doctor` → массив проверок (config ok), `config.reload` → `{reloaded, hash}`, `system.selftest` → 22/22, `outbox.list` → `-32601`.

## Что остаётся за рамками Этапа 1

1. **Этапы 2–5 реализованы** в Python-демоне: мониторинг и алерты, правила и автореакции, jobs (`jobs.yaml`, cron/interval/at, misfire-политики, ручной запуск, `/run <job>` через executor) и LLM-интерфейс с подтверждением изменяющих вызовов и предложением изменений конфигурации (`src/assistantd/jobs/`, `src/assistantd/llm/`).
2. **Веб-панель в daemon-режиме:** дублирующее TS-ядро оставлено только для demo-режима и локального `system.selftest`; в режиме демона панель работает через HTTP JSON-RPC Python-демона полным набором методов (`reminders.*`, `monitors.*`, `rules.*`, `runs.*`, `jobs.*`, `outbox.list|retry`, `audit.list|tail`, `config.get|apply|reload`, `housekeeping.run`, `system.*`, `llm.*`, `doctor`; параметры и ответы адаптируются в `src/core/daemon.ts`); legacy Unix-сокет (`ASSISTANTD_SOCKET`) — fallback, если `ASSISTANTD_RPC_URL` не задан. Разделы «Исходящие», «Журнал», редактор policy, сценарии и `system.api_token` доступны и в daemon-режиме. Осталось вне паритета: стендовые `events.list`, `system.probe`, `system.shutdown` (в daemon-режиме — `-32601`), поля `created_at`/`notified_at`/`generation` в ответах `reminders.*` (панель показывает пустые значения), лимит/поиск в `reminders.list` (делает адаптер панели) и проверка `at` в прошлом на стороне адаптера (часы панели и демона — одна машина).
3. **Telegram в веб-стенде:** только исходящая доставка `sendMessage` и проверка `getMe` в `doctor`; входящий polling, команды, callback-кнопки, ручное управление `/run`/`/sh`, запуск jobs и свободный текст LLM реализованы в Python-демоне (`src/assistantd/`, см. README и RUNNING).
4. **Тесты:** Vitest-набор (`npm test`, 94 теста) покрывает ядро, HTTP-маршруты и daemon-режим; браузерных тестов UI нет.
