# Локальный ассистент и автопомощник системы — дизайн

- Дата: 2026-12-19
- Статус: на ревью
- Рабочее имя: `assistantd` (демон и Python-пакет), CLI — `assistant`

## 1. Назначение и область

### 1.1. Цель

Личный локальный ассистент для Linux-машины с systemd, который:

- хранит напоминания и таймеры и доставляет их в Telegram и на рабочий стол;
- следит за состоянием системы по декларативным проверкам и шлёт алерты;
- автоматически реагирует на события по правилам (уведомление, запуск разрешённого скрипта, действие с разрешённым systemd-юнитом);
- на этапе 4 — запускает скрипты и цепочки по расписанию (jobs);
- на этапе 5 — понимает свободный текст и получает LLM-управленца, работающего через тот же типизированный API;
- работает в локальной сети и tailnet: сетевые проверки (Tailscale, ping, TCP/HTTP до LAN- и tailnet-хостов) и опциональный HTTP API для управления из LAN или через Tailscale Serve.

Управление удалённое — через Telegram-бота (исходящий long polling, без проброса портов) и опционально через HTTP API по локальной сети или tailnet; локальное — через CLI и десктопные уведомления. Критический путь (таймеры, мониторинг, правила, доставка) не зависит от LLM и Ollama.

### 1.2. Окружение

- Arch Linux, systemd, Python ≥ 3.12.
- Один пользователь; демон работает как user-сервис systemd с `loginctl enable-linger` (стартует при загрузке без входа в систему).
- Сеть: Telegram Bot API; локальная сеть и tailnet (Tailscale) — для сетевых проверок и опционального HTTP API; опционально Ollama на `127.0.0.1` (этап 5).
- Демон не запускается от root.

### 1.3. Этапы и границы

| Этап | Содержание | Входит в MVP |
|------|-----------|--------------|
| 1 | Каркас, конфиг, БД, планировщик, CLI, Telegram, desktop, напоминания, опциональный HTTP API (LAN/Tailscale) | да |
| 2 | Мониторинг и алерты (включая сетевые проверки `tailscale_status`, `ping_check`) | да |
| 3 | Правила, автореакции, политика, аудит, песочница | да |
| 4 | Jobs: скрипты и цепочки по расписанию | нет, следующий |
| 5 | LLM-интерфейс, затем LLM-управленец | нет, перспектива |
| 6 | Hardening, документация, нагрузочные и аварийные тесты | нет |

### 1.4. Вне рамок

- GUI и полноценный веб-интерфейс (опциональный HTTP API для внешних клиентов входит в рамки).
- Несколько пользователей и распределённый кластер. Управление другими машинами по SSH или собственными агентами не входит; мониторинг LAN- и tailnet-хостов сетевыми проверками входит.
- Голосовой ввод.
- Произвольный shell из чата (кроме явного opt-in `/sh`, уровни 2–3, §10.2) или от LLM; прямые правки crontab/systemd-юнитов кем-либо, кроме администратора вручную.
- Автоматическое применение изменений конфигурации, предложенных LLM, без подтверждения человека.
- Не-Linux ОС.

## 2. Термины

| Термин | Значение |
|--------|----------|
| Monitor | Декларативная проверка состояния системы (диск, память, сервис и т.п.). |
| State transition event | Событие смены состояния монитора: `monitor.state_changed`. |
| Rule | Правило: условие на событие + цепочка шагов + лимиты. |
| Job | Именованная цепочка шагов с триггером по расписанию или ручным запуском. |
| Chain / Step | Последовательность шагов (действий-инструментов); шаг — один вызов инструмента. |
| Tool | Типизированное действие: `notify`, `run_script`, `systemctl`. |
| Run | Один запуск цепочки (правила или job), сохраняемый в БД. |
| Reminder | Пользовательское напоминание с временем срабатывания. |
| Alert | Уведомление о переходе состояния монитора или о сбое. |
| Outbox | Очередь исходящих сообщений с ретраями и дедупликацией. |
| Actor | Инициатор действия: `rule`, `job`, `user`, `llm`, `system`. |
| Policy | Allowlist'ы, лимиты, таймауты, режимы подтверждения и dry-run. |
| LAN / tailnet | Локальная сеть машины / приватная сеть устройств Tailscale. |

## 3. Инварианты

1. LLM не участвует в критическом пути: таймеры, мониторинг, правила и доставка работают при недоступных Ollama и Telegram (сообщения копятся в outbox).
2. Планировщик, правила, проверки и лимиты — детерминированный код; LLM только предлагает вызовы типизированных инструментов.
3. Любое изменяющее действие выполняется только через инструмент, прошедший проверку policy, и фиксируется в `audit_log` — за исключением явного ручного управления из Telegram allowlisted-пользователем (уровни 2–3, §10.2), которое тоже проходит policy (allowlist/флаг), подтверждение (при `telegram.manual.confirm: true`) и аудит.
4. Единственный писатель в SQLite — демон. CLI работает через Unix-сокет. БД и сокет доступны только владельцу (0600 / 0700).
5. Конфигурация декларативна (YAML, `extra=forbid`), валидируется целиком; при ошибке reload остаётся last-known-good конфиг и отправляется алерт.
6. Никто, включая LLM-управленца, не пишет напрямую в crontab, systemd-юниты и файлы конфигурации в обход валидации и подтверждения. Ручной `/sh` из Telegram (уровень 3, `telegram.manual.shell.enabled: true`, по умолчанию выключен) — сознательное исключение для администратора-пользователя: команда исполняется от его имени, без sudo и с `NoNewPrivileges=yes`, с подтверждением inline-кнопкой по умолчанию.
7. Всё время внутри хранится в UTC (ISO 8601); локальная таймзона применяется только при разборе ввода и отображении.
8. Пропущенные таймеры и прерванные запуски обрабатываются по явным правилам (см. §9, §12), а не теряются молча.
9. Демон работает от пользователя; привилегированные действия — только через allowlist (скрипты пользователя и/или узкие sudoers-правила для `systemctl`). Ручные команды `/run` и `/sh` (уровни 2–3) исполняются от того же пользователя через `systemd-run --user`, без sudo и без повышения привилегий (`NoNewPrivileges=yes`).
10. Сетевой HTTP API по умолчанию выключен; при включении обязательны bearer-токен и непустой allowlist CIDR, наружу (WAN) доступ не публикуется и порты не пробрасываются. Рекомендуемый удалённый доступ — Tailscale Serve; Telegram-бот и сетевой API используют одну и ту же policy.

## 4. Архитектура

### 4.1. Компоненты

```
Telegram ──long polling──────┐
CLI ──JSON-RPC/Unix socket───┤
Tailscale Serve / LAN ──HTTP─┤ (опционально, bearer-токен)
Desktop (notify-send) ◄──────┼── assistantd (один процесс, asyncio)
                              │    ├─ channels: telegram, control_server, http_server, desktop
                              │    ├─ scheduler
                              │    ├─ monitors engine (disk, memory, ..., tailscale_status, ping_check)
                              │    ├─ rules engine
                              │    ├─ executor (tools: notify, run_script, systemctl)
                              │    ├─ policy + audit
                              │    ├─ outbox
                              │    └─ store (SQLite, единственный писатель)
Ollama (опционально) ◄────────┘    (этап 5, только NL-интерфейс)
systemd --user: assistantd.service
```

### 4.2. Процесс и systemd

- User-юнит `~/.config/systemd/user/assistantd.service`:
  - `Type=notify`, `ExecStart=<путь к assistantd> run`, `Restart=always`, `RestartSec=5`, `WatchdogSec=60`;
  - `Wants=network-online.target`, `After=network-online.target`.
- `loginctl enable-linger $USER` — запуск при загрузке без входа.
- Демон пишет `READY=1` после startup reconciliation (§12), затем `WATCHDOG=1` каждые 20 секунд из фоновой задачи event loop. Если loop завис больше 60 секунд, systemd перезапускает демон.
- Корректное завершение по `SIGTERM`/`SIGINT`: прекратить приём новых команд, остановить планировщик, отправить `STOPPING=1`, закрыть сокет, дождаться текущих шагов не дольше 10 секунд, остальное прервать. После чистого завершения в `meta.last_shutdown_clean = 1`.
- При первом запуске, если конфиг отсутствует, используются пустые списки monitors/rules/jobs и policy по умолчанию. Если конфиг присутствует и невалиден — демон завершается с ненулевым кодом и понятной ошибкой в journald.

### 4.3. Задачи asyncio и очереди

- `scheduler_task` — единый цикл дедлайнов (напоминания, проверки мониторов, расписания jobs). Спит до ближайшего срока по монотонным часам; после пробуждения пересчитывает сроки по wall clock (устойчиво к сну и переводу часов).
- `monitor_runner` — запускает проверки с таймаутом; блокирующие вызовы (`psutil`, файловые операции) уходят в `asyncio.to_thread`, внешние команды — в `create_subprocess_exec`; семафор на 8 одновременных проверок.
- `executor` — пул из 4 воркеров, выполняет цепочки; один и тот же job/rule не выполняется параллельно сам с собой (повторный запуск, пока активен предыдущий, пропускается, см. §8.1 и §5.5); длительность шага ограничена таймаутами.
- `telegram_task` — long polling, разбор команд и callback-кнопок; не блокирует остальные задачи.
- `outbox_task` — отправка исходящих сообщений с backoff и обработкой `429 retry_after`.
- `control_server` — JSON-RPC 2.0 поверх Unix-сокета (по одному JSON-объекту на строку).
- `http_task` — опциональный HTTP-сервер с тем же JSON-RPC 2.0 на `network.http.bind:port`; выключен по умолчанию; bearer-аутентификация, allowlist CIDR и лимит неудачных попыток (§10.5).
- `housekeeping_task` — раз в сутки чистит устаревшие записи (§6.4).
- Внутренняя шина событий — `asyncio.Queue`-подобный dispatcher: событие сначала сохраняется в `events`, затем доставляется подписчикам (rules engine) последовательно, чтобы сохранялся порядок.

