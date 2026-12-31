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

В режиме демона панель проксирует в Python-демон методы `reminders.*`, `monitors.list|get`, `rules.list|enable|disable`, `runs.list|get`, `jobs.list|get|run`, `outbox.list|retry`, `audit.list|tail`, `config.get|apply|reload`, `housekeeping.run`, `system.status|fault|simulate|alert|methods|paths|api_token`, `llm.status|ask|propose_config`, `doctor` (allowlist — `DAEMON_METHODS` в `src/core/daemon.ts`). Параметры и ответы адаптируются: `reminders.list` принимает `status` (кроме `all`), `limit` и `search` применяются на стороне панели; `after` → `in` (и для `reminders.snooze` тоже); `id`/`minutes` приводятся к целым, как во встроенном ядре; `at` в прошлом отклоняется (паритет с ядром; часы панели и демона предполагаются синхронными — одна машина); ответы `reminders.add`/`reminders.list` переводятся в `dueAt`/`createdBy`/`snoozeCount` (`done`/`snooze`/`cancel` возвращают `{ok: true}` как есть), `outbox.*`/`audit.*` — в camelCase-строки панели, `doctor` `{checks: [...]}` → массив, `system.status` → снимок панели (включая `outbox_dead`/`outbox_sent` и `faults`), `config.reload/apply` → `{reloaded, config_hash, hash}`. Ошибки Python `-32002`/`-32003` (invalid state / config) сохраняют код и получают в панели подписи `INVALID_STATE`/`CONFIG_ERROR`. Не проксируются только стендовые `events.list`, `system.probe`, `system.shutdown` — панель отвечает `-32601` с явным текстом. `system.selftest` выполняется локально (проверка TS-ядра панели). SSE-событий от Python-демона нет, поэтому в режиме демона панель опрашивает статус и списки каждые 5 с.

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

Полная инструкция установки с нуля, диагностики, sandbox/sudoers, HTTP/Tailscale Serve, восстановления и приёмки: [этап 6 — hardening](docs/STAGE6-HARDENING.md).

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

* конфиг: `$XDG_CONFIG_HOME/assistantd/` (по умолчанию `~/.config/assistantd/`): `policy.yaml`, `monitors.yaml`, `rules.yaml` (необязательны; без них мониторов/правил нет); токены — `secrets/api_token` и `secrets/telegram_token`, оба 0600;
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
.venv/bin/assistant monitors
.venv/bin/assistant rules
.venv/bin/assistant rules enable disk-cleanup
.venv/bin/assistant rules disable disk-cleanup
.venv/bin/assistant runs [ID] [--limit N]
.venv/bin/assistant audit [--limit N]
.venv/bin/assistant reload
.venv/bin/assistant doctor
```

Telegram-команды состояния: `/status`, `/reminders`, `/monitors`, `/rules` (`/rules enable|disable <id>`), `/runs [n]`, `/help`. Ручное управление из Telegram (спека §10.2, уровни 2–3; секция `telegram.manual` в `policy.yaml`):

* `/run <имя> [аргументы…]` — запуск allowlist-скрипта из `policy.scripts` или job из `jobs.yaml` (скрипты приоритетнее jobs; аргументы разбираются `shlex.split(posix=True)` без shell, ≤ 32 аргументов по 4096 символов; jobs аргументы не принимают); `/sh <команда>` — произвольная shell-команда, только при `telegram.manual.shell.enabled: true` (по умолчанию выключена: `timeout: 60s`, `max_output: 4096`).
* Если коды доступа выключены, по умолчанию (`telegram.manual.confirm: true`) обе команды требуют подтверждения inline-кнопками «✅ Выполнить» / «❌ Отмена» (`manual:approve:<id>` / `manual:deny:<id>`, срок `defaults.confirmation_timeout` = 10m); кнопка принимается только тем же `user_id` в том же личном чате, повторный клик/approve после истечения не запускают команду повторно. `confirm: false` запускает сразу (всё равно с аудитом `requested`).
* Исполнение — от пользователя, без sudo: `systemd-run --user --quiet --pipe --wait --collect --unit=assistantd-manual-<id>` с `NoNewPrivileges=yes`, `PrivateTmp=yes`, `RuntimeMaxSec=<N>s` (для `/run` — плюс `ProtectSystem=strict`, `ReadWritePaths`, `MemoryMax`, `CPUQuota` из песочницы скрипта; для `/sh` — без `ProtectSystem`, рабочий каталог — домашний). Имя юнита сохраняется в payload подтверждения; при таймауте, отмене, остановке демона и стартовой сверке после его падения юнит останавливается (`systemctl --user kill --signal=SIGKILL` + `stop`). Аргументы и текст команды идут после `--`; вывод каждого потока сохраняется хвостом (`/sh` — до `max_output` байт, `/run` — до `defaults.step_max_output_bytes`) и приходит в чат с пометкой об обрезке.
* `defaults.dry_run: true` блокирует `/run` и `/sh` (аудит `denied`, detail `dry_run`); не больше 8 ожидающих подтверждений на пользователя и не больше 4 одновременно исполняемых ручных команд. Аудит: `manual.run_script`, `manual.run_job`, `manual.shell` с `actor = user`/`actor_id` = Telegram user_id; аргументы/команда — с редакцией секретов (`***`), сам payload подтверждения в БД — точный. При старте просроченные `pending` и незавершённые `approved` подтверждения переводятся в `expired` (сообщение «исполнение прервано рестартом, результат неизвестен») и не перезапускаются; просроченные подтверждения гасятся watchdog-циклом.

### Коды доступа к ручным командам Telegram

По умолчанию проверка кодов выключена. Чтобы включить её, добавьте в `policy.yaml`:

```yaml
telegram:
  allowed_user_ids: [YOUR_TELEGRAM_USER_ID]
  manual:
    otp:
      enabled: true
    shell:
      enabled: true  # только если нужен /sh
