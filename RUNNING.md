# Запуск assistantd: Python-демон и веб-панель

Обзор проекта и что уже реализовано — [README.md](README.md). Здесь — подробные инструкции по запуску и настройке.

`assistantd` — локальный автономный ассистент. Python-демон живёт в `src/assistantd/`, этот каталог — веб-панель и встроенное эталонное ядро на TypeScript для demo-режима (контракты Этапа 1 из плана `docs/superpowers/plans/2026-12-19-local-assistant-stage1.md`). Боевой режим панели — HTTP JSON-RPC Python-демона (`POST /rpc`); legacy Unix-сокет остаётся fallback.

## Требования

* Node.js 22.12+ (Vitest 5 требует `^22.12 || ^24 || >=26`)
* PostgreSQL — опционально. Без `DATABASE_URL` встроенное ядро работает в памяти процесса.

## Установка

```sh
npm ci
npx drizzle-kit push # только при наличии DATABASE_URL, см. .env.example
npm run build
npm run start -- -H 127.0.0.1 -p 3000
```

`npm run start` и `npm run dev` запускают `server.mjs`: он определяет реальный TCP peer IP (`req.socket.remoteAddress`) и передаёт его во внутренний заголовок, перезаписывая всё, что прислал клиент. `X-Forwarded-For` для CIDR-allowlist не используется.

Проверки разработки:

```sh
npx next typegen
npx tsc --noEmit
npm run lint
npm run build
npm test        # Vitest: 22 selftest-кейса, HTTP API /api/rpc, policy, редакция секретов, snooze-outbox, режим демона
```

`npm test` не требует PostgreSQL и внешней сети: ядро стенда поднимается на `MemoryStore`, HTTP-маршрут вызывается напрямую как функция, а `tests/web/setup.ts` на каждый тест сбрасывает `DATABASE_URL` и `ASSISTANTD_*`, чтобы окружение shell не влияло. Тесты режима демона (`tests/web/daemon.test.ts`) поднимают локальный фейковый HTTP-сервер на `127.0.0.1` и Unix-сокет во временном каталоге.

## Режимы

| Режим | Состояние | Включение |
|-------|-----------|-----------|
| Демон, HTTP JSON-RPC Python | SQLite Python-демона; PostgreSQL и TS-хранилище не используются | `ASSISTANTD_RPC_URL=http://127.0.0.1:8787` + `ASSISTANTD_RPC_TOKEN=<bearer-токен демона>` + `ASSISTANTD_WEB_TOKEN` (≥ 32 символов) |
| Демон, Unix-сокет (legacy fallback) | SQLite Python-демона | `ASSISTANTD_SOCKET=/run/user/1000/assistantd/control.sock` + `ASSISTANTD_WEB_TOKEN`; используется, только если `ASSISTANTD_RPC_URL` не задан |
| Встроенное ядро (demo-режим) | PostgreSQL при `DATABASE_URL`, иначе память процесса | по умолчанию (ни `ASSISTANTD_RPC_URL`, ни `ASSISTANTD_SOCKET`) |

`ASSISTANTD_RPC_URL` — адрес HTTP-сервера Python-демона (`network.http` в его `policy.yaml`: `enabled: true`, `bind: 127.0.0.1`, порт, `allowed_cidrs: ["127.0.0.1/32"]`, `token_file: secrets/api_token`). Панель добавляет к базовому URL путь `/rpc` (`POST /rpc`, заголовок `Authorization: Bearer <ASSISTANTD_RPC_TOKEN>`); полный URL с `/rpc` тоже принимается. Токен читается из `token_file` демона и задаётся на сервере панели — в браузер он не попадает.