### 4.4. Структура кода

```
src/assistantd/
  __main__.py        # assistantd run | version
  cli.py             # CLI `assistant`
  config/            # pydantic-модели, загрузка YAML, валидация, reload
  store/             # подключение SQLite, миграции, репозитории
  daemon.py          # composition root, жизненный цикл, сигналы, sd_notify
  bus.py             # шина событий
  scheduler.py       # дедлайны, триггеры, misfire
  monitors/          # база проверок и реализации checks
  rules/             # matcher, шаблоны, движок правил
  executor/          # очередь runs, выполнение цепочек, tools
  channels/          # telegram.py, desktop.py, control_server.py, http_server.py
  policy.py          # allowlist, лимиты, breaker, подтверждения
  outbox.py
  audit.py
  llm/               # этап 5
```

### 4.5. Стек и зависимости

- Python ≥ 3.12, asyncio; SQLite из стандартной библиотеки.
- Зависимости: pydantic v2 (конфиг и аргументы инструментов), PyYAML, aiogram 3.x (Telegram; приносит aiohttp, он же используется для `http_server`), httpx (клиент Ollama и `http_check`), croniter (cron-расписания), psutil (метрики памяти/температуры). Тесты: pytest, pytest-asyncio.

## 5. Конфигурация

### 5.1. Расположение и загрузка

- Каталог: `$XDG_CONFIG_HOME/assistantd/` (по умолчанию `~/.config/assistantd/`).
- Файлы: `policy.yaml`, `monitors.yaml`, `rules.yaml`, `jobs.yaml`, `scripts/`, `secrets/telegram_token` и `secrets/api_token` (оба 0600).
- Данные: `$XDG_DATA_HOME/assistantd/state.db` (по умолчанию `~/.local/share/assistantd/state.db`), каталог 0700, файл 0600.
- Сокет: `$XDG_RUNTIME_DIR/assistantd/control.sock` (каталог 0700, сокет 0600).
- Валидация: pydantic v2, `extra=forbid`, все ссылки между файлами проверяются (имя скрипта из rule/job существует в `policy.scripts`; allowlist `systemctl` содержит нужный юнит и действие; файлы скриптов существуют, исполняемы и лежат внутри каталога конфигурации; шаблоны ссылаются на существующие шаги).
- Reload: по `SIGHUP` или `config.reload`. Сначала валидируется весь новый набор; при успехе — атомарная замена, при ошибке — остаётся последний валидный конфиг, ошибка логируется и отправляется критический алерт (дедупликация по хэшу ошибки в течение часа).
- ID: `^[a-z][a-z0-9_-]{1,63}$`.
- Длительности: `<целое><единица>` где единица `s|m|h|d` (например, `30s`, `5m`, `1h`, `7d`). Временные метки — ISO 8601 с offset; при отсутствии offset для напоминания используется локальная таймзона системы.

### 5.2. policy.yaml

```yaml
telegram:
  allowed_user_ids: [100000001]     # пример; укажите свой Telegram user_id; обязателен, если канал включён
  manual:                           # ручное управление из Telegram (уровни 2–3, §10.2)
    confirm: true                   # inline-кнопка подтверждения для /run и /sh
    shell:
      enabled: false                # /sh <команда>: произвольный shell, по умолчанию выключен
      timeout: 60s
      max_output: 4096              # байт на поток (stdout/stderr)
desktop:
  enabled: true
network:
  http:
    enabled: false
    bind: 127.0.0.1
    port: 8787
    allowed_cidrs: ["127.0.0.1/32", "100.64.0.0/10", "192.168.0.0/16"]
    token_file: secrets/api_token
  tailscale:
    bin: tailscale
scripts:
  cleanup_tmp:
    path: scripts/cleanup_tmp.sh    # относительно каталога конфигурации
    timeout: 120s
    sandbox:
      read_write_paths: ["/tmp", "/var/tmp"]
      memory_max: 256M
      cpu_quota: "50%"
systemctl:
  - {unit: nginx.service, actions: [restart, start], scope: system, sudo: true}
  - {unit: tailscaled.service, actions: [restart, start], scope: system, sudo: true}
  - {unit: backup.service, actions: [restart], scope: user, sudo: false}
defaults:
  run_script_timeout: 120s
  systemctl_timeout: 30s
  chain_timeout: 10m
  step_max_output_bytes: 65536
  monitor_max_consecutive_errors: 3
  monitor_repeat_every: 6h
  monitor_interval: 60s
  monitor_timeout: 5s
  rule_max_runs: 5
  rule_per: 1h
  rule_max_consecutive_failures: 3
  confirmation_timeout: 10m
  job_misfire_grace: 2m
  job_max_catch_up: 10
  dry_run: false
  llm_confirm_mutating: true
retention:
  events_days: 30
  runs_days: 90
  audit_days: 180
  outbox_sent_days: 7
  processed_messages_days: 7
llm:                                # этап 5
  enabled: false
  base_url: http://127.0.0.1:11434
  model: qwen2.5:7b-instruct
  timeout: 30s
  max_tool_calls_per_request: 8
  confirm_mutating: true
```

Правила policy:
- Токен Telegram читается только из файла `secrets/telegram_token`; отсутствие файла или секции `telegram` отключает канал (напоминания доставляются только на рабочий стол). Токен не попадает в YAML, БД, логи и аудит.
- `scripts.<name>.path` резолвится относительно каталога конфигурации; выход за его пределы запрещён. Файл должен быть обычным исполняемым файлом.
- Песочница скрипта реализуется свойствами `systemd-run --user`: `NoNewPrivileges=yes`, `PrivateTmp=yes`, `ProtectSystem=strict`, а также настроенными `ReadWritePaths` (из `read_write_paths`), `MemoryMax`, `CPUQuota`, `RuntimeMaxSec`. Рабочий каталог — каталог скрипта. Процесс запускается без shell, массивом аргументов. Итоговая комбинация свойств проверяется интеграционным тестом на целевой системе.
- `systemctl` с `sudo: true` выполняется как `sudo -n /usr/bin/systemctl <action> <unit>`; администратор должен заранее установить соответствующее узкое правило sudoers (пример в §11.3). Без правила шаг падает с понятной ошибкой.
- `network.http` выключен по умолчанию. При `enabled: true` обязательны: непустой `allowed_cidrs`, существующий `token_file` с правами 0600 и токеном не короче 32 случайных байт (путь резолвится относительно каталога конфигурации, как у скриптов); иначе конфигурация невалидна. Подробности аутентификации и публикации — в §10.5.
- `network.tailscale.bin` — путь к CLI `tailscale` (по умолчанию `tailscale` в `PATH`), используется проверкой `tailscale_status`. Управление Tailscale — только через allowlist `systemctl` (например, `tailscaled.service`) или скрипты; отдельных привилегированных действий демон не выполняет.
- `telegram.manual` — необязательная секция ручного управления из Telegram (уровни 2–3, §10.2). Значения по умолчанию: `confirm: true`, `shell.enabled: false`, `shell.timeout: 60s`, `shell.max_output: 4096`. Границы: `shell.timeout` — от 1s до 10m, `shell.max_output` — от 64 до 65536 байт. `confirm: false` разрешает запуск без кнопки (всё равно с аудитом); `shell.enabled: true` включает `/sh <команда>`.
- Санитарные пределы ручного управления (все три вида: скрипт, job, shell): не больше 8 ожидающих (`status = 'pending'`) подтверждений на пользователя и не больше 4 одновременно исполняемых ручных команд (`status = 'approved' AND resolved_at IS NULL` либо запущенная задача); сверх — отказ без запуска, аудит `denied` (detail `too_many_pending` / `busy`) и сообщение в чат. При `defaults.dry_run: true` ручные команды не исполняются и подтверждения не создаются: ответ «dry_run включён», аудит `denied` (detail `dry_run`).
- Исполнение `/run <script>` и `/sh`: argv собирается списком, без shell: `systemd-run --user --quiet --pipe --wait --collect --unit=assistantd-manual-<id> [-p <свойство>…] --working-directory=<каталог> -- <исполняемый файл> [аргументы…]`. Значения `-p` берутся только из policy; имя юнита генерирует демон; пользовательские аргументы и текст `/sh` стоят после `--` и не могут стать опциями `systemd-run`. Длительности из policy нормализуются в целые секунды (`60s`/`2m` → 60/120) и пишутся как `RuntimeMaxSec=<N>s`. Общие свойства: `NoNewPrivileges=yes`, `PrivateTmp=yes`, `RuntimeMaxSec=<N>s`; sudo не используется. Имя юнита сохраняется в payload подтверждения; при таймауте, отмене задачи, остановке демона или стартовой сверке после его падения (§12.1) transient-юнит останавливается через `systemctl --user kill --signal=SIGKILL <unit>.service` и `systemctl --user stop <unit>.service` (убийства одного клиента `systemd-run` недостаточно), затем добивается локальная группа процессов. Для команд с `confirm: false` записи подтверждения нет, поэтому юнит упавшего демона не восстанавливается — его время ограничено `RuntimeMaxSec`. Время жизни команды ограничено целиком: чтение stdout/stderr идёт под фиксированным grace и при зависшем потомке отменяется с пометкой обрезки; после обычного выхода команды её локальная группа процессов добивается, чтобы фоновые потомки не держали каналы.
- `/run <script>`: свойства песочницы скрипта добавляют `ProtectSystem=strict`, `ReadWritePaths=` (пути из `policy.scripts.<name>.sandbox.read_write_paths` через пробел), `MemoryMax=`, `CPUQuota=`; исполняемый файл — абсолютный путь скрипта внутри каталога конфигурации после `--`, затем argv-аргументы; рабочий каталог — каталог скрипта; таймаут — `timeout` скрипта.
- `/sh <команда>`: только общие свойства (`NoNewPrivileges=yes`, `PrivateTmp=yes`, `RuntimeMaxSec=<N>s`, где N — `telegram.manual.shell.timeout` в секундах; `ProtectSystem=strict` не ставится — пользовательские файлы остаются доступны на запись), исполняемый файл — `/bin/sh`, затем `-c` и вся команда одним аргументом после `--`; рабочий каталог — домашний каталог пользователя; таймаут — `telegram.manual.shell.timeout`.
- `/run <job>` (когда подключены jobs, этап 4): job исполняется не через `systemd-run`, а обычным executor’ом §5.5 (`runs` с `trigger_type = manual`, шаги `run_steps`, сводка статуса в чат). Предохранители job — пропуск перекрывающегося запуска (§5.5) и уведомления о падении; rule-лимиты/breaker к job не применяются (в §5.5 их нет). `dry_run` проверяется на ручном слое для всех видов до job-пути (см. выше); аргументы для job не принимаются (ошибка).
- Лимиты вывода: каждый поток (stdout, stderr) сохраняется хвостом — не больше `defaults.step_max_output_bytes` для `/run <script>` и не больше `telegram.manual.shell.max_output` для `/sh`; при превышении — пометка «вывод обрезан». Результат ручной команды (скрипта/shell) в БД не сохраняется (кроме сообщения в outbox и краткой записи в `audit_log` без вывода: код выхода/таймаут); сообщение в чат содержит заголовок (успех/код/таймаут/ошибка запуска), затем хвосты stdout и stderr и пометку об обрезке; канал Telegram дополнительно обрезает сообщение до 4096 UTF-16 единиц с многоточием.

