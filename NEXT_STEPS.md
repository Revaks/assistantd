# Замечания и с чего продолжить

Дата: 2026-12-19. Состояние после добавления продолжения из архива `continue-assistantd-project-development.zip`.

> Актуальный статус закрытия пунктов в веб-стенде — в `docs/STAGE1-WEB-STATUS.md`. Пункты, оставшиеся за Python-ядром, по-прежнему актуальны.

## Где мы сейчас

- **Python-срез (`src/assistantd/`)**:
  - напоминания на интервал (`add 10m ...`) и на абсолютное время (`at <ISO> ...`);
  - SQLite: таблицы `reminders`, `outbox`, `audit`; дедупликация outbox по `(reminder, generation)`;
  - Unix-сокет JSON-RPC, проверка UID через `SO_PEERCRED`, сокет 0600, `flock`, `umask 077`;
  - systemd `Type=notify`, watchdog (`READY=1` / `WATCHDOG=1` каждые 20 с / `STOPPING=1`);
  - доставка только через `notify-send`; журнал событий `audit` (add/snooze/done/cancel/notified/sent/dead);
  - тесты: `tests/test_core.py`, `tests/test_audit.py` — 4/4 проходят.
- **Веб-панель (`src/app/`, `src/db/`, Next.js 16 + PostgreSQL/Drizzle)**:
  - демо-режим: таблица `assistant_previews`, cookie `assistant-preview`, напоминания «срабатывают» при обращении к панели;
  - режим демона: server action `sync` ходит в Unix-сокет при заданных `ASSISTANTD_SOCKET` и `ASSISTANTD_WEB_TOKEN` (≥ 32 символов, `timingSafeEqual`, токен хранится в памяти вкладки);
  - это локальный клиент, а не сетевой HTTP JSON-RPC API из спецификации (§10.5).
- **Спецификация и план Этапа 1** лежат в `docs/superpowers/` без изменений; реализована лишь небольшая часть Этапа 1.

## Замечания по приоритету

### P0 — стоит исправить до наращивания функциональности

1. **Расхождение Python-среза с планом/спекой.** Путь БД `$XDG_STATE_HOME/assistantd/state.db` вместо `$XDG_DATA_HOME/assistantd/state.db` (§5.1); схема из 3 таблиц вместо 12 (§6.2); RPC-методы `add/list/audit/snooze/done/cancel` вместо `reminders.add/...`; все ошибки отдаются как `-32602` вместо `-32700/-32601/-32001/-32002`; синтаксис CLI расходится с планом; лимит текста 500 вместо 4096; в сокете одно соединение — один запрос. Нужно решить: переносить срез в структуру плана (рекомендуется) или переписывать план под срез.
2. **Гонка при остановке демона.** В `src/assistantd/daemon.py` в `finally` вызываются `sender.cancel()` и сразу `db.db.close()`, а `TaskGroup` ждёт завершения задачи `deliver` уже после закрытия БД. Сначала `cancel()` + `await` задачи доставки, потом закрывать БД.
3. **В outbox нет ретраев.** Первая же ошибка `notify-send` переводит запись в `dead`. По спеке (§10.4) нужны payload'ы каналов, backoff 5 с → 1 ч, максимум 10 попыток для Telegram, учёт `429 retry_after`; для desktop — одна попытка. Telegram-канала пока нет вообще.
4. **`npm ci` из `RUNNING.md` не работает** — в архиве нет `package-lock.json`. Нужно либо добавить lock-файл, либо заменить в инструкции на `npm install` (и зафиксировать зависимости).
5. **Next.js требует `DATABASE_URL` даже в режиме демона.** `actions.ts` импортирует `@/db` на верхнем уровне, а `src/db/index.ts` бросает исключение при отсутствии `DATABASE_URL`; без PostgreSQL панель не стартует, даже если все данные идут через Unix-сокет. Сделать ленивый импорт БД только для demo-режима.
6. **Потерянные клики в UI.** В `src/app/page.tsx` функция `run()` игнорирует вызов, если `running.current === true`. Фоновый poll (`method: "list"`) может совпасть с кликом пользователя — действие (done/cancel/snooze) молча пропадёт. Нужна очередь действий или отдельный флаг для фонового poll.