В режиме демона панель проксирует в Python-демон методы `reminders.add|list|done|snooze|cancel`, `system.status`, `doctor`, `config.reload`. Параметры и ответы адаптируются: `reminders.list` принимает `status` (кроме `all`), `limit` и `search` применяются на стороне панели; `after` → `in` (и для `reminders.snooze` тоже); `id`/`minutes` приводятся к целым, как во встроенном ядре; `at` в прошлом отклоняется (паритет с ядром; часы панели и демона предполагаются синхронными — одна машина); ответы `reminders.add`/`reminders.list` переводятся в `dueAt`/`createdBy`/`snoozeCount` (`done`/`snooze`/`cancel` возвращают `{ok: true}` как есть), `doctor` `{checks: [...]}` → массив, `system.status` → снимок панели, `config.reload` → `{reloaded, config_hash, hash}`. Ошибки Python `-32002`/`-32003` (invalid state / config) сохраняют код и получают в панели подписи `INVALID_STATE`/`CONFIG_ERROR`. Остальные методы стенда (`outbox.list`, `outbox.retry`, `audit.list`, `config.get/apply`, `system.methods/paths/probe/fault/simulate/alert/shutdown/api_token`, `housekeeping.run`, `events.list`) Python-демон пока не предоставляет — панель отвечает `-32601` с явным текстом. `system.selftest` выполняется локально (проверка TS-ядра панели). SSE-событий от Python-демона нет, поэтому в режиме демона панель опрашивает статус и списки каждые 5 с.

В режиме демона проверка `ASSISTANTD_WEB_TOKEN` fail-closed: если переменная не задана или короче 32 символов, POST-вызовы панели (`/api/control`) отклоняются, а `GET /api/control` и SSR-загрузка страницы отдают только транспортные метаданные (`mode`, транспорт, URL/сокет) без данных демона — состояние, счётчики и config hash приходят лишь после ввода токена (панель передаёт его заголовком `x-assistantd-token`). Встроенное хранилище в этом режиме (память процесса) держит только policy и аудит HTTP-панели; список напоминаний в SSR-загрузке пуст — клиент получает его после ввода токена веб-панели.

Токен веб-панели вводится в разделе «Конфиг» / «Режим демона» и хранится только в памяти вкладки; сервер сравнивает его через `timingSafeEqual`.

## Доступ и безопасность

* Панель (`/`, `/api/control`, `/api/events`) по умолчанию доступна только с loopback. Удалённый доступ к панели — только явным `ASSISTANTD_ALLOW_REMOTE_PANEL=1`; для удалённого управления предназначен HTTP API `/api/rpc`.
* `POST /api/rpc` — сетевой JSON-RPC 2.0 из §10.5 для встроенного ядра (demo). По умолчанию выключен (`network.http.enabled=false`); включается через `config.apply`/policy. Аутентификация — `Authorization: Bearer <token>`; токен берётся из `ASSISTANTD_API_TOKEN` или генерируется ядром и выдаётся только loopback-панели методом `system.api_token`. В режиме демона сетевой API даёт сам Python-демон (`POST /rpc` на `network.http.bind:port` с его bearer-токеном из `network.http.token_file`).
* Ответы HTTP API: `401` без/с неверным токеном, `403` при IP вне `allowed_cidrs`, `429` после `max_failed_auth` неудачных попыток, `413` при теле больше 64 KiB. CIDR проверяется по реальному peer IP из `server.mjs`, поэтому подделка `X-Forwarded-For` не помогает.
* Тела запросов и параметры редактируются в аудите; значения токенов в аудит и ошибки не попадают.

Пример:

```sh
# получить токен из loopback-панели (нужна cookie сессии)
curl -s -c cookies.txt http://127.0.0.1:3000/api/control >/dev/null
curl -s -b cookies.txt -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"system.api_token","params":{}}' \
  http://127.0.0.1:3000/api/control

curl -s -X POST http://127.0.0.1:3000/api/rpc \
  -H 'authorization: Bearer <token>' \
  -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"reminders.add","params":{"text":"перерыв","in":"10m"}}'
```

Методы: `system.status`, `system.methods`, `system.paths`, `system.probe`, `system.api_token`, `system.selftest`, `system.fault`, `system.simulate`, `system.alert`, `system.shutdown`, `doctor`, `reminders.add|list|done|cancel|snooze`, `outbox.list|retry`, `audit.list`, `events.list`, `config.get|apply|reload`, `housekeeping.run`.