### 5.3. monitors.yaml

Общие поля монитора: `id`, `type`, `params`, `interval` (по умолчанию 60s), `timeout` (5s), `thresholds` (для числовых проверок), `debounce` (0s), `hysteresis` (0), `repeat_every` (6h; `0s` — не повторять), `alert` (true).

```yaml
monitors:
  - id: disk-root
    type: disk_usage
    params: {path: /}
    thresholds: {warn: 85, crit: 95}
    debounce: 2m
    hysteresis: 2
  - id: nginx-active
    type: service_active
    interval: 30s
    params: {unit: nginx.service, scope: system}
  - id: backup-age
    type: file_age
    interval: 1h
    params: {path: /var/backups/home.tar.zst}
    thresholds: {warn: 26h, crit: 50h}
  - id: failed-units
    type: systemd_failed
    params: {scope: system}
    thresholds: {warn: 1, crit: 1}
  - id: tailscale
    type: tailscale_status
    interval: 60s
    params: {required_peers: [home-server, router]}
  - id: lan-gateway
    type: ping_check
    interval: 30s
    params: {host: 192.168.1.1}
```

Типы проверок:

| type | params | value / результат | thresholds |
|------|--------|-------------------|------------|
| `disk_usage` | `path` | % занято, higher_is_worse | warn ≤ crit, обязательны |
| `memory` | `kind: used_percent \| swap_used_percent` | %, higher_is_worse | warn ≤ crit, обязательны |
| `load` | `period: 1m \| 5m \| 15m` (по умолчанию 1m) | load average, higher_is_worse | warn ≤ crit, обязательны |
| `temperature` | `chip?`, `sensor?` | максимум °C по подходящим сенсорам, higher_is_worse | warn ≤ crit, обязательны |
| `systemd_failed` | `scope: system \| user` | число упавших юнитов, higher_is_worse; список в details | warn ≤ crit, обязательны |
| `service_active` | `unit`, `scope` | boolean: ok если active, иначе crit | не используются |
| `journal_errors` | `unit?`, `scope`, `window` (5m), `priority` (err) | число записей с priority ≤ err за окно, higher_is_worse | warn ≤ crit, обязательны |
| `http_check` | `url`, `expected_status` (200) | ok если код ответа совпал, иначе crit; latency в details | не используются |
| `tcp_check` | `host`, `port` | ok если TCP-соединение установлено, иначе crit | не используются |
| `battery` | — | заряд %, lower_is_worse | warn ≥ crit, обязательны |
| `file_age` | `path` | секунды с mtime, higher_is_worse; отсутствие файла → crit с `details.error = "missing"` | warn ≤ crit, длительности |
| `tailscale_status` | `required_peers?: [имя или IP]` | boolean: ok если BackendState = `Running` и все `required_peers` в статусе Online; иначе crit; в details — backend_state и список офлайн-пиров | не используются |
| `ping_check` | `host`, `count?` (1), `timeout?` (2s) | ok если получен хотя бы один ICMP-ответ; latency в details | не используются |

Пороговая валидация: для higher_is_worse требуется `warn ≤ crit`, для lower_is_worse — `warn ≥ crit`; при равенстве порогов проверка сразу выставляет `crit` при достижении значения (уровень `warn` в этом случае недостижим). Уровни вычисляются в порядке crit → warn → ok.

Нечисловые проверки (`service_active`, `http_check`, `tcp_check`, `ping_check`, `tailscale_status`) возвращают ok/crit напрямую; `debounce` к ним применяется, `hysteresis` игнорируется. Для `journal_errors` с системным scope пользователю нужен доступ к журналу (группа `systemd-journal` или `adm`), для `temperature` — доступ к сенсорам; при отсутствии доступа проверка переходит в `unknown` по общему правилу ошибок.

Сетевые проверки:
- `tailscale_status` вызывает `network.tailscale.bin status --json` (массив аргументов, без shell). Ненулевой код выхода или невалидный JSON → `error` (→ `unknown`); состояния `Stopped`, `NeedsLogin`, `NeedsMachineAuth` → `crit`. Сравнение имён пиров — точное совпадение `HostName` или `DNSName` без завершающей точки либо tailnet IP.
- `ping_check` вызывает `ping -n -c <count> -W <timeout> -- <host>` (host валидируется как hostname или IP-адрес, без shell). Если `ping` не может открыть сокет (нет прав) — `error` (→ `unknown`) с подсказкой в `details`; в этом случае можно использовать `tcp_check`.
- Существующие `http_check` и `tcp_check` работают с LAN-адресами и MagicDNS-именами tailnet без изменений.

### 5.4. rules.yaml

```yaml
rules:
  - id: disk-cleanup
    mode: auto                      # auto | confirm | dry_run
    when:
      event: monitor.state_changed
      match:
        monitor_id: disk-root
        state: critical
    limits:
      max_runs: 2
      per: 1h
      max_consecutive_failures: 3
    timeout: 10m
    steps:
      - name: notify-start
        tool: notify
        args:
          severity: warning
          text: "Диск / заполнен на {event.value}% — запускаю очистку"
      - name: cleanup
        tool: run_script
        args: {name: cleanup_tmp, timeout: 120s}
        on_error: stop
      - name: notify-done
        tool: notify
        args:
          text: "Очистка завершена (код {steps.cleanup.exit_code})"
```

Поля:
- `enabled` (по умолчанию true), `mode` (по умолчанию `auto`), `when.event` — в MVP только `monitor.state_changed`.
- `when.match` — все пары ключ-значение должны совпасть с полями события (точное равенство JSON-значений). Доступные поля события: `monitor_id`, `state`, `previous_state`, `value`, `summary`, `details`, `ts`. Выражений и `eval` нет.
- `limits`: `max_runs` (по умолчанию из policy — 5), `per` (1h), `max_consecutive_failures` (3). Лимит — скользящее окно по `runs.started_at` данного правила. Превышение → запуск не создаётся, пишется аудит `rate_limited` и одно уведомление на окно (дедупликация по `rule_id` + начало окна).
- `timeout` — общий таймаут цепочки (по умолчанию `defaults.chain_timeout`).
- Шаги: `name?` (уникальное в цепочке, `^[a-z][a-z0-9_]*$`), `tool`, `args`, `on_error: stop | continue` (по умолчанию `stop`). Максимум 20 шагов.
- Шаблоны: подстановка `{event.<поле>}`, `{steps.<name>.<поле>}`, `{definition.id}`, `{definition.type}` через `str.format_map` с жёстким списком корней. Ссылки на неизвестные имена шагов или шаги не из прошлого обнаруживаются при валидации; отсутствующий ключ на этапе выполнения — ошибка шага. Фигурные скобки в литералах не используются.