```

Примените политику через `assistant reload`. Ограничения `defaults.dry_run` и `shell.enabled` продолжают действовать; не отключайте dry-run и не включайте shell, пока не готовы выполнять команды. Выпускайте коды только в доверенном терминале на сервере:

```sh
assistant otp generate --count 5 --uses 30 --ttl 24h --label personal
assistant otp list
assistant otp status
assistant otp revoke 1
```

Сохраните выданные коды: они показываются один раз. В базе хранятся хеши. Неиспользованный код бессрочен; после первого успешного принятия команды он действует до истечения срока или лимита применений. Использование списывается при принятии, даже если последующий запуск завершится ошибкой. Синтаксис: `/sh КОД uptime` или `/run КОД имя-скрипта аргументы`. Код вводится с дефисами или без, регистр не важен. После пяти неверных попыток за 10 минут доступ блокируется на 10 минут для этого пользователя. Выданные ранее кнопки подтверждения не обходят проверку кода.

Бот пытается удалить сообщение с кодом, но Telegram может отказать: проверьте историю чата. Код, отправленный через Telegram, доступен в сообщении до удаления и может быть перехвачен при компрометации аккаунта; повторно используемый код не является одноразовым вторым фактором. При подозрении на утечку отзовите его. Код не защищает от доступа к тому же Unix-пользователю сервера или от использования других каналов управления, например HTTP API.

Когда проверка кодов включена, запуск jobs через LLM отключён: используйте `/run` с кодом. Другие инструменты LLM и изменения конфигурации остаются под управлением своих политик и подтверждений.

## Мониторинг (monitors.yaml)

Файл `monitors.yaml` лежит рядом с `policy.yaml`; если его нет — мониторов нет. Каждый монитор проверяется по расписанию в общем планировщике (проверки идут параллельно, не более 8 одновременно); изменения подхватываются `config.reload` / `SIGHUP` и через API/CLI `reload`.

Общие поля монитора:

| поле | по умолчанию | смысл |
|------|--------------|-------|
| `id` | — | `^[a-z][a-z0-9_-]{1,63}$`, уникален |
| `type` | — | один из 14 типов ниже |
| `params` | — | параметры типа (лишние поля запрещены); можно опустить, если все поля параметров имеют значения по умолчанию (`load`, `temperature`, `systemd_failed`, `journal_errors`, `battery`, `tailscale_status`, `ups_nut`) |
| `thresholds` | — | `{warn, crit}` для числовых типов (для `file_age` — длительности `26h`, `50h`) |
| `interval` | `defaults.monitor_interval` (`60s`) | период проверки |
| `timeout` | `defaults.monitor_timeout` (`5s`) | таймаут одной проверки (команда/HTTP-запрос/вся проверка) |
| `debounce` | `0s` | сколько целевой уровень должен держаться до перехода |
| `hysteresis` | `0` | зона возврата из `warn`/`crit` (в единицах значения; для `file_age` — секунды) |
| `repeat_every` | `defaults.monitor_repeat_every` (`6h`) | повтор алерта, пока статус `warn|crit|unknown`; `0s` — без повторов |
| `alert` | `true` | `false` — переходы пишутся в события, но встроенные уведомления не отправляются |

Типы проверок:

| type | params | значение | thresholds |
|------|--------|----------|------------|
| `disk_usage` | `path` | % занято (`used/total`) | `warn ≤ crit` |
| `memory` | `kind: used_percent \| swap_used_percent` | % | `warn ≤ crit` |
| `load` | `period: 1m \| 5m \| 15m` (1m) | load average | `warn ≤ crit` |
| `temperature` | `chip?`, `sensor?` | максимум °C по подходящим сенсорам | `warn ≤ crit` |
| `systemd_failed` | `scope: system \| user` (`system`) | число упавших юнитов (все типы), список в `details.units` | `warn ≤ crit` |
| `service_active` | `unit`, `scope` | `ok` если `active`, иначе `crit` | не используются |
| `journal_errors` | `unit?`, `scope`, `window` (5m), `priority` (`err`) | число записей priority ≤ указанного за окно | `warn ≤ crit` |
| `http_check` | `url`, `expected_status` (200) | `ok` если код совпал, иначе `crit`; `latency_ms` в details | не используются |
| `tcp_check` | `host`, `port` | `ok` если TCP-соединение установлено, иначе `crit` | не используются |
| `battery` | — | заряд % | `warn ≥ crit` |
| `file_age` | `path` | секунды с `mtime`; отсутствие файла → `crit`, `details.error = "missing"` | `warn ≤ crit`, длительности |
| `tailscale_status` | `required_peers?: [имя или IP]` | `ok` если `BackendState = Running` и все пиры `Online`; иначе `crit`; в details `backend_state`, `offline_peers` | не используются |
| `ping_check` | `host`, `count?` (1), `timeout?` (2s) | `ok` если ≥ 1 ICMP-ответ; `latency_ms` в details; общий `timeout` монитора должен покрывать `(count−1)·1s + params.timeout` (иначе таймаут проверки → `unknown`) | не используются |
| `ups_nut` | `ups?` (`ups`), `host?` (`127.0.0.1`), `port?` | `upsc <ups>@<host>[:<port>]` без shell; заряд `battery.charge` % (или пусто, если ИБП его не отдаёт); статус по токенам `ups.status`: `OB`/`LB`/`FSD`/`OFF` → `crit`, `RB`/`OVER`/`DISCHRG` → `warn`, `OL` → `ok`; в details `status`, `status_flags`, `unknown_flags`, `charge`, `load`, `voltage` | опционально, `warn ≥ crit` (заряд) |

Поведение:

- **Пороги и гистерезис**: для higher_is_worse `warn ≤ crit`, для `battery` `warn ≥ crit`; при равенстве порогов `warn` недостижим (сразу `crit`). Из `ok`/`unknown` уровни считаются по обычным порогам; из `warn`/`crit` — с гистерезисом: например, для диска `hysteresis: 2` при `crit: 95` остаёмся в `crit`, пока значение ≥ 93, затем `warn`, пока значение > 83, и только ≤ 83 возвращаемся в `ok`.
- **Дебаунс**: если целевой уровень отличается от текущего (в том числе когда текущий `unknown`), при `debounce > 0` хранятся `pending_status`/`pending_since`; переход происходит, только если цель не менялась `debounce`. Кандидат хранится в `monitor_state` и переживает рестарт; ошибка проверки ниже порога `unknown` кандидата не сбрасывает (сбрасывает смена целевого уровня или переход в `unknown` после `monitor_max_consecutive_errors` ошибок).
- **Ошибки**: исключение или таймаут → `error`: `consecutive_errors += 1`, `last_error`; после `defaults.monitor_max_consecutive_errors` (3) ошибок подряд и статусе не `unknown` — переход в `unknown` (событие + критический алерт). Успешная проверка обнуляет счётчик и возвращает из `unknown`.
- **События и алерты**: переход пишет `monitor.state_changed` в `events` (`{monitor_id, previous_state, state, value, summary, details, ts}`) и в той же транзакции ставит уведомление в outbox: `warn → warning`, `crit|unknown → critical`, `ok → info` («восстановлено»); текст содержит id, состояние, summary и значение. Пока статус `warn|crit|unknown`, уведомление повторяется каждые `repeat_every` (`last_notified_at`, `last_notified_level` в `monitor_state`). Если включённых каналов нет, событие пишется, состояние обновляется, но уведомление не создаётся.
- **Старт и reload**: при старте все мониторы ставятся на немедленную проверку (кандидаты дебаунса восстанавливаются из БД; проверки идут фоновыми задачами и не задерживают напоминания). Мониторы с тем же `id` и `type` сохраняют состояние и расписание; новый `id` начинает с чистого состояния; изменённый `type` сбрасывает состояние с аудитом `monitor.reset` (устаревшая строка состояния без записи типа считается соответствующей текущему типу — кандидат дебаунса сохраняется); удалённые удаляются из `monitor_state` (аудит `monitor.removed`), история `events` остаётся до retention.
- **Сеть/система**: `tailscale_status` запускает `network.tailscale.bin status --json` (по умолчанию `tailscale`), без shell; ненулевой код/невалидный JSON → `error` → `unknown`, состояния `Stopped`/`NeedsLogin`/`NeedsMachineAuth` → `crit`; имена пиров сравниваются точно с `HostName`, `DNSName` без завершающей точки или tailnet IP. `ping_check` запускает `ping -n -c <count> -W <секунды> -- <host>`; если сокет недоступен по правам — `error` → `unknown` с подсказкой в `details.hint` использовать `tcp_check`. `journal_errors` с системным scope читает `journalctl --system` (с `--user` для scope `user`) без `--quiet`: любое непустое stderr при коде выхода 0 считается ошибкой проверки → `unknown`, а не нулём ошибок (fail-closed: подсказка «not seeing messages…» из-за отсутствия групп `systemd-journal`/`adm`, отсутствие системного журнала, предупреждения о повреждённых/усечённых journal-файлах и т.п.); `temperature`/`battery` при отсутствии доступа к сенсорам также уходят в `error` → `unknown`. `ups_nut` запускает `upsc <ups>@<host>[:<port>]` без shell: `ups.status` разбирается по токенам (`OB`/`LB`/`FSD`/`OFF` → `crit`, `RB`/`OVER`/`DISCHRG` → `warn`, `OL`/`CHR` → `ok`, неизвестные токены попадают в `details.unknown_flags`), а `battery.charge` при заданных `thresholds` может только ухудшить статус (`OB` остаётся `crit` даже при 100% заряда); ненулевой код/пустой вывод/отсутствие `ups.status` → `error` → `unknown`.
- **Просмотр**: `assistant monitors` (строки `id [status] value=… error=…`), RPC `monitors.list` / `monitors.get {id}`, Telegram `/monitors`. `system.status` считает `active_alerts` как число мониторов в `warn|crit|unknown`.
- **Doctor**: если в `monitors.yaml` есть `journal_errors`, `temperature`/`battery`, `ping_check`, `tailscale_status`, `ups_nut`, к обычным проверкам добавляются `journal` (доступ к journalctl `--system`/`--user`, в том числе по stderr-предупреждению), `sensors` (сенсоры температуры/батареи), `ping` (запуск ping на loopback), `tailscale` (CLI и `BackendState`) и `ups_nut` (наличие `upsc` и опрос каждого настроенного ИБП). Секреты в summary/деталях/URL (ключи вида `api_key=…`, `refresh_token=…`, `client_secret=…`, `password=…`, `token=…`, `secret=…`, `Authorization: Basic/Bearer …`, userinfo в URL и т.п.) редактируются (`***`); обычные id мониторов, пути и имена юнитов в summary/деталях/параметрах/выдаче сохраняются (в сырых текстах ошибок внешних команд длинные токеноподобные подстроки могут редактироваться).
- **Зависимости**: `psutil` и `httpx` входят в зависимости пакета; `journalctl`, `ping`, `tailscale` и `upsc` (NUT) вызываются без shell из `PATH` (для tailscale путь настраивается `network.tailscale.bin`).

## Правила и автореакции (rules.yaml)

Файл `rules.yaml` лежит рядом с `policy.yaml`; если его нет — правил нет. Правила перебираются в порядке загрузки. Событие — `monitor.state_changed`; `when.match` требует точного равенства JSON-значений (булево не равно числу, вложенные `details` сравниваются рекурсивно).

```yaml
rules:
  - id: disk-cleanup
    mode: auto                      # auto | confirm | dry_run
    when:
      event: monitor.state_changed
      match: {monitor_id: disk-root, state: crit}
    limits: {max_runs: 2, per: 1h, max_consecutive_failures: 3}
    timeout: 10m                    # общий таймаут цепочки (по умолчанию defaults.chain_timeout)
    steps:
      - name: notify-start
        tool: notify
        args: {severity: warning, text: "Диск {event.value}% — запускаю очистку"}
      - name: cleanup
        tool: run_script
        args: {name: cleanup, timeout: 120s}
      - name: notify-done
        tool: notify
        args: {text: "Очистка завершена (код {steps.cleanup.exit_code})"}