Коды JSON-RPC: `-32700` (parse), `-32600` (invalid request), `-32601` (method not found), `-32602` (invalid params), `-32603` (internal), `-32001` (not found), `-32002` (policy/authentication denied), `-32003` (transport unavailable).

## Python-демон (`assistantd`)

Установка из корня репозитория:

```sh
python3 -m venv .venv
.venv/bin/pip install -e .
mkdir -p ~/.local/bin
ln -sf "$PWD/.venv/bin/assistantd" ~/.local/bin/assistantd   # туда смотрит ExecStart юнита
```

После обновления пакета в уже созданном `.venv` выполните `.venv/bin/pip install -e .` заново: иначе
консольный скрипт `.venv/bin/assistantd` останется от прежней версии (модуль `python -m assistantd` новый
и так).

Пути (XDG):

* конфиг: `$XDG_CONFIG_HOME/assistantd/` (по умолчанию `~/.config/assistantd/`): `policy.yaml`; токены — `secrets/api_token` и `secrets/telegram_token`, оба 0600;
* данные: `$XDG_DATA_HOME/assistantd/state.db` (каталог 0700, файл 0600);
* сокет: `$XDG_RUNTIME_DIR/assistantd/control.sock` (каталог 0700, сокет 0600, подключаться может только тот же UID).

Запуск:

```sh
.venv/bin/assistantd run       # демон: JSON-логи в stdout, READY=1 / WATCHDOG=1 / STOPPING=1 в systemd
.venv/bin/assistantd version
```

Юнит systemd лежит в `systemd/assistantd.service` (`Type=notify`, `Restart=always`, `RestartSec=5`, `WatchdogSec=60`, `NoNewPrivileges=true`, `UMask=0077`); `ExecStart=%h/.local/bin/assistantd run`:

```sh
install -Dm644 systemd/assistantd.service ~/.config/systemd/user/assistantd.service
systemctl --user enable --now assistantd
loginctl enable-linger "$USER"   # запуск при загрузке без входа
```

`SIGTERM`/`SIGINT` — корректная остановка (`last_shutdown_clean = 1`), `SIGHUP` — перезагрузка конфигурации
(при ошибке остаётся прежняя и уходит критический алерт).

CLI (`assistant`) говорит с демоном через сокет; коды выхода: 0 — выполнено, 1 — демон отказал или недоступен, 2 — неверные аргументы:

```sh
.venv/bin/assistant status
.venv/bin/assistant remind "чай" --in 30m
.venv/bin/assistant remind "позвонить" --at 2026-12-20T09:00
.venv/bin/assistant reminders list [--status pending|notified|done|cancelled]
.venv/bin/assistant reminders done 3
.venv/bin/assistant reminders snooze 3 10
.venv/bin/assistant reminders cancel 3
.venv/bin/assistant reload
.venv/bin/assistant doctor
```

Ручное управление из Telegram (спека §10.2, уровни 2–3; секция `telegram.manual` в `policy.yaml`):