Инструменты (схемы аргументов):
- `notify`: `text` (обязателен, строка; длиннее 4096 символов обрезается), `severity: info | warning | critical` (info), `channels?` — подмножество `[telegram, desktop]` (по умолчанию все включённые). Ставит запись в outbox.
- `run_script`: `name` (обязателен, из `policy.scripts`), `args?` (массив строк, ≤ 32 элементов, каждый ≤ 4096 символов), `timeout?` (не больше `policy.scripts.<name>.timeout`). Запускает файл в песочнице (§5.2). Ненулевой код выхода или таймаут = ошибка шага. В `stdout_tail`/`stderr_tail` сохраняются последние `step_max_output_bytes` байт каждого потока.
- `systemctl`: `unit`, `action: start | stop | restart`, `scope?: system | user`. Пара `(unit, action, scope)` должна быть в `policy.systemctl`. Таймаут `systemctl_timeout`. Неинтерактивно; ненулевой код = ошибка шага.

`http_request` и иные инструменты в MVP не входят; список расширяем.

Управление Tailscale и сетевыми сервисами выполняется штатными `systemctl` (например, `tailscaled.service` из allowlist) или `run_script`; отдельного привилегированного инструмента нет. Сетевые мониторы (`tailscale_status`, `ping_check`, `tcp_check`, `http_check`) могут быть триггерами правил наравне с остальными.

### 5.5. jobs.yaml (этап 4)

```yaml
jobs:
  - id: nightly-backup
    schedule: "0 3 * * *"           # cron 5 полей, либо {every: 24h}, либо {at: "2026-12-20T03:00:00+03:00"}
    timezone: system                # system | IANA-имя
    misfire: run_once               # skip | run_once | catch_up_all
    timeout: 30m
    notify_on_failure: true
    steps:
      - name: backup
        tool: run_script
        args: {name: backup_home, timeout: 30m}
      - name: notify-done
        tool: notify
        args: {text: "Бэкап завершён, код {steps.backup.exit_code}"}
```

- Шаги и инструменты — те же, что в правилах; контекст шаблонов: `event.job_id`, `event.trigger` (`schedule | manual`), `event.scheduled_for`, `steps.*`, `definition.*`.
- `schedule`:
  - cron-строка из 5 полей (минута, час, день месяца, месяц, день недели), разрешение — минута, вычисляется `croniter` в таймзоне job;
  - `{every: <длительность>}` — якорь `anchor_at` в UTC хранится в `definition_state`; первое срабатывание через интервал после установки якоря; при reload якорь сохраняется, если `every` не изменился, иначе сбрасывается на момент reload;
  - `{at: <ISO 8601>}` — одно срабатывание (без offset время трактуется в таймзоне job); после него next = none (job остаётся для ручного запуска).
- Misfire: если срабатывание пропущено, потому что демон не работал или loop был задержан дольше `job_misfire_grace` (2m):
  - `skip` — пропустить, перейти к следующему будущему;
  - `run_once` — выполнить один догоняющий запуск с `scheduled_for` последнего пропущенного, затем перейти к будущим;
  - `catch_up_all` — выполнить пропущенные по порядку, не более `job_max_catch_up` (10), остальные пропустить с записью в аудит.
- Перекрытие: если предыдущий запуск того же job ещё выполняется, новый пропускается с записью аудита `overlap_skipped`.
- Авторетраев нет. Каждый неуспешный run при `notify_on_failure: true` порождает одно уведомление (severity warning) с id run и ошибкой.
- Ручной запуск: CLI `assistant jobs run <id>` или Telegram `/run <id>` — создаёт run с `trigger_type = manual`, `scheduled_for = now`, без misfire-логики; для LLM-инициированных запусков действует подтверждение (§13); для Telegram-запуска действует `telegram.manual.confirm` и аудит `manual.run_job` (§10.2). В Telegram `/run <имя>` сначала ищет скрипт в `policy.scripts`, и только если скрипта с таким именем нет — job из `jobs.yaml` (аргументы для job не принимаются — ответ с ошибкой и аудит `error`); скрипты имеют приоритет. Если jobs ещё не подключены (этапы 1–3), неизвестное имя — ошибка.

## 6. Хранилище (SQLite)

### 6.1. Общие параметры

- SQLite ≥ 3.35, журнал WAL, `synchronous=NORMAL`, `foreign_keys=ON`.
- Одно соединение в демоне; транзакции короткие. Миграции — нумерованные SQL-файлы, применяются при старте; при версии схемы новее поддерживаемой демон отказывается стартовать.
- Время — TEXT, ISO 8601 UTC с миллисекундами, например `2026-12-19T09:30:00.000Z`.
- JSON-поля — TEXT с валидным JSON.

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
| `pending_confirmations` | `id PK`, `kind`, `def_type`, `def_id`, `run_payload_json`, `channel`, `user_id`, `created_at`, `expires_at`, `status`, `resolved_at` | Подтверждения в Telegram: правила (`confirm`), ручные команды (`kind = manual_run` — скрипт, `manual_job` — job, `manual_shell` — shell; `def_type = manual`, `def_id` = имя скрипта/job или `shell`; `run_payload_json` по видам: `manual_run` — `{script, args, chat_id, unit}`, `manual_job` — `{job, chat_id}`, `manual_shell` — `{command, chat_id, unit}`; `unit` — имя transient-юнита `assistantd-manual-<id>`; это точный нередактированный payload для исполнения, БД — 0600). Для `approved` `resolved_at` остаётся NULL до завершения исполнения и ставится в момент записи результата; для `denied`/`expired` — в момент перехода |
| `outbox` | `id PK`, `channel`, `payload_json`, `dedup_key UNIQUE`, `status`, `attempts`, `next_attempt_at`, `last_error`, `created_at`, `sent_at` | Исходящие сообщения; индекс `(status, next_attempt_at)` |
| `audit_log` | `id PK`, `ts`, `actor`, `actor_id`, `action`, `target`, `args_redacted_json`, `result`, `detail`, `run_id` | Аудит действий и событий политики |
| `processed_messages` | `channel`, `external_id`, `processed_at`, `PK(channel, external_id)` | Дедупликация входящих сообщений Telegram |

Статусы:
- `reminders.status`: `pending → notified → done | cancelled`, `snoozed` не хранится как состояние (snooze возвращает в `pending` с новым `due_at` и увеличивает `snooze_count`).
- `runs.status`: `queued`, `running`, `succeeded`, `failed`, `interrupted`, `dry_run`, `cancelled`.
- `run_steps.status`: `succeeded`, `failed`, `skipped`, `dry_run`.
- `outbox.status`: `pending`, `sent`, `dead`.
- `pending_confirmations.status`: `pending`, `approved`, `denied`, `expired`.

### 6.3. Правила записи

- Создание run и его `dedup_key` — в одной транзакции; конфликт `UNIQUE` означает, что запуск уже был, и новый не создаётся.
- Переход состояния монитора, запись события и постановка алерта в outbox выполняются одной транзакцией, чтобы не потерять событие при падении.
- Обработка входящего Telegram-сообщения: проверка allowlist, запись в `processed_messages`, изменение состояния (напоминание, подтверждение и т.п.) и постановка ответа в outbox — одной транзакцией; offset сохраняется после коммита.
- Аудит пишется для каждого вызова инструмента, каждого срабатывания/отказа правила (включая `rate_limited`, `overlap_skipped`, `breaker_open`, `denied`), подтверждения, reload и ручных команд (`manual.run_script`, `manual.run_job`, `manual.shell`).
- Ручная команда `/run`/`/sh`: запрос, запись `pending_confirmations` (`kind = manual_run | manual_job | manual_shell`, `expires_at = now + defaults.confirmation_timeout`) и постановка сообщения с inline-кнопками в outbox — одной транзакцией. При `confirm: false` строка `pending_confirmations` и сообщение с кнопками не создаются: пишется аудит `requested` (detail `immediate`), и исполнение запускается после коммита отдельной задачей. По approve исполнение тоже запускается после коммита отдельной задачей; результат, терминальный аудит и обновление `resolved_at` — одной транзакцией, затем сообщение через outbox.
- Переходы подтверждения — атомарные и условные. Approve/deny: `UPDATE pending_confirmations SET status = <approved|denied>, resolved_at = <NULL|:now> WHERE id = ? AND status = 'pending' AND expires_at > :now`. Истечение: `UPDATE pending_confirmations SET status = 'expired', resolved_at = :now WHERE id = ? AND status = 'pending' AND expires_at <= :now`. Успешным считается только переход, изменивший строку (rowcount = 1): повторный клик, параллельные approve/deny и approve после истечения получают «уже обработано»/«истекло» и не дают второго запуска. Просроченные `pending` переводятся в `expired` при нажатии кнопки, при обработке входящих обновлений, при старте (§12.1) и периодически не реже раза в минуту (watchdog-цикл), с аудитом `expired`. Approve — единственный владелец исполнения: `status = 'approved'`, `resolved_at = NULL` (claimed, исполняется); завершение ставит `resolved_at = now` в той же транзакции, что терминальный аудит и постановка результата в outbox. Если запись `pending` уже просрочена (`expires_at <= now`), нажатие переводит её в `expired` с аудитом `expired` и отказом.
- При остановке демона или рестарте Telegram-канала (reload со сменой токена или выключением Telegram) выполняющиеся ручные команды отменяются (юнит останавливается, локальный процесс добивается), а их подтверждения с `status = 'approved'` и `resolved_at IS NULL` переводятся в `expired` с аудитом `expired` (detail `interrupted`) и сообщением в чат — тот же fail-safe исход, что и при стартовой сверке; повторно команда не запускается. При остановке демона сообщение ставится в outbox и доставляется после следующего запуска; при выключении Telegram канал заведомо недоступен — outbox-запись не создаётся, пишется только аудит. При рестарте канала по reload старый polling останавливается до shutdown старого handler'а, чтобы в окно остановки не пришло обновление, которое никто не сможет отменить.
- Перед approve (в той же транзакции) и перед запуском задача заново сверяет policy для всех видов команд: пользователь всё ещё в `allowed_user_ids`, кнопка нажата в том же личном чате (`chat_id` из payload), `defaults.dry_run` не включён (иначе detail `dry_run`), для `/sh` — `telegram.manual.shell.enabled: true`, для `/run` — скрипт/job ещё существует; иначе запуск не выполняется: `pending` → `denied` (conditional-переход), либо, если запись уже `approved` (`resolved_at IS NULL`), она в той же транзакции, что аудит `denied` (detail причины, для dry_run — `dry_run`) и сообщение в чат, завершается `status = 'denied'`, `resolved_at = now` (чтобы её не приняли за прерванное исполнение при рестарте и она чистилась housekeeping).