```

Скрипт `cleanup` из примера должен быть описан в `policy.yaml` (иначе загрузка правил вернёт `unknown script 'cleanup'`):

```yaml
scripts:
  cleanup:
    path: scripts/cleanup.sh
    timeout: 120s
    sandbox:
      read_write_paths: ["/tmp"]
      memory_max: 256M
      cpu_quota: "50%"
```

Поля правила: `enabled` (true), `mode` (auto), `when.event` (`monitor.state_changed`), `when.match` (поля события: `monitor_id`, `state`, `previous_state`, `value`, `summary`, `details`, `ts`), `limits` (`max_runs` из `defaults.rule_max_runs`=5, `per` из `defaults.rule_per`=1h, `max_consecutive_failures` из `defaults.rule_max_consecutive_failures`=3), `timeout` (из `defaults.chain_timeout`=10m), `steps` (1..20). `id` — `^[a-z][a-z0-9_-]{1,63}$`, уникален. Шаги: `name?` (`^[a-z][a-z0-9_-]*$`, уникально; без имени — `step_1`, `step_2`, …), `tool`, `args`, `on_error: stop|continue` (stop). Длительности в `policy.yaml` ограничены 10 годами.

Шаблоны `args` (проверяются при загрузке, при выполнении ошибка рендера = ошибка шага; фигурные скобки в литералах не используются, format specs/conversions запрещены):
- `{event.<поле>}` — поле события; словари (например, `{event.details}`) подставляются детерминированным JSON;
- `{definition.id}`, `{definition.type}` (`rule`);
- `{steps.<имя>.<поле>}` — только для более ранних шагов; поля `status`, `exit_code`, `stdout_tail`, `stderr_tail`, `error`, `duration_ms`.

Инструменты:
- `notify`: `text` (обязателен, обрезается до 4096 символов), `severity: info|warning|critical` (info), `channels?: [telegram, desktop]` (по умолчанию все включённые). Только ставит запись в outbox; ошибка канала не делает шаг failed.
- `run_script`: `name` (обязателен, из `policy.scripts`), `args?` (≤ 32 строк, каждая ≤ 4096 символов), `timeout?` (≤ `policy.scripts.<name>.timeout`). Запуск через `systemd-run --user` в песочнице скрипта (`NoNewPrivileges=yes`, `PrivateTmp=yes`, `ProtectSystem=strict`, `ReadWritePaths`, `MemoryMax`, `CPUQuota`, `RuntimeMaxSec`), рабочий каталог — каталог скрипта; хвосты stdout/stderr сохраняются до `defaults.step_max_output_bytes`; ненулевой код/таймаут — ошибка шага. `PrivateTmp=yes` скрывает системные `/tmp` и `/var/tmp` внутри юнита, поэтому каталог конфигурации и скрипты не должны лежать под ними (иначе `systemd-run` завершится ошибкой 226/NAMESPACE).
- `systemctl`: `unit`, `action: start|stop|restart`, `scope?: system|user` (system). Пара `(unit, action, scope)` обязана быть в `policy.systemctl`; при `sudo: true` выполняется `sudo -n /usr/bin/systemctl <action> <unit>` (для `scope: user` — `systemctl --user`), нужен узкий sudoers-файл, например:
  ```
  assistant ALL=(root) NOPASSWD: /usr/bin/systemctl restart nginx.service, /usr/bin/systemctl start nginx.service
  ```
  Неразрешённые скрипты/юниты отклоняются ещё при загрузке конфигурации; при reload, убравшем разрешение, шаг падает с ошибкой.

Обработка события:
1. Включённые правила с совпавшим `when.match` перебираются по порядку; проверки идут в порядке: breaker (`definition_state.disabled`), лимит частоты, дедупликация `rule:{id}:{event_id}`, уже активный run (`queued`/`running`).
2. Лимит — скользящее окно по `runs.started_at` (учитываются только реально запущенные runs; `dry_run` и `cancelled` не считаются). Превышение: запуск не создаётся, аудит `rule.rate_limited` (result `rate_limited`), одно warning-уведомление на окно (dedup по `rule_id` + начало окна и каналу).
3. `mode: dry_run` или `defaults.dry_run: true` — создаётся run `dry_run` и шаги `dry_run` с отрендеренными args, без выполнения и внешних действий; аудит `rule.dry_run`.
4. `mode: confirm` — создаётся `pending_confirmations` (`kind = rule`, `def_type = rule`) со сроком `defaults.confirmation_timeout` (10m), отпечатком правила `rule_hash` в payload и сообщением в Telegram с кнопками «✅ Выполнить»/«❌ Отмена» (`confirm:<id>:approve|deny`). Approve создаёт run `queued` после перепроверки: правило ещё существует/включено и не изменилось после запроса (смена шагов или `mode` даёт `denied`/`rule_changed` — запросите подтверждение заново), не отключено breaker, нет дубликата, не превышен лимит частоты и нет уже активного run этого правила; если включён `defaults.dry_run` — создаётся `dry_run`. `resolved_at` у `approved` остаётся NULL до завершения run (executor выставляет его атомарно с фиксацией результата; для мгновенного `dry_run` — сразу). Deny/истечение/недоступность Telegram/отказ при approve создают run `cancelled` и аудит. Просроченные `pending` гасятся при нажатии, при входящих обновлениях Telegram, при старте и watchdog-циклом; активные `approved` с идущим run эти проверки не трогают. Если Telegram не настроен — fail-closed: `cancelled` + аудит `rule.confirm_unavailable`.
5. `mode: auto` — создаётся run `queued` с закреплённым `rule_hash`; executor забирает его из FIFO-очереди (пул 4 воркера).

Выполнение: перед каждым шагом рендерятся args; шаг пишет строку в `run_steps` и запись в `audit_log` (actor `rule`, actor_id = id правила, action `rule.<tool>`, run_id). Перед началом run executor заново сверяет текущие конфигурацию и policy: закреплённый `rule_hash` не совпал с текущим определением (reload после постановки в очередь, включая подтверждённый run) — `cancelled`, error `rule changed`, аудит `rule.rule_changed` (detail `rule_changed`), шаги не создаются; `defaults.dry_run` или `mode: dry_run` превращают queued run в `dry_run` (рендер шагов, без действий и уведомлений, `started_at` очищается); правило, выключенное в `rules.yaml`, отменяет run (`cancelled`, error `rule disabled`, аудит `rule.disabled_skip`); открытый breaker — `cancelled`, error `breaker_open`, аудит `rule.breaker_open`; связанное подтверждение при этом получает `resolved_at`. `on_error: stop` — оставшиеся шаги `skipped`, run `failed`; `on_error: continue` — выполнение продолжается, run `failed`, если упал хотя бы один шаг. Общий таймаут (включая истёкший на границе шагов) прерывает активный шаг (для `run_script` юнит останавливается), остальные шаги `skipped`, run `failed` с `error = "timeout"` и учитывается breaker. Неожиданная ошибка воркера помечает run `failed` (`internal error: <тип>`), незавершённые шаги — `failed`, пишет аудит `rule.executor_error`, обновляет breaker и не убивает воркер; если полная запись аварии не удалась, выполняется минимальная фиксация `failed` с аудитом и логом. Run, бывший `queued`/`running` при падении/остановке демона, при старте помечается `interrupted` (шаги без завершения — `failed`/`interrupted`), отправляется алерт; подтверждение с таким run становится `expired` (`interrupted`) с аудитом и сообщением в чат; автоповтора нет.

Breaker: при `failed` `consecutive_failures += 1`, при `succeeded` — сброс в 0; при достижении `max_consecutive_failures` правило отключается (`definition_state.disabled = 1`, причина `consecutive_failures`), уходит critical-уведомление и аудит `rule.breaker_opened`; события по нему пропускаются с аудитом `rule.breaker_open`. Включить обратно может только `assistant rules enable <id>` / `/rules enable <id>` / API `rules.enable` (сбрасывает счётчик и disabled); reload конфигурации отключённое правило не включает. Если правило выключено в самом `rules.yaml` (`enabled: false`), команда включения отклоняется (API `-32002`, Telegram/CLI сообщают об ошибке) — нужно изменить `rules.yaml` и сделать reload. `rules disable` отключает правило вручную (причина `manual`).

Просмотр и управление:
- API: `rules.list`, `rules.enable {id}`, `rules.disable {id}`, `runs.list {limit?, def_type?, def_id?}`, `runs.get {id}` (со шагами), `audit.tail {limit?}` (новые сначала).
- CLI: `assistant rules [list]`, `assistant rules enable|disable <id>`, `assistant runs [ID] [--limit N]`, `assistant audit [--limit N]`.
- Telegram: `/rules` (`/rules enable|disable <id>`), `/runs [n]` (n от 1 до 30, по умолчанию 10).
- Статусы run: `queued`, `running`, `succeeded`, `failed`, `interrupted`, `dry_run`, `cancelled`; шагов: `succeeded`, `failed`, `skipped`, `dry_run`. Аудит: `rule.queued`, `rule.dry_run`, `rule.confirm_requested|approved|denied|expired|unavailable`, `rule.rate_limited`, `rule.breaker_open|opened`, `rule.disabled_skip`, `rule.rule_changed`, `rule.executor_error`, `rule.already_running`, `rule.dedup_skipped`, `rule.notify|run_script|systemctl`, `rule.enable|disable`.

## Jobs и цепочки по расписанию (jobs.yaml)

Рядом с `policy.yaml` может лежать `jobs.yaml` (отсутствует — заданий нет). Пример:

```yaml
jobs:
  - id: nightly-backup
    schedule: "0 3 * * *"            # cron, 5 полей, в таймзоне job
    timezone: Europe/Moscow          # system | IANA-имя
    misfire: run_once                # skip | run_once | catch_up_all
    timeout: 30m                     # необязательно: по умолчанию defaults.chain_timeout
    notify_on_failure: true
    enabled: true
    steps:
      - name: backup
        tool: run_script
        args: {name: backup_home, timeout: 30m}
      - name: notify-done
        tool: notify
        args: {text: "Бэкап завершён, код {steps.backup.exit_code}"}