### P1 — по ходу работы

7. **Захардкоженные dev-креды** в `drizzle.config.json`: `postgresql://postgres:postgres@127.0.0.1:5432/app_db`. Вынести в env через `drizzle.config.ts` или задокументировать; в публичном репо лучше не держать.
8. **Время в аудите `sent`/`dead`.** `Store.finish()` пишет событие с `datetime.now(UTC)` вместо переданного времени — при инъекции часов и в тестах хронология плавает.
9. **Миграция outbox на AUTOINCREMENT.** `CREATE TABLE IF NOT EXISTS` не изменит таблицу в БД, созданной предыдущей версией. Нужны версионированные миграции (они уже заложены в плане §6.1).
10. **Несогласованность валидации.** `after 0s` создаёт напоминание на «сейчас», хотя `at` требует будущее; лимит 500 символов vs 4096 в плане. Определиться и привести к одному правилу.
11. **Журнал растёт без ограничения** (выборка ограничена 100, но таблица — нет); по спеке нужна retention-очистка (`audit_days`). Аналогично `outbox.dead` и старые события.
12. **Веб-панель — только локальный клиент.** Токен идёт из браузера в Next по HTTP loopback, rate-limit и аудита нет, публиковать панель в сеть нельзя (это честно написано в `RUNNING.md`). Для удалённого доступа нужен именно HTTP JSON-RPC из §10.5 с bearer-токеном, CIDR и лимитом попыток. В demo-режиме cookie с произвольным значением не валидируется как UUID (битый cookie даёт общую ошибку).
13. **Тесты.** Покрыты только `timeutil` и `Store`; нет тестов на сокет/CLI/доставку/аудит-finish и на веб-панель. В плане — пирамида из unit/integration/security-тестов.

## С чего продолжить

1. **Зафиксировать базу.** Взять план Этапа 1 (`docs/superpowers/plans/2026-12-19-local-assistant-stage1.md`) как источник истины и перенести полезные идеи среза (generation-дедупликация outbox, reconcile-цикл, audit) в его структуру: `config/`, `store/` с полной схемой §6.2, `rpc.py`, `channels/`, `outbox_sender.py`, `api.py`, `daemon.py`. Альтернатива — переписать спеку/план под текущий срез, но это хуже: план уже учитывает безопасность и Этапы 2–6.
2. **Порядок задач по плану:**
   - Tasks 1–3: каркас, пути/время, `policy.yaml` (pydantic, валидация, reload), миграции полной схемы + `MetaRepo`/`AuditLogger`.
   - Tasks 4–7: типизированные репозитории, `Scheduler` с `DueHandler`, `ReminderService` (misfire, snooze, кнопки), `OutboxSender` с ретраями/backoff и транспортами, `DesktopChannel`.
   - Tasks 8–12: JSON-RPC dispatcher и Unix-сервер по контракту, HTTP-сервер с bearer-токеном/CIDR/rate-limit, Telegram (allowlist, команды, callback-кнопки), API-методы (`system.status`, `reminders.*`, `config.reload`, `doctor`).
   - Tasks 13–15: логирование, housekeeping, жизненный цикл демона и startup reconciliation, CLI.
3. **Параллельно мелкие фиксы из P0:** порядок остановки демона, очередь действий в веб-UI, lockfile/`npm install`, ленивый импорт БД для режима сокета, вынос dev-кредов в env, решение по лимиту текста и `after 0s`.
4. **После готовности Python-ядра:** переключить Next.js-панель на HTTP JSON-RPC из §10.5 (или оставить её отдельным демо-стендом); убрать дублирующее хранилище в PostgreSQL для боевого режима; добавить тесты для веб-части и пройти Definition of Done из плана.

## Проверка сейчас

- `PYTHONPATH=src python3 -m unittest discover -s tests -v` — 4 теста, OK.
- TypeScript/Next.js сборка и `npm`-проверки не запускались (нет lock-файла и установленных зависимостей в репозитории).
