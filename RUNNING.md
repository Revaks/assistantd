# Запуск веб-стенда Этапа 1

`assistantd` — локальный автономный ассистент. Python-демон живёт в `src/assistantd/`, этот каталог — веб-панель + встроенное эталонное ядро на TypeScript, которое повторяет контракты Этапа 1 из плана (`docs/superpowers/plans/2026-12-19-local-assistant-stage1.md`).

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
npm test        # Vitest: 22 selftest-кейса, HTTP API /api/rpc, policy, редакция секретов, snooze-outbox
```

`npm test` не требует PostgreSQL и сети: ядро стенда поднимается на `MemoryStore`, HTTP-маршрут вызывается напрямую как функция, а `tests/web/setup.ts` на каждый тест сбрасывает `DATABASE_URL` и `ASSISTANTD_*`, чтобы окружение shell не влияло.

## Режимы

| Режим | Состояние | Включение |
|-------|-----------|-----------|
| Встроенное ядро (стенд) | PostgreSQL при `DATABASE_URL`, иначе память | по умолчанию |
| Демон (Unix-сокет) | напоминания и outbox — в SQLite демона; PostgreSQL не используется | `ASSISTANTD_SOCKET=/run/user/1000/assistantd/control.sock` + `ASSISTANTD_WEB_TOKEN` (≥ 32 символов) |

В режиме демона проверка `ASSISTANTD_WEB_TOKEN` fail-closed: если переменная не задана или короче 32 символов, вызовы панели отклоняются. Встроенное хранилище в этом режиме держит только policy и аудит HTTP-панели.

Токен веб-панели вводится в разделе «Конфиг» / «Режим демона» и хранится только в памяти вкладки; сервер сравнивает его через `timingSafeEqual`.

## Доступ и безопасность

* Панель (`/`, `/api/control`, `/api/events`) по умолчанию доступна только с loopback. Удалённый доступ к панели — только явным `ASSISTANTD_ALLOW_REMOTE_PANEL=1`; для удалённого управления предназначен HTTP API `/api/rpc`.
* `POST /api/rpc` — сетевой JSON-RPC 2.0 из §10.5. По умолчанию выключен (`network.http.enabled=false`); включается через `config.apply`/policy. Аутентификация — `Authorization: Bearer <token>`; токен берётся из `ASSISTANTD_API_TOKEN` или генерируется ядром и выдаётся только loopback-панели методом `system.api_token`.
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

## Чего здесь сознательно нет

* Telegram — в веб-стенде только исходящая доставка `sendMessage` и проверка `getMe` в `doctor`; входящий polling, команды и callback-кнопки реализованы в Python-демоне (`src/assistantd/`).
* `run_script` / `systemctl` / песочница остаются за рамками стенда: веб-стенд не выполняет shell; `sd_notify` и systemd watchdog есть в Python-демоне.
* Браузерных тестов UI нет: ядро и HTTP-маршруты покрыты Vitest (`npm test`), а 22 selftest-кейса по-прежнему запускаются и в панели (раздел «Система»), и через RPC `system.selftest`.
* Панель не публикуется в сеть: HTTP API по умолчанию выключен, панель ограничена loopback.

## Что дальше

Проект развивается по спецификации и плану:

- [Дизайн и спецификация](docs/superpowers/specs/2026-12-19-local-assistant-design.md)
- [План реализации — Этап 1](docs/superpowers/plans/2026-12-19-local-assistant-stage1.md)
- [Статус веб-стенда и замечания](docs/STAGE1-WEB-STATUS.md)

Управление Python-демоном — через CLI `assistant` (Unix-сокет) и его HTTP JSON-RPC (`network.http`, по умолчанию выключен), см. раздел «Python-демон» выше.