```

- Шаги и инструменты — те же, что у правил; контекст шаблонов: `{event.job_id}`, `{event.trigger}` (`schedule|manual`), `{event.scheduled_for}`, `{steps.*}`, `{definition.*}`.
- Расписания: cron-строка из 5 полей (`croniter`, таймзона job); `{every: <длительность>}` — якорь в `definition_state.anchor_at` (на reload сохраняется, если расписание не изменилось, иначе сбрасывается); `{at: <ISO 8601>}` — одно срабатывание (без offset — в таймзоне job), после него `next = none` (job остаётся доступен для ручного запуска). Следующее срабатывание хранится в таблице `meta` и переживает рестарт.
- `timezone: system` использует правила системной таймзоны (в том числе `TZ`), а не текущий UTC-offset. Cron сохраняет местное время при переходе DST: несуществующая минута весной пропускается, повторная минута осенью выполняется один раз (при первом наступлении).
- **Misfire**: если срабатывание опоздало больше чем на `defaults.job_misfire_grace` (2m; демон не работал или loop спал), применяется политика job: `skip` — пропустить; `run_once` — один догоняющий запуск с `scheduled_for` последнего пропущенного; `catch_up_all` — пропущенные по порядку, не более `defaults.job_max_catch_up` (10), остальные пропускаются с аудитом. В пределах grace опоздание — обычное срабатывание.
- Перекрытие: пока предыдущий запуск того же job активен (`queued|running`), новое срабатывание и ручной запуск пропускаются/отклоняются с аудитом `job.overlap_skipped`; один job никогда не выполняется параллельно сам себе. Авторетраев нет. Каждый неуспешный run при `notify_on_failure: true` порождает одно warning-уведомление с id run и ошибкой. Breaker и rule-лимиты к jobs не применяются.
- Запуск и просмотр: `assistant jobs` / `assistant jobs run <id>`, API `jobs.list`, `jobs.get {id}`, `jobs.run {id}` (ручной run — `trigger_type = manual`, `scheduled_for = now`, без misfire-логики), Telegram `/run <id>` — сначала ищется скрипт в `policy.scripts`, затем job (аргументы для job не принимаются); для Telegram действует `telegram.manual.confirm` и аудит `manual.run_job`, сводка статуса run приходит в чат.

## LLM (Этап 5)

Включён только при `policy.llm.enabled: true` (по умолчанию выключен — демон работает без него полностью):

```yaml
llm:
  enabled: true
  base_url: "http://127.0.0.1:11434"   # локальная Ollama
  model: "qwen2.5:7b-instruct"
  timeout: 30s
  # think: false        # опционально: без дополнительного рассуждения, для поддерживаемых моделей
  # num_ctx: 8192       # опционально: размер контекста в токенах
  # num_predict: 1024   # опционально: предел генерации за один вызов
  max_tool_calls_per_request: 8
  confirm_mutating: true