* `/run <имя> [аргументы…]` — запуск allowlist-скрипта из `policy.scripts` (скрипты приоритетнее jobs; аргументы разбираются `shlex.split(posix=True)` без shell, ≤ 32 аргументов по 4096 символов); `/sh <команда>` — произвольная shell-команда, только при `telegram.manual.shell.enabled: true` (по умолчанию выключена: `timeout: 60s`, `max_output: 4096`).
* По умолчанию (`telegram.manual.confirm: true`) обе команды требуют подтверждения inline-кнопками «✅ Выполнить» / «❌ Отмена» (`manual:approve:<id>` / `manual:deny:<id>`, срок `defaults.confirmation_timeout` = 10m); кнопка принимается только тем же `user_id` в том же личном чате, повторный клик/approve после истечения не запускают команду повторно. `confirm: false` запускает сразу (всё равно с аудитом `requested`).
* Исполнение — от пользователя, без sudo: `systemd-run --user --quiet --pipe --wait --collect --unit=assistantd-manual-<id>` с `NoNewPrivileges=yes`, `PrivateTmp=yes`, `RuntimeMaxSec=<N>s` (для `/run` — плюс `ProtectSystem=strict`, `ReadWritePaths`, `MemoryMax`, `CPUQuota` из песочницы скрипта; для `/sh` — без `ProtectSystem`, рабочий каталог — домашний). Имя юнита сохраняется в payload подтверждения; при таймауте, отмене, остановке демона и стартовой сверке после его падения юнит останавливается (`systemctl --user kill --signal=SIGKILL` + `stop`). Аргументы и текст команды идут после `--`; вывод каждого потока сохраняется хвостом (`/sh` — до `max_output` байт, `/run` — до `defaults.step_max_output_bytes`) и приходит в чат с пометкой об обрезке.
* `defaults.dry_run: true` блокирует `/run` и `/sh` (аудит `denied`, detail `dry_run`); не больше 8 ожидающих подтверждений на пользователя и не больше 4 одновременно исполняемых ручных команд. Аудит: `manual.run_script`, `manual.run_job`, `manual.shell` с `actor = user`/`actor_id` = Telegram user_id; аргументы/команда — с редакцией секретов (`***`), сам payload подтверждения в БД — точный. При старте просроченные `pending` и незавершённые `approved` подтверждения переводятся в `expired` (сообщение «исполнение прервано рестартом, результат неизвестен») и не перезапускаются; просроченные подтверждения гасятся watchdog-циклом.

## Чего здесь сознательно нет

* Дублирующее TS-ядро оставлено только для demo-режима (встроенное ядро) и локального `system.selftest`; в режиме демона состояние читается и меняется только через Python-демон. Полного паритета разделов «Исходящие», «Журнал» и редактора policy в daemon-режиме нет: для этого Python-демону нужны методы `outbox.list/retry`, `audit.list`, `config.get/apply`, `system.paths/probe/fault/simulate/alert/shutdown/api_token`, `housekeeping.run`, `events.list` и поля `created_at/notified_at/generation` в `reminders.*` (см. `docs/STAGE1-WEB-STATUS.md`).
* Telegram — в веб-стенде только исходящая доставка `sendMessage` и проверка `getMe` в `doctor`; входящий polling, команды и callback-кнопки реализованы в Python-демоне (`src/assistantd/`).
* `run_script` / `systemctl` / песочница остаются за рамками стенда: веб-стенд не выполняет shell; `sd_notify` и systemd watchdog есть в Python-демоне.
* Браузерных тестов UI нет: ядро и HTTP-маршруты покрыты Vitest (`npm test`), а 22 selftest-кейса по-прежнему запускаются и в панели (раздел «Система»), и через RPC `system.selftest`.
* Панель не публикуется в сеть: HTTP API по умолчанию выключен, панель ограничена loopback.

## Что дальше

Проект развивается по спецификации и плану:

- [Дизайн и спецификация](docs/superpowers/specs/2026-12-19-local-assistant-design.md)
- [План реализации — Этап 1](docs/superpowers/plans/2026-12-19-local-assistant-stage1.md)
- [Статус веб-стенда и замечания](docs/STAGE1-WEB-STATUS.md)

Управление Python-демоном — через CLI `assistant` (Unix-сокет) и его HTTP JSON-RPC (`network.http`, по умолчанию выключен), см. раздел «Python-демон» выше. Чтобы веб-панель работала через HTTP JSON-RPC демона: включите `network.http` в `policy.yaml` демона, положите токен (≥ 32 байт) в `secrets/api_token` (0600) и запустите панель с `ASSISTANTD_RPC_URL=http://127.0.0.1:8787`, `ASSISTANTD_RPC_TOKEN=<токен>` и `ASSISTANTD_WEB_TOKEN=<секрет панели ≥ 32 символов>`.