### 6.4. Хранение и очистка

Ежедневная задача `housekeeping` удаляет: `events` старше `retention.events_days`, завершённые `runs` и их шаги старше `retention.runs_days`, `audit_log` старше `retention.audit_days`, отправленные записи outbox старше `retention.outbox_sent_days`, `processed_messages` старше `retention.processed_messages_days`, завершённые (`status != 'pending'`) записи `pending_confirmations` с `resolved_at` старше `retention.runs_days`. Записи `approved` с `resolved_at IS NULL` (исполнение ещё не завершено) не чистятся; перед стартом/после рестарта и при revalidation они завершаются по §12.1/§6.3. Записи `dead` автоматически не удаляются и остаются для диагностики (видны в БД; событие фиксируется в аудите); команда очистки в MVP не предусмотрена.

## 7. Мониторинг и алерты

### 7.1. Вычисление состояния

Каждая проверка возвращает `raw_status` (`ok | warn | crit | error`), `value?`, `summary`, `details`.

1. Исключение или таймаут → `error`: `consecutive_errors += 1`, `last_error`; при `consecutive_errors >= monitor_max_consecutive_errors` (3) и текущем статусе не `unknown` — переход в `unknown` (событие + алерт). Повторные ошибки статус не меняют.
2. Успех: `consecutive_errors = 0`, `last_error = null`, вычисляется целевой уровень.
   - Нечисловые проверки: целевой уровень = raw_status.
   - Числовые: при текущем статусе `ok | unknown` — обычные пороги; при текущем `warn` или `crit` — пороги с гистерезисом `h`:
     - higher_is_worse: из `crit` остаёмся в `crit`, пока `value >= crit - h`; иначе `ok`, если `value <= warn - h`, иначе `warn`. Из `warn`: `crit`, если `value >= crit`; `ok`, если `value <= warn - h`; иначе `warn`.
     - lower_is_worse: зеркально с заменой знаков (`value <= crit + h` и т.д.).
3. Дебаунс: если целевой уровень отличается от текущего (`unknown` считается отличающимся), и `debounce > 0` — сохранить `pending_status`/`pending_since`; переход происходит, только если целевой уровень не менялся в течение `debounce`. При `debounce = 0` переход сразу. При смене целевого уровня кандидат сбрасывается. Кандидат сохраняется в БД и переживает рестарт.
4. Переход сохраняет `monitor_state`, пишет событие `monitor.state_changed` с payload:
   `{monitor_id, previous_state, state, value, summary, details, ts}`
   и в той же транзакции ставит алерт, если включён `alert`.

Состояния: `ok`, `warn`, `crit`, `unknown`. При старте демона все включённые мониторы проверяются сразу, состояние из БД используется как предыдущее.

### 7.2. Алерты

- Если `alert: true`, переход порождает уведомление в outbox: `warn → warning`, `crit → critical`, `unknown → critical`, переход в `ok → info` («восстановлено»). Текст содержит id монитора, состояние, summary и значение.
- Пока статус `warn | crit | unknown`, уведомление повторяется каждые `repeat_every` (по умолчанию 6h; `0s` — без повторов). `last_notified_at`, `last_notified_level` хранятся в `monitor_state`.
- `alert: false` подавляет встроенные уведомления; события всё равно пишутся и обрабатываются правилами.
- При reload мониторы с тем же `id` и `type` сохраняют состояние; изменённый `type` или новый `id` стартуют с чистого состояния; удалённые мониторы удаляются из `monitor_state` (с записью в аудит), история событий остаётся до очистки.

## 8. Движок правил и исполнитель цепочек

### 8.1. Обработка события

1. Событие сохранено в `events` и разослано подписчикам.
2. Rules engine проверяет включённые правила с `when.event == monitor.state_changed` и совпадением `match`; правила перебираются в порядке загрузки конфигурации.
3. Для совпавшего правила:
   - если `definition_state.disabled = 1` (breaker) → аудит `breaker_open`, пропуск;
   - если исчерпан лимит `max_runs / per` → аудит `rate_limited`, уведомление (не чаще раза на окно), пропуск;
   - `dedup_key = "rule:{rule_id}:{event_id}"`; при конфликте — пропуск;
   - если у правила уже есть run в статусе `queued` или `running` → аудит `already_running`, пропуск;
   - `mode = dry_run` или `defaults.dry_run = true` → создаётся run `dry_run`, шаги записываются со статусом `dry_run` без выполнения, никаких внешних действий; аудит;
   - `mode = confirm` → создаётся `pending_confirmation`, в Telegram отправляется сообщение с кнопками «✅ Выполнить» / «❌ Отмена»; при одобрении создаётся run `queued`, при отказе/истечении срока (`confirmation_timeout`, по умолчанию 10m) — `cancelled` и аудит. Если канал Telegram не настроен, подтверждение невозможно — fail-closed (`cancelled` + аудит);
   - `mode = auto` → создаётся run `queued` и ставится в очередь executor.

### 8.2. Выполнение цепочки

- Executor берёт run из очереди (пул 4, FIFO), переводит в `running`, выполняет шаги по порядку.
- Перед шагом рендерятся шаблоны `args`; ошибка рендера = ошибка шага.
- Каждый шаг пишет строку в `run_steps` и запись в `audit_log` (actor — инициатор: `rule`/`job`/`user`/`llm`, actor_id — id определения или пользователя).
- `on_error: stop` (по умолчанию): шаг упал → оставшиеся шаги `skipped`, run `failed`.
- `on_error: continue`: шаг упал → выполнение продолжается; итоговый статус run `failed`, если упал хотя бы один шаг, иначе `succeeded`.
- Общий таймаут цепочки (`timeout`): по истечении активный шаг прерывается (для `run_script` юнит `systemd-run` останавливается), оставшиеся шаги `skipped`, run `failed`.
- `notify` не блокирует цепочку: только ставит запись в outbox; ошибка отправки в канал не делает шаг failed.
- Если run был `running` в момент падения демона, при старте он помечается `interrupted`, шаги без фиксации завершения — `failed` с `error = "interrupted"`, отправляется алерт. Автоповтор прерванных и упавших цепочек не выполняется.

### 8.3. Предохранители

- Лимит частоты — скользящее окно по `runs.started_at` (учитываются только реально запущенные runs; `dry_run` и `cancelled` не учитываются).
- Circuit breaker: при завершении run со статусом `failed` `consecutive_failures += 1`; при `succeeded` — сброс в 0. При достижении `max_consecutive_failures` (по умолчанию 3) `definition_state.disabled = 1`, причина `consecutive_failures`, отправляется critical-уведомление; правило больше не запускается. Возврат — только явной командой `assistant rules enable <id>` (CLI или allowlisted Telegram), которая сбрасывает счётчик и `disabled`; reload конфигурации сам не включает отключённое правило.
- Глобальный `defaults.dry_run: true` переводит все правила в режим наблюдения (без выполнения шагов).
- Все отказы (лимит, breaker, dry-run, отмена подтверждения) видны в `runs`/`audit_log`.

## 9. Планировщик, напоминания и jobs

### 9.1. Планировщик

- Единый цикл вычисляет ближайший дедлайн среди: pending-напоминаний, следующих срабатываний jobs, следующих проверок мониторов и подтверждений с истекающим сроком.
- Сон по монотонным часам; после пробуждения сроки пересчитываются по текущему wall clock, поэтому сон ноутбука и перевод часов не ломают расписание.
- Просрочка в пределах `job_misfire_grace` (2m) для jobs и 60 секунд для напоминаний считается обычной задержкой; сверх этого — misfire (для jobs по §5.5, для напоминаний — доставка с пометкой «пропущено»).