```

- Клиент — HTTP к Ollama (`POST /api/chat` с `tools`); модель вызывается из Telegram (свободный текст, не слэш-команды) и CLI `assistant ask <текст…>`. История диалога — в памяти процесса, в БД не пишется.
- Инструменты — только типизированные (чтение состояния, напоминания, запуск job, предложение изменений конфигурации), те же схемы, что у control API и шагов правил. Каждый вызов проходит валидацию, policy и аудит с `actor = llm`. Shell, `/run`/`/sh` и прямые правки файлов LLM недоступны в принципе.
- При достижении `max_tool_calls_per_request` допускается только один завершающий запрос к модели без инструментов; новые вызовы отклоняются.
- При `confirm_mutating: true` (и `defaults.llm_confirm_mutating: true`) изменяющие вызовы требуют подтверждения inline-кнопкой в Telegram (`llm:approve|deny:<id>`); без подтверждения они отклоняются. Предложение изменения `policy/monitors/rules/jobs` валидируется как целый документ, показывается пользователю как полный diff и применяется только после подтверждения: атомарная запись YAML (0600) + reload. Если diff не помещается в одно сообщение Telegram (4096 единиц UTF-16 вместе с текстом подтверждения), предложение отклоняется — нужно предложить меньшее изменение. Если после создания предложения изменился любой из четырёх YAML-файлов, требуется новое предложение и подтверждение.
- При недоступной Ollama свободный текст получает понятный отказ («Ollama недоступен…»); слэш-команды Telegram, CLI и вся автоматика продолжают работать. Статус модели: `llm.status` по API.

## Чего здесь сознательно нет

* Дублирующее TS-ядро оставлено только для demo-режима (встроенное ядро) и локального `system.selftest`; в режиме демона состояние читается и меняется только через Python-демон. В daemon-режиме панель использует полный набор методов демона (`outbox.*`, `audit.*`, `config.get|apply`, `system.*`, `llm.*` и др.); не проксируются только стендовые `events.list`, `system.probe`, `system.shutdown`, а в ответах `reminders.*` демона нет полей `created_at/notified_at/generation` (панель показывает пустые значения) — см. `docs/STAGE1-WEB-STATUS.md`.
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