### 9.2. Напоминания

- Создание: CLI (`assistant remind "текст" --in 30m` или `--at <ISO>`) и Telegram (`/remind in 30m текст`, `/remind at <ISO> текст`); после этапа 5 — свободный текст через LLM. Время без offset трактуется в локальной таймзоне системы и переводится в UTC.
- Срабатывание: pending-напоминание с `due_at <= now` переводится в `notified`, в outbox ставятся сообщения в Telegram (с inline-кнопками «Готово», «Отложить 10 мин», «Отложить 1 ч») и desktop (если включён). Если доставка была невозможна из-за простоя демона или задержки больше 60 секунд, ставится `misfire = 1` и текст получает префикс «⏰ Пропущено (было <время>)».
- Кнопки (обрабатываются только от allowlisted user_id, только для существующего напоминания в статусе `notified`): «Готово» → `done`; «Отложить» → `due_at = now + срок`, `status = pending`, `snooze_count++`. Те же операции доступны CLI: `assistant reminders done|snooze|cancel <id>`.
- При отключённом Telegram напоминание доставляется только на рабочий стол и остаётся в статусе `notified` (закрывается вручную через CLI).

## 10. Каналы и API

### 10.1. Control API (Unix-сокет)

- JSON-RPC 2.0, по одному JSON-объекту на строку, сокет `$XDG_RUNTIME_DIR/assistantd/control.sock` (0600). Сервер проверяет, что UID клиента равен UID демона (`SO_PEERCRED`).
- Методы:
  - `system.status` — версия, uptime, хэш конфига, состояние каналов, счётчики (pending-напоминания, активные алерты, очередь runs);
  - `reminders.add {text, at? | in?}`, `reminders.list {status?}`, `reminders.done {id}`, `reminders.snooze {id, minutes}`, `reminders.cancel {id}`;
  - `monitors.list`, `monitors.get {id}`;
  - `rules.list`, `rules.enable {id}`, `rules.disable {id}`;
  - `jobs.list`, `jobs.run {id}`;
  - `runs.list {limit?, def_type?, def_id?}`, `runs.get {id}`;
  - `audit.tail {limit?}`;
  - `config.reload`, `doctor`.
- Ошибки — стандартные JSON-RPC error с кодом и человекочитаемым сообщением.
- CLI `assistant` — тонкий клиент: `status`, `remind`, `reminders`, `monitors`, `rules`, `jobs`, `runs`, `audit`, `reload`, `doctor`, `ask` (этап 5).

### 10.2. Telegram

- Платформа: aiogram 3.x, long polling; токен из `secrets/telegram_token`; offset хранится в `meta.telegram_offset`.
- Принимаются только личные сообщения от `user_id` из `policy.telegram.allowed_user_ids`. Остальные обновления игнорируются (лог на уровне debug, без ответа).
- Дедупликация: `(telegram, update_id)` в `processed_messages` в одной транзакции с обработкой.
- Команды: `/status`, `/reminders`, `/monitors`, `/rules`, `/runs [n]`, `/run <имя> [аргументы…]`, `/sh <команда>`, `/remind …`, `/cancel <reminder_id>`, `/help`. Callback-кнопки: подтверждение правила (`confirm:<id>:approve|deny`), напоминания (`reminder:done:<id>`, `reminder:snooze:<id>:<minutes>`), ручные команды (`manual:approve:<id>`, `manual:deny:<id>`).
- Ручное управление (уровни 2–3). Команды принимаются только в личных сообщениях от allowlisted `user_id`; остальные обновления игнорируются молча (§10.2, первый пункт), `processed_messages` не пишется. `/run <имя> [аргументы…]`: имя — по ID-правилу §5.1; сначала ищется скрипт в `policy.scripts`, затем job (этап 4); аргументы — остаток строки, разбирается `shlex.split(..., posix=True)` (без shell; незакрытые кавычки — ошибка), после разбора проверяются лимиты ≤ 32 аргументов по 4096 символов; для job аргументы не принимаются (ошибка). `/sh <команда>` — произвольная shell-команда (пустая — ошибка); доступна только при `telegram.manual.shell.enabled: true` (по умолчанию выключена), при выключенном флаге — отказ и аудит. Неизвестное имя, ошибки разбора, пустой `/sh`, аргументы у job, `dry_run` и превышение лимитов ожидающих/исполняемых команд — ответ с ошибкой, `pending_confirmations` не создаётся, аудит `manual.*` с `result = denied | error` и detail причины.
- При `telegram.manual.confirm: true` (по умолчанию) запрос создаёт `pending_confirmations` (`kind = manual_run | manual_job | manual_shell`) и отвечает сообщением с inline-кнопками «✅ Выполнить» / «❌ Отмена»; в сообщении — точная команда: имя скрипта/job и его аргументы (для `/run <script>` также абсолютный путь и таймаут; для `/sh` — текст команды, таймаут и рабочий каталог). Длинная команда в сообщении обрезается каналом до 4096 UTF-16 единиц с многоточием; это не влияет на payload. Исполняется ровно `run_payload_json` подтверждения (точный нередактированный состав), а не текст сообщения; в `audit_log` аргументы/команда пишутся с редакцией секретов (включая секретоподобные подстроки в тексте команды/аргументов), а полный вывод в аудит не пишется. Запуск — только после approve тем же `user_id` в том же личном чате (`chat_id` из payload). Allowlisted-пользователь, нажавший чужую кнопку, или кнопка из другого чата — отказ «это подтверждение создано другим пользователем/в другом чате» и аудит `denied` (detail `not_requester` / `chat_mismatch`). Deny — «❌ Отменено.» и аудит `denied`. При `confirm: false` команда запускается сразу после коммита. Состояния, повторные клики, истечение, перепроверка policy и восстановление после рестарта — по §6.3 и §12.1.
- Результат ручной команды приходит в чат через outbox: заголовок (✅ код 0 / ❌ код N / ❌ таймаут / ❌ ошибка запуска), затем хвосты stdout и stderr (лимиты — §5.2) и пометка об обрезке; для `/run <job>` — краткая сводка статуса run (и ошибка шага при падении) по данным `runs`. Аудит ручных команд: `manual.run_script`, `manual.run_job`, `manual.shell` с `actor = user`, `actor_id` = user_id, `target` = имя скрипта/job или `shell`, `result`: `requested` (создано подтверждение или принят запуск без подтверждения), `ok`, `error`, `denied`, `expired`; аргументы/команда пишутся с редакцией секретов (секретоподобные подстроки заменяются на `***`), вывод в аудит не пишется. Исполнение `/run <script>` и `/sh` — от пользователя, без sudo, через `systemd-run --user` с `NoNewPrivileges=yes` (§5.2); `/run <job>` — executor’ом §5.5, не через `systemd-run`.
- Свободный текст при выключенном LLM получает ответ-подсказку со списком команд; при включённом LLM (этап 5) уходит в LLM-модуль.
- Исходящие — только через outbox.

### 10.3. Desktop

- `notify-send --app-name=assistantd` с `urgency` по severity; best-effort, одна попытка, ошибка логируется и не влияет на outbox-статус других каналов (запись помечается `sent` после попытки либо `dead`, если `notify-send` недоступен). Если переменная DBUS-сессии не задана, используется `$XDG_RUNTIME_DIR/bus`.

### 10.4. Outbox

- Каналы: `telegram`, `desktop`. Payload: текст, severity/urgency, inline-клавиатура (Telegram).
- `dedup_key` (опционально) защищает от дублей (алерты мониторов, уведомления об ошибках конфигурации).
- Telegram: ретраи при сетевых ошибках, 5xx и 429 (`retry_after`), экспоненциальный backoff от 5 секунд до 1 часа, максимум 10 попыток; после этого `dead` + запись в аудит. Постоянные ошибки (400/401/403) → `dead` сразу. Отправка последовательная, ограничение ~20 сообщений/с.
- Desktop: одна попытка (см. §10.3).
- Записи `sent` чистятся по retention (§6.4); `dead` остаются для диагностики.

### 10.5. Сетевой доступ: локальная сеть и Tailscale

- Опциональный HTTP-сервер (`http_task`) поднимает тот же JSON-RPC 2.0 (по одному JSON-объекту на строку) на `network.http.bind:port`; методы и семантика совпадают с §10.1. По умолчанию сервер выключен и слушает только `127.0.0.1:8787`.
- Аутентификация: заголовок `Authorization: Bearer <token>`, токен из `network.http.token_file` (файл 0600, не короче 32 случайных байт, сравнение за постоянное время). Без токена или с неверным токеном — `401`; после 10 неудачных попыток с одного IP за минуту — `429`; неудачные попытки пишутся в лог и аудит без значения токена.
- Источник запроса проверяется по `allowed_cidrs` (IP TCP-соединения); адреса вне списка — `403`. При включённом HTTP-сервере пустой `allowed_cidrs` отклоняется валидацией.
- Рекомендуемый удалённый доступ — через Tailscale: демон слушает только loopback, администратор публикует порт в tailnet командой `tailscale serve` (HTTPS с сертификатом для MagicDNS-имени; конкретный синтаксис зависит от версии Tailscale). Доступ ограничивается ACL tailnet; bearer-токен при этом всё равно обязателен. Входящие порты в интернет не открываются, UPnP и port forwarding не используются.
- Прямой доступ из локальной сети: при необходимости `bind` задаётся LAN-адресом (или `0.0.0.0`) с узким `allowed_cidrs`. Трафик в этом режиме не шифруется, поэтому он допустим только в доверенной LAN или за HTTPS-реверс-прокси. По умолчанию bind только loopback.
- Токен даёт полный набор методов (как у CLI); сетевой доступ не создаёт отдельных ролей. Подтверждения правил, требующие inline-кнопок, через сетевой API не выполняются — они приходят только в Telegram; при отключённом Telegram режим `confirm` по-прежнему fail-closed. Ручные команды `/run` и `/sh` и их подтверждения тоже доступны только из Telegram (личные сообщения allowlist), не через сетевой API и CLI.
- Сетевой API — единственная точка входа для внешних клиентов (мобильные ярлыки, скрипты, будущий веб-UI); полноценный веб-интерфейс в спецификацию не входит.
- Сетевые проверки (§5.3) и разрешённые действия с сетевыми сервисами (`systemctl` для `tailscaled.service` или скрипты) работают независимо от HTTP-сервера.

## 11. Безопасность

### 11.1. Модель угроз

Один пользователь на локальной машине; сетевой HTTP API может быть доступен из LAN и tailnet. Векторы: доступ к Telegram-боту, доступ к сетевому API, ошибочные или вредоносные действия LLM, баги скриптов, ошибки конфигурации, чтение секретов из логов/аудита. Доступ к Telegram-аккаунту из allowlist даёт возможность ручного запуска allowlist-скриптов (`/run`) и, при включённом `telegram.manual.shell.enabled`, произвольной shell-команды от имени пользователя (`/sh`, уровень 3) — принятый риск; подтверждение inline-кнопкой снижает риск случайного запуска, но не заменяет защиту аккаунта.

### 11.2. Меры

- Telegram: строгий allowlist `user_id`, только личные чаты; токен — файл 0600, не попадает в логи/БД/аудит; неизвестные пользователи игнорируются.
- Сетевой HTTP API: выключен по умолчанию; bind только loopback, если явно не разрешено иное; bearer-токен из файла 0600, проверка `allowed_cidrs`, лимит неудачных попыток; наружу (WAN) не публикуется. Предпочтительный удалённый доступ — Tailscale Serve с ACL tailnet.
- Подтверждения изменяющих действий в режиме `confirm`; при недоступности канала подтверждения — fail-closed.
- Действия — только типизированные инструменты из allowlist; произвольного shell нет — за явным исключением ручных команд из Telegram (уровни 2–3, §10.2): `/run` запускает зарегистрированные файлы из каталога конфигурации без shell (argv после `--`), в песочнице (`ProtectSystem=strict`, `ReadWritePaths`, `MemoryMax`, `CPUQuota`), с таймаутом и лимитом вывода; `/sh` — произвольная shell-команда, выключенная по умолчанию (`telegram.manual.shell.enabled: false`), исполняется от пользователя через `systemd-run --user` только с `NoNewPrivileges=yes`, `PrivateTmp=yes` и `RuntimeMaxSec` (без `ProtectSystem=strict`), без sudo, с таймаутом `telegram.manual.shell.timeout` и лимитом вывода `max_output`; обе команды — только allowlisted Telegram-пользователю в личном чате, с inline-подтверждением по умолчанию (повторный клик/approve после истечения не запускают команду), `dry_run` блокирует запуск, лимиты 8 ожидающих/4 исполняемых, аудит и fail-safe восстановление после рестарта (§6.3, §12.1).
- `systemctl` — только разрешённые тройки `(unit, action, scope)`; для `sudo: true` администратор заранее ставит узкое правило sudoers.
- Права файлов: БД — 0600, каталог данных 0700, сокет — 0600, проверка UID через `SO_PEERCRED`.
- Конфиг валидируется целиком, `extra=forbid`; пути скриптов не выходят за каталог конфигурации.
- Аудит: все вызовы инструментов и решения политики; ключи, похожие на секреты (`token`, `password`, `secret`, `api_key`), редактируются в `args_redacted_json`; содержимое переменных окружения и секретных файлов в шаблоны не подставляется.
- Ограничение частоты и breaker для автореакций (§8.3); dry-run для безопасного включения новых правил.

### 11.3. Пример sudoers

Для `systemctl` с `sudo: true` (устанавливается администратором вручную, в `/etc/sudoers.d/assistantd`):

```
assistant ALL=(root) NOPASSWD: /usr/bin/systemctl restart nginx.service, /usr/bin/systemctl start nginx.service, /usr/bin/systemctl restart tailscaled.service, /usr/bin/systemctl start tailscaled.service
```

Демон вызывает `sudo -n`, поэтому запрос пароля невозможен: без правила шаг завершается ошибкой. Для Tailscale перезапуск `tailscaled.service` не требует повторной авторизации; если нужен `tailscale up` с ключом, он оформляется отдельным allowlist-скриптом, читающим ключ из файла `secrets/`, а не из аргументов или шаблонов.

## 12. Надёжность, восстановление, наблюдаемость

### 12.1. Стартовая сверка (startup reconciliation)

Порядок при запуске:
1. Миграции БД, открытие соединения.
2. Загрузка и валидация конфигурации (см. §5.1).
3. `runs` со статусами `queued`/`running` → `interrupted`; незавершённые шаги → `failed` (`error = "interrupted"`).
4. Восстановление кандидатов дебаунса мониторов из `monitor_state`; мониторы ставятся на немедленную проверку.
5. Напоминания с `due_at <= now` в статусе `pending` → доставка с `misfire = 1`; остальные — по расписанию.
6. Jobs: вычисление пропущенных срабатываний и применение misfire-политики.
7. Outbox: записи `pending` с наступившим `next_attempt_at` продолжают отправляться.
8. Если `meta.last_shutdown_clean = 0` и это не первый запуск — отправить в Telegram/desktop уведомление «перезапуск после сбоя» (после готовности каналов).
9. `pending_confirmations`: `pending` с `expires_at <= now` → `expired` (аудит `expired`); `approved` с `resolved_at IS NULL` (approve было зафиксировано, но исполнение не завершилось — демон упал до или во время запуска, либо канал был остановлен, см. §6.3): записанные в payload юниты останавливаются (`systemctl --user kill --signal=SIGKILL` + `stop`), затем запись → `expired`, аудит `expired` (detail `interrupted`) и сообщение в чат «исполнение прервано рестартом, результат неизвестен»; повторно команда не запускается (fail-safe, exactly-once). Будущие `pending` остаются ожидающими подтверждения (при нажатии policy перепроверяется по §6.3). В рабочем режиме просроченные `pending` так же переводятся в `expired` при обработке обновлений и периодически watchdog-циклом (не реже раза в минуту) по §6.3.
10. Открытие Unix-сокета, запуск HTTP-сервера (если включён), запуск Telegram-поллинга, `READY=1` в systemd.

### 12.2. Сбои и завершение

- Аварийное завершение: всё, что зафиксировано в SQLite, сохраняется; незавершённые runs помечаются при следующем старте. Повторного выполнения нет.
- `SIGTERM`: аккуратное завершение по §4.2, `last_shutdown_clean = 1`.
- Watchdog: `WATCHDOG=1` каждые 20 с; при зависании event loop дольше 60 с systemd перезапускает процесс; после рестарта срабатывает сценарий из §12.1.

### 12.3. Логи и диагностика

- Структурные JSON-логи в stdout → journald: поля `ts`, `level`, `component`, `event`, `run_id?`, `def_id?`, `monitor_id?`, `msg`, `error?`. Секреты не логируются.
- `assistant doctor` проверяет: доступность сокета и БД, валидность конфигурации, права и исполняемость скриптов, наличие токена и успешность `getMe` Telegram, состояние каналов, наличие прав на journal/sensors, наличие `ping`/прав на ICMP и CLI `tailscale` с состоянием tailnet (если настроены сетевые проверки), права файла `api_token`, bind и доступность HTTP-сервера (если включён), последние ошибки outbox/runs.
- `assistant audit` и `assistant runs` дают историю без чтения journald.
- CLI и Telegram-команды статуса не требуют LLM.

## 13. Задел под LLM и LLM-управленца (этап 5)

### 13.1. LLM-интерфейс

- Модуль `llm/` в демоне, выключен по умолчанию (`policy.llm.enabled: false`). Клиент — HTTP к локальному Ollama (`/api/chat` с `tools`), модель и таймаут из policy. При недоступности Ollama свободный текст получает понятный отказ, слэш-команды и автоматика работают.
- LLM вызывается из Telegram (свободный текст) и CLI (`assistant ask`). Набор инструментов строится из тех же схем, что у control API и инструментов правил: чтение состояния (мониторы, runs, напоминания, статус), создание напоминаний, запуск job, предложение изменений конфигурации.
- Каждый вызов инструмента от LLM проходит валидацию, policy и аудит с `actor = llm`. При `llm.confirm_mutating: true` изменяющие вызовы (создание/изменение правил и jobs, запуск job, действия с системой) требуют подтверждения inline-кнопкой в Telegram; без подтверждения отклоняются. Произвольный shell, ручные команды `/run`/`/sh` и прямые правки файлов LLM недоступны.
- Ограничения на запрос: не более `max_tool_calls_per_request` (8) вызовов, общий таймаут `llm.timeout` на вызов модели; история диалога держится в памяти процесса без записи в БД (в MVP этапа 5).

### 13.2. LLM-управленец (перспектива)

- Управленец — отдельный опциональный процесс/агент, который подключается к демону как обычный клиент control API по Unix-сокету. У него нет прямого доступа к БД, systemd и файлам конфигурации.
- Он может: читать состояние и историю, формировать предложения изменений monitors/rules/jobs (валидированный документ + diff), инициировать запуски. Предложение изменения конфигурации применяется только после подтверждения пользователя в Telegram и атомарной записи YAML с последующим reload; после применения это обычные декларативные правила/jobs.
- Планировщик и таймеры остаются в детерминированном ядре: LLM-управленец не владеет временем и не выполняет отложенные действия сам. При его недоступности ядро работает без изменений.
- Действия управленца ограничены policy (allowlist инструментов, лимиты, подтверждения) и полностью аудируются с `actor = llm`.

## 14. Тестирование

- **Unit**: валидация конфигурации (включая неизвестные поля, битые ссылки, выход путей за каталог, невалидный `network.http`); проверки мониторов на фикстурах (`/proc`, временные файлы, fake-команды, включая JSON `tailscale status` для Running/Stopped/NeedsLogin/офлайн-пиров и fake `ping`); state machine (дебаунс, гистерезис, unknown, восстановление); matcher и шаблоны; расчёт следующих срабатываний cron/interval/at и misfire; лимиты и breaker; политика outbox (backoff, 429, dead, dedup); HTTP-аутентификация (отсутствующий/неверный токен, CIDR-фильтр, лимит попыток); редактирование секретов.
- **Интеграционные** (временная БД, фейковые часы, фейковые каналы): событие монитора → правило → `run_script` (тестовый скрипт) → аудит и уведомление; напоминание по расписанию и после рестарта; подтверждение approve/deny/expire; повторный запуск с тем же dedup_key не создаёт дубль; dry-run без побочных эффектов; breaker отключает правило после N падений.
- **Рестарт и сбои**: убийство процесса посреди run → `interrupted` после старта, алерт; рестарт с пропущенными напоминаниями; очистка/повтор outbox; применение misfire-политик jobs; сохранение дебаунса между рестартами.
- **Безопасность**: сообщения и callback от чужого user_id игнорируются; HTTP-запрос без токена/с неверным токеном получает 401, с IP вне `allowed_cidrs` — 403, после лимита неудачных попыток — 429; шаблоны не дают доступа к произвольным объектам; пути скриптов с `..` отклоняются; секреты (включая `api_token`) отсутствуют в логах и аудите.
- **Ручное управление (уровни 2–3)**: `/run` с подтверждением (approve, deny, истечение, чужой allowlisted user_id, другой чат), `/run` без подтверждения, приоритет `policy.scripts` над jobs, разбор `shlex.split(posix=True)` и отказ на > 32 аргументах/незакрытых кавычках/пустом `/sh`/аргументах у job; повторный approve/deny и approve после истечения не дают второго запуска; рестарт с `approved` без `resolved_at` → `expired`/аудит и сообщение, без повторного запуска; `dry_run: true` блокирует `/run` и `/sh`; лимиты 8 pending / 4 running; `/sh` выключен по умолчанию → отказ и аудит, при включённом флаге — `systemd-run` с `--` перед командой (аргумент/команда с `-` не становится опцией), `NoNewPrivileges=yes`/`PrivateTmp=yes`/`RuntimeMaxSec` и без `ProtectSystem=strict`, обрезка вывода до `max_output`, таймаут → `error`; `/run <job>` (после этапа 4) идёт через executor и пишет `manual.run_job`; аргументы `systemd-run` проверяются на целевой системе (без sudo), в юнит-тестах — fake-раннер; все исходы в аудите `manual.run_script`/`manual.run_job`/`manual.shell`; смена `dry_run` при ожидающем подтверждении → approve отклоняется (denied, detail dry_run) без запуска; отмена/таймаут на реальном `systemd-run --user` останавливает юнит (он не остаётся active); рестарт Telegram на reload с выполняющейся командой → старый polling остановлен до shutdown handler'а, `expired`/`interrupted`, аудит и сообщение; выключение Telegram с выполняющейся командой → только аудит без outbox-записи; стартовая сверка останавливает юнит из payload; команда с секретоподобным аргументом исполняется из payload без изменений, а в аудите аргумент отредактирован (`***`), сообщение о результате секрет не раскрывает сверх ответа команды.
- **Systemd-интеграция** (на целевой системе): запуск юнита с linger, `READY=1`, рестарт по watchdog, работа `systemd-run`-песочницы для тестового скрипта, `sudo -n systemctl` по разрешённому правилу и отказ без него.
- **Ручной smoke-чеклист** перед этапами: установка юнита, `/status` в Telegram, напоминание через 1 минуту, тестовая проверка диска с низким порогом, тестовое правило с `echo`, запрос к HTTP API на loopback с токеном и без него, доступ к HTTP API через `tailscale serve` с другого устройства tailnet, проверка `tailscale_status` с отключённым пиром.

## 15. Этапы и критерии готовности

### Этап 1 — каркас и напоминания

Состав: структура пакета, pyproject, загрузка/валидация конфигурации, миграции и репозитории SQLite, жизненный цикл демона и systemd-юнит, sd_notify/watchdog, JSON-RPC-сокет и CLI, опциональный HTTP JSON-RPC сервер (loopback, bearer-токен, CIDR), outbox, каналы Telegram и desktop, планировщик, напоминания, базовая стартовая сверка, housekeeping.

Готово, когда: напоминание создаётся из CLI и Telegram и приходит в срок; после рестарта/простоя доставляется с пометкой «пропущено»; кнопки «Готово»/«Отложить» работают; невалидный reload отклоняется с алертом; чужой user_id игнорируется; HTTP API выключен по умолчанию, а при включении принимает запросы только с токеном и из `allowed_cidrs`; сервис стартует при загрузке через linger; тесты этапа проходят.

### Этап 2 — мониторинг и алерты

Состав: все типы проверок из §5.3 (включая `tailscale_status` и `ping_check`), state machine с дебаунсом/гистерезисом/unknown, встроенные алерты с повторами и восстановлением, просмотр в CLI/Telegram, reload мониторов.

Готово, когда: превышение порога диска даёт warn/crit после дебаунса и восстановление по гистерезису; повтор алерта приходит по `repeat_every`; сломанная проверка переходит в unknown после 3 ошибок и восстанавливается; `tailscale_status` реагирует на Stopped/NeedsLogin и офлайн требуемого пира, `ping_check` — на недоступный LAN/tailnet-хост; состояние переживает рестарт; тесты проходят.

### Этап 3 — правила и автореакции

Состав: загрузка правил, matcher, шаблоны, executor с `notify`/`run_script`/`systemctl`, песочница, policy, лимиты, breaker, dry-run, подтверждения, аудит, история runs, команды включения/выключения правил; ручное управление из Telegram `/run` и opt-in `/sh` (уровни 2–3, §10.2).

Готово, когда: критическое событие диска запускает правило очистки ровно один раз; лимит и breaker работают и шлют уведомления; dry-run не производит действий; confirm ждёт кнопку и истекает в отказ; скрипт выполняется в песочнице с таймаутом и захватом вывода; неразрешённые скрипт/юнит отклоняются валидацией; ручные `/run` и opt-in `/sh` проходят подтверждение (approve/deny/expire, без двойного запуска), `/sh` выключен по умолчанию, `dry_run` блокирует ручные команды, вывод обрезается по лимитам, аудит полон; тесты проходят.

### Этап 4 — jobs и цепочки по расписанию

Состав: jobs.yaml, cron/interval/at, misfire-политики, пропуск перекрытий, ручной запуск, уведомления о падениях, представление в CLI/Telegram.

Готово, когда: job запускается по расписанию; после сна/простоя применяется выбранная misfire-политика; ручной запуск работает; перекрывающийся запуск пропускается; падение уведомляется; тесты проходят.

### Этап 5 — LLM-интерфейс и управленец

Состав: клиент Ollama, tool calling, свободный текст в Telegram и `assistant ask`, подтверждение изменяющих вызовов, корректная деградация без Ollama; прототип управленца через control API.

Готово, когда: «напомни через 10 минут …» создаёт напоминание при доступной Ollama; при выключенной Ollama слэш-команды и автоматика работают; изменяющий вызов без подтверждения отклоняется; прямой shell/правка конфигурации LLM недоступны; предложенное изменение конфигурации применяется только после подтверждения и reload; тесты проходят.

### Этап 6 — hardening

Состав: полный `assistant doctor`, документация по установке, sudoers, песочнице, сетевому API и Tailscale Serve, аварийные и нагрузочные тесты (шторм алертов, 100 напоминаний, недоступность Telegram), финальная проверка retention и watchdog.

Готово, когда: чеклист §14 пройден на целевой системе, документация позволяет поднять сервис с нуля, аварийные сценарии не приводят к потерям напоминаний, дублям действий или зависанию планировщика.
