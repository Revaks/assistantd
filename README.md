# assistantd

Локальный автономный ассистент для Linux: напоминания и таймеры, мониторинг диска/памяти/сервисов/сети с алертами, правила автореакций (уведомления, allow-list скрипты и действия с systemd-юнитами по событиям), уведомления в Telegram и на рабочий стол, управление из Telegram (включая ручной запуск allow-list скриптов и ad-hoc shell за явным флагом), JSON-RPC API по Unix-сокету и HTTP и веб-панель. Демон работает от обычного пользователя, без sudo; чувствительные значения редактируются в логах, аудите и сообщениях об ошибках.

Подробная инструкция по установке, настройке и эксплуатации — [RUNNING.md](RUNNING.md). Исторические проектные документы: [спецификация](docs/superpowers/specs/2026-12-19-local-assistant-design.md) и [план этапа 1](docs/superpowers/plans/2026-12-19-local-assistant-stage1.md).

## Содержание

- [Возможности](#что-уже-реализовано)
- [Коды доступа к командам Telegram](#коды-доступа-к-командам-telegram)
- [Ограничения](#что-пока-не-реализовано)
- [Быстрый старт демона](#быстрый-старт-python-демон)
- [Быстрый старт веб-панели](#быстрый-старт-веб-панель)
- [Структура репозитория](#структура-репозитория)
- [Безопасность](#безопасность-и-ограничения)
- [Документация](#документация)

## Что уже реализовано

### Python-демон (`src/assistantd/`) — Этапы 1–5 (напоминания, мониторинг, правила, jobs, LLM)

- **Конфигурация** `policy.yaml`, `monitors.yaml`, `rules.yaml` и `jobs.yaml` (`$XDG_CONFIG_HOME/assistantd/`): pydantic v2, `extra=forbid`, проверка перекрёстных ссылок и путей скриптов; `reload` по `SIGHUP` и `config.reload` с last-known-good и критическим алертом при ошибке. Редактор панели и LLM-предложения валидируют документ целиком (`config.apply` / подтверждённое предложение) и пишут файл атомарно (0600) с последующим reload.
- **Хранилище**: SQLite (WAL, версионированные миграции, файл 0600, каталог 0700), ежедневная retention-очистка (`housekeeping`).
- **Напоминания**: на интервал (`in: "30m"`) и абсолютное время (`at`), `snooze`/`done`/`cancel`, misfire-правило (просроченные при старте и после простоя), кнопки «Готово»/«Отложить» в Telegram.
- **Outbox**: ретраи с backoff `5s · 2^n` до 1 часа, максимум 10 попыток, учёт `429 retry_after`, постоянные ошибки → `dead`; дедупликация по `dedup_key`; desktop-канал (`notify-send`, одна попытка) и Telegram.
- **Telegram-канал**: long polling (aiogram), строгий allowlist `user_id`, только личные чаты, дедупликация `update_id`, токен из `secrets/telegram_token` (0600). Команды: `/status`, `/reminders`, `/monitors`, `/rules`, `/runs`, `/remind in|at …`, `/cancel <id>`, `/run …`, `/sh …`, `/help`.
- **Ручное управление из Telegram (уровни 2–3)** — см. ниже.
- **Мониторинг и алерты (Этап 2)** — см. ниже.
- **Правила и автореакции (Этап 3)** — см. ниже.
- **Jobs по расписанию (Этап 4)** и **LLM-интерфейс (Этап 5)** — см. ниже.
- **JSON-RPC API**:
  - Unix-сокет `$XDG_RUNTIME_DIR/assistantd/control.sock` (0600, каталог 0700, проверка UID через `SO_PEERCRED`, JSON-RPC 2.0 построчно, пакеты);
  - HTTP `POST /rpc` (опционально, `network.http`): bearer-токен из `secrets/api_token` (0600, ≥ 32 байт), allowlist CIDR по реальному IP соединения, лимит неудачных попыток (`429`), тело до 1 МиБ (`413`), по умолчанию выключен;
  - методы: `system.status`, `reminders.add|list|done|snooze|cancel`, `monitors.list|get`, `rules.list|enable|disable`, `runs.list|get`, `jobs.list|get|run`, `outbox.list|retry`, `audit.tail|list`, `config.get|apply|reload`, `housekeeping.run`, `system.fault|simulate|alert|methods|paths|api_token`, `llm.status|ask|propose_config`, `doctor`.
- **CLI `assistant`** (через Unix-сокет): `status`, `remind TEXT (--in DUR | --at TS)`, `reminders list|done|snooze|cancel`, `monitors`, `rules [list|enable|disable]`, `jobs [list|run <id>]`, `ask <текст…>` (LLM), `runs [ID] [--limit N]`, `audit [--limit N]`, `otp generate|list|status|revoke`, `reload`, `doctor`; коды выхода 0 / 1 / 2.
- **Жизненный цикл**: `daemon.lock` (один экземпляр, отказ под root), стартовая сверка (§12.1: прерванные runs, просроченные напоминания, восстановление подтверждений и кандидатов дебаунса мониторов), `sd_notify` (`READY=1`, `WATCHDOG=1`, `STOPPING=1`), корректная остановка, JSON-логи, `doctor` (11 базовых проверок + `journal`/`sensors`/`ping`/`tailscale`, если настроены соответствующие мониторы; проверка инструментов исполнения при их настройке).
- **Аудит**: все действия и отказы политики в `audit_log`, секреты редактируются (`***`); reload мониторов пишет `monitor.removed`/`monitor.reset`.

### Мониторинг и алерты (Этап 2)

- **`monitors.yaml`** (рядом с `policy.yaml`): список мониторов с `id`, `type`, `params`, порогами и общими полями `interval` (60s), `timeout` (5s), `debounce` (0s), `hysteresis` (0), `repeat_every` (6h, 0s — без повторов), `alert` (true). Дефолты берутся из `defaults.monitor_interval|monitor_timeout|monitor_repeat_every` в `policy.yaml`.
- **14 типов проверок**: `disk_usage`, `memory`, `load`, `temperature`, `systemd_failed`, `service_active`, `journal_errors`, `http_check`, `tcp_check`, `battery`, `file_age`, `tailscale_status`, `ping_check`, `ups_nut` (подробности, параметры и пороги — в [RUNNING.md](RUNNING.md#мониторинг-monitorsyaml)). Проверки запускаются фоновыми задачами (не более 8 одновременно) и не задерживают планировщик напоминаний; медленные/блокирующие операции уходят в поток или внешнюю команду без shell с очисткой группы процессов; таймаут проверки — `timeout`. Секреты в summary/деталях/URL (ключи вида `api_key=…`, `refresh_token=…`, `client_secret=…`, `password=…`, `token=…`, `secret=…`, `Authorization: Basic/Bearer …`, userinfo в URL и т.п.) редактируются перед записью в состояние, события, алерты и выдачу API; обычные id мониторов, пути и имена юнитов в summary/деталях/параметрах/выдаче сохраняются (в сырых текстах ошибок внешних команд длинные токеноподобные подстроки могут редактироваться).
- **Состояния и дебаунс**: `ok | warn | crit | unknown`; пороги с гистерезисом при выходе из `warn`/`crit`; дебаунс кандидата (`pending_status`/`pending_since`) переживает рестарт; 3 подряд ошибки/таймаута переводят в `unknown`, успешная проверка возвращает из `unknown` по обычным порогам. Переходы пишутся в `events` (`monitor.state_changed`) и в ту же транзакцию ставят алерт в outbox (`warn → warning`, `crit|unknown → critical`, `ok → info` «восстановлено»); пока статус `warn|crit|unknown`, алерт повторяется каждые `repeat_every`. `alert: false` оставляет события, но не шлёт встроенные уведомления.
- **Reload**: мониторы с тем же `id` и `type` сохраняют состояние и расписание; новый `id` стартует с чистого состояния; изменённый `type` сбрасывает состояние с аудитом `monitor.reset` (как и очистка устаревшей строки при старте); удалённые удаляются из `monitor_state` (аудит `monitor.removed`), история событий остаётся. Все мониторы проверяются сразу при старте.
- **Просмотр**: `assistant monitors`, `monitors.list` / `monitors.get {id}` по API, `/monitors` в Telegram.
- **Зависимости**: `psutil` (память, температура, батарея) и `httpx` (HTTP-проверки) — ставятся с пакетом; для `journal_errors` нужен доступ к journald, для `ping_check` — `ping` с правами на ICMP (иначе проверка уходит в `unknown` с подсказкой использовать `tcp_check`), для `tailscale_status` — CLI `tailscale` (`network.tailscale.bin`, по умолчанию `tailscale`), для `ups_nut` — NUT (`upsc` в `PATH` и доступный `upsd`).

### Правила и автореакции (Этап 3)

- **`rules.yaml`** (рядом с `policy.yaml`): правила с `when.event: monitor.state_changed` и точным `when.match` по полям события (`monitor_id`, `state`, `previous_state`, `value`, `summary`, `details`, `ts`), режимами `auto | confirm | dry_run`, лимитами (`max_runs`, `per`, `max_consecutive_failures`), общим `timeout` и цепочкой до 20 шагов.
- **Инструменты**: `notify` (outbox с `severity` и выбором каналов), `run_script` (скрипт из `policy.scripts` в песочнице `systemd-run --user`: `ProtectSystem=strict`, `ReadWritePaths`, `MemoryMax`, `CPUQuota`, `RuntimeMaxSec`, вывод хвостами до `step_max_output_bytes`), `systemctl` (только пары из allowlist `policy.systemctl`, `sudo -n /usr/bin/systemctl …` при `sudo: true`). Шаблоны `{event.<поле>}`, `{definition.id|type}`, `{steps.<имя>.<поле>}` проверяются при загрузке (жёсткий whitelist корней и полей, только прошлые шаги).
- **Исполнитель**: пул 4 FIFO-воркеров; `on_error: stop|continue`; общий таймаут цепочки (в том числе истёкший на границе шагов) завершает run `failed` с `error = "timeout"`, прерывает активный шаг и помечает оставшиеся `skipped`; `notify` не блокирует цепочку; перед выполнением run заново сверяет текущие policy/правило и закреплённый `rule_hash` (изменение определения после постановки в очередь отменяет run `cancelled`/`rule changed` с аудитом `rule.rule_changed`; dry-run превращает его в `dry_run` без действий и без `started_at`; отключённое в конфигурации правило или открытый breaker отменяют run с аудитом); каждый шаг пишется в `run_steps` и `audit_log`; неожиданная ошибка воркера помечает run `failed` (аудит `rule.executor_error`, при сбое записи — минимальная фиксация `failed`) и не роняет пул; прерванные рестартом runs помечаются `interrupted` с алертом.
- **Предохранители**: скользящий лимит запусков по `runs.started_at` (dry-run и cancelled не считаются; уведомление не чаще раза на окно), дедупликация `rule:{id}:{event_id}`, пропуск при уже активном run, circuit breaker по `max_consecutive_failures` (critical-уведомление, `definition_state.disabled`), возврат только `rules enable`; reload не сбрасывает breaker; `rules enable` для правила с `enabled: false` в `rules.yaml` отклоняется (API `-32002`, Telegram/CLI сообщают, что нужно поправить конфигурацию).
- **Режимы**: `dry_run` (или `defaults.dry_run: true`) записывает run/шаги `dry_run` без внешних действий; `confirm` создаёт подтверждение и сообщение с кнопками «✅ Выполнить»/«❌ Отмена» (`confirm:<id>:approve|deny`), при отказе/истечении/выключенном Telegram — `cancelled` + аудит. Approve заново проверяет определение правила (смена шагов/mode после запроса инвалидирует кнопку — `denied`/`rule_changed`), breaker, лимит, активный run и `defaults.dry_run`; выполняется только закреплённое `rule_hash` определение; `resolved_at` у `approved` остаётся NULL до завершения run, а при рестарте незавершённые подтверждения становятся `expired` (`interrupted`) с аудитом и сообщением в чат.
- **Управление и история**: API `rules.list|enable|disable`, `runs.list|get`, `audit.tail`; CLI `assistant rules [list|enable|disable <id>]`, `assistant runs [ID]`, `assistant audit`; Telegram `/rules [list|enable|disable <id>]`, `/runs [n]`. Подробности и примеры — в [RUNNING.md](RUNNING.md#правила-и-автореакции-rulesyaml).

### Jobs и цепочки по расписанию (Этап 4)

- **`jobs.yaml`** (рядом с `policy.yaml`): задания с теми же шагами, что у правил (`notify`/`run_script`/`systemctl`, шаблоны `{event.job_id|trigger|scheduled_for}`, `{definition.*}`, `{steps.*}`), своим `timeout` (по умолчанию `defaults.chain_timeout`) и `notify_on_failure`.
- **Расписания**: cron из 5 полей в таймзоне job (`timezone: system | IANA`, вычисляется `croniter`), `{every: <длительность>}` с якорем в `definition_state.anchor_at` (сохраняется на reload при неизменном расписании) и одноразовый `{at: <ISO 8601>}` (без offset — в таймзоне job); следующее срабатывание переживает рестарт в таблице `meta`.
- **Misfire**: позднее `defaults.job_misfire_grace` (2m) срабатывание — пропуск по политике job: `skip`, `run_once` (один догоняющий запуск на последнее пропущенное), `catch_up_all` (по порядку, не более `defaults.job_max_catch_up` = 10, остальное — с аудитом). Перекрывающийся запуск пропускается с аудитом `job.overlap_skipped`; авторетраев нет; падение при `notify_on_failure: true` шлёт одно warning-уведомление с id run и ошибкой. Breaker и rule-лимиты к jobs не применяются; один job никогда не выполняется параллельно сам себе.
- **Запуск**: планировщик демона (наряду с напоминаниями и мониторами), `assistant jobs [list|run <id>]`, API `jobs.list|get|run`, Telegram `/run <job>` (скрипты имеют приоритет; аргументы для job — ошибка; подтверждение по `telegram.manual.confirm`, сводка run приходит в чат). Подробности и пример — в [RUNNING.md](RUNNING.md#jobs-и-цепочки-по-расписанию-jobsyaml).

### LLM-интерфейс и LLM-управленец (Этап 5)

- **Модуль `llm/`** выключен по умолчанию (`policy.llm.enabled: false`): HTTP-клиент локального Ollama (`/api/chat` с `tools`, модель и таймаут из `policy.llm`), свободный текст в Telegram и `assistant ask <текст…>`. При недоступной Ollama свободный текст получает понятный отказ; слэш-команды и автоматика работают как раньше. История диалога — только в памяти процесса.
- **Инструменты** — типизированные и те же, что у control API (чтение состояния/runs/напоминаний, создание и изменение напоминаний, запуск job, предложение изменений конфигурации); каждый вызов LLM проходит валидацию и аудит с `actor = llm`. Произвольный shell, `/run`/`/sh` и прямые правки файлов LLM недоступны; лимит вызовов — `llm.max_tool_calls_per_request` (8).
- **Подтверждение**: при `llm.confirm_mutating: true` (и `defaults.llm_confirm_mutating: true`) изменяющие вызовы требуют inline-кнопки в Telegram и без неё отклоняются. Предложение изменения `policy/monitors/rules/jobs` валидируется целиком, показывается diff’ом и применяется только после подтверждения — атомарной записью YAML и reload. Статус — `llm.status` / `assistant ask`.

### Ручное управление из Telegram (уровни 2–3)

- `/run <имя> [аргументы…]` — запуск allow-list скрипта из `policy.scripts`; если скрипта с таким именем нет, ищется job из `jobs.yaml` (Этап 4, исполняется executor’ом, аргументы не принимаются); аргументы разбираются `shlex`, без shell, ≤ 32 аргументов по 4096 символов.
- `/sh <команда>` — произвольная shell-команда; **выключена по умолчанию** (`telegram.manual.shell.enabled: false`), `timeout: 60s`, `max_output: 4096` байт на поток.
- Без кодов доступа по умолчанию (`telegram.manual.confirm: true`) обе команды требуют подтверждения inline-кнопками «✅ Выполнить» / «❌ Отмена» (`manual:approve:<id>` / `manual:deny:<id>`, срок `defaults.confirmation_timeout` = 10m); кнопка принимается только тем же `user_id` в том же личном чате; повторный клик, параллельный `deny` и `approve` после истечения не дают второго запуска. `confirm: false` запускает сразу (с аудитом). Если включены коды доступа, нужен код и кнопка подтверждения не запрашивается.
- Исполнение — от пользователя, без sudo: `systemd-run --user --quiet --pipe --wait --collect --unit=assistantd-manual-<id>` с `NoNewPrivileges=yes`, `PrivateTmp=yes`, `RuntimeMaxSec=<N>s`; для `/run` — плюс песочница скрипта (`ProtectSystem=strict`, `ReadWritePaths`, `MemoryMax`, `CPUQuota`); для `/sh` — без `ProtectSystem=strict`, рабочий каталог — домашний. Аргументы/команда идут после `--`.
- Таймаут, отмена, остановка демона, рестарт Telegram на reload и стартовая сверка после падения останавливают соответствующий transient-юнит подтверждённой команды (`systemctl --user kill --signal=SIGKILL` + `stop`); имя юнита хранится в payload подтверждения. Вывод каждого потока сохраняется хвостом и приходит в чат с пометкой обрезки.
- Предохранители: `defaults.dry_run: true` блокирует `/run` и `/sh`; не больше 8 ожидающих подтверждений на пользователя и 4 одновременно исполняемых команд; policy перепроверяется перед approve и перед запуском; аудит `manual.run_script` / `manual.run_job` / `manual.shell` с редакцией секретов.
- Оговорка: `PrivateTmp=yes` делает `/tmp` приватным для юнита — скрипты должны лежать в каталоге конфигурации (например, `~/.config/assistantd/scripts/`), а не в `/tmp`.

### Коды доступа к командам Telegram

Для `/run` (скрипты и jobs) и `/sh` можно включить проверку кодов в `policy.yaml`:

```yaml
telegram:
  allowed_user_ids: [100000001] # замените на свой Telegram user_id
  manual:
    otp:
      enabled: true
    shell:
      enabled: false # установите true, только если нужен /sh
```

После изменения выполните `assistant reload`. Проверка кодов по умолчанию выключена. При включении код обязателен для каждой ручной команды; `defaults.dry_run` и запрет `/sh` по-прежнему действуют. Запуск jobs через LLM отключается; используйте `/run` с кодом. Другие каналы управления и операции LLM сохраняют собственные правила доступа.

```sh
assistant otp generate --count 5 --uses 30 --ttl 24h --label personal
assistant otp list       # id, состояние, остаток и срок
assistant otp status     # число доступных кодов и общий остаток
assistant otp revoke 1   # отозвать код по id из list
```

Генерация доступна только через локальный Unix-сокет того же пользователя. Код показывается один раз, в SQLite хранится только его SHA-256-хеш; сохраните выданные значения отдельно от сервера. Неиспользованный код бессрочен; при первом принятии команды начинается фиксированный срок (по умолчанию 24 часа). Код действует до истечения срока, исчерпания лимита (по умолчанию 30 команд) или отзыва. Списание происходит при принятии, даже если последующий запуск завершится ошибкой. Пять неудачных попыток за 10 минут блокируют проверку для пользователя на 10 минут.

```text
/sh КОД uptime
/run КОД имя-скрипта аргументы
/run КОД имя-job
```

Регистр и дефисы в коде не важны. Бот пытается удалить входящее сообщение, но Telegram может отказать. Код многоразовый в пределах срока и лимита, поэтому доступ к переписке может раскрыть оставшиеся применения. При подозрении на утечку отзовите код. Подробнее — [настройка и ограничения](RUNNING.md#коды-доступа-к-ручным-командам-telegram).

### Веб-панель и веб-стенд (`src/app/`, `src/components/`, `src/core/`) — Этап 1

- Next.js 16 + TypeScript; панель «Напоминания / Исходящие / Журнал / Система / Конфиг» и HTTP API `/api/rpc`, `/api/control`, `/api/events` (SSE), `/api/health`.
- Три режима:
  - **демон по HTTP JSON-RPC** (рабочий): `ASSISTANTD_RPC_URL` + `ASSISTANTD_RPC_TOKEN` + `ASSISTANTD_WEB_TOKEN`;
  - **демон по Unix-сокету** (legacy fallback): `ASSISTANTD_SOCKET` + `ASSISTANTD_WEB_TOKEN`;
  - **встроенное TS-ядро** (demo): PostgreSQL при `DATABASE_URL`, иначе память процесса; полный набор контрактов Этапа 1, `system.selftest` 22/22.
- В режиме демона панель работает через Python-демон полным набором методов (`reminders.*`, `monitors.*`, `rules.*`, `runs.*`, `jobs.*`, `outbox.*`, `audit.*`, `config.get|apply|reload`, `system.*`, `llm.*`, `doctor`): разделы «Исходящие» и «Журнал», редактор policy (валидация + атомарная запись + reload), сценарии (`system.simulate`/`system.fault`) и `system.api_token` доступны и в daemon-режиме. Не проксируются только стендовые `events.list`, `system.probe`, `system.shutdown` (панель отвечает `-32601` с явным текстом); `system.selftest` выполняется локально.
- Тесты: Vitest, 94 теста (`npm test`) без PostgreSQL и внешней сети; 22 selftest-кейса запускаются и в панели.

### Проверки

```sh
.venv/bin/pytest -q          # живые тесты systemd-run пропускаются без systemd --user
npm test                     # веб-стенд: 94 теста (Vitest)
npm run typecheck
npm run lint
npm run build
```

## Что пока не реализовано

- **Этап 6** — hardening по спецификации §14–15: расширенная диагностика, изоляция outbox по каналам, контроль core workers, аварийные/нагрузочные тесты. Осталась приёмка на целевой системе: [инструкция установки и чеклист](docs/STAGE6-HARDENING.md).
- Браузерных тестов UI нет: панель покрыта Vitest-тестами ядра, маршрутов и daemon-адаптации (`tests/web/`).
- Для команд `/sh`/`/run` с `confirm: false` и аварийной остановки демона transient-юнит не восстанавливается на старте (его время ограничено `RuntimeMaxSec`); для подтверждённых команд юнит сохраняется в payload и останавливается при стартовой сверке.

## Быстрый старт: Python-демон

Требования: Linux, Python ≥ 3.12 (проверено на 3.14), опционально `notify-send` (desktop), `systemd --user` (ручные команды `/run` и `/sh`), Telegram-бот; для сетевых/системных проверок мониторов — `ping`, `tailscale`, доступ к journald/сенсорам (см. [RUNNING.md](RUNNING.md#мониторинг-monitorsyaml)).

```sh
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/python -m assistantd version
.venv/bin/python -m assistantd run      # демон: JSON-логи в stdout, READY/WATCHDOG/STOPPING в systemd
```

Если в `.venv` уже стояла прежняя версия пакета, после обновления кода выполните `.venv/bin/pip install -e .` ещё раз; консольный скрипт `.venv/bin/assistantd` тогда обновится (или запускайте `.venv/bin/python -m assistantd`).

Конфигурация (по умолчанию `~/.config/assistantd/`):

```yaml
# policy.yaml — минимальный пример с Telegram, ручным управлением и HTTP API
telegram:
  allowed_user_ids: [100000001]        # ваш Telegram user_id
  manual:
    confirm: true                      # кнопка, когда OTP выключен
    otp:
      enabled: false                   # true: код для каждой /run и /sh
    shell:
      enabled: false                   # /sh <команда> — выключено по умолчанию
      timeout: 60s                     # 1s..10m
      max_output: 4096                 # байт на поток, 64..65536
desktop:
  enabled: true
network:
  http:
    enabled: false                     # включите и задайте token_file для POST /rpc
    bind: 127.0.0.1
    port: 8787
    allowed_cidrs: ["127.0.0.1/32"]
    token_file: secrets/api_token      # 0600, ≥ 32 байт, относительно каталога конфигурации
scripts:
  backup_tmp:
    path: scripts/backup_tmp.sh        # относительно каталога конфигурации, исполняемый файл
    timeout: 120s
    sandbox:
      read_write_paths: ["/tmp"]
      memory_max: 256M
      cpu_quota: "50%"
  cleanup:
    path: scripts/cleanup.sh           # используется в примере rules.yaml ниже
    timeout: 120s
    sandbox:
      read_write_paths: ["/tmp"]
      memory_max: 256M
      cpu_quota: "50%"
```

Пример `monitors.yaml` (мониторинг включается самим файлом; без него мониторов нет):

```yaml
# monitors.yaml — диск, сервис, свежесть бэкапа, Tailscale, пинг шлюза и ИБП (NUT)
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
  - id: ups-battery
    type: ups_nut
    interval: 30s
    debounce: 30s
    repeat_every: 1h
    params: {ups: ups}
    thresholds: {warn: 40, crit: 20}
```

Пример `rules.yaml` (правило на критическое событие диска; скрипт `cleanup` описан в `policy.scripts`):

```yaml
rules:
  - id: disk-cleanup
    mode: auto
    when:
      event: monitor.state_changed
      match: {monitor_id: disk-root, state: crit}
    limits: {max_runs: 2, per: 1h, max_consecutive_failures: 3}
    timeout: 10m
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

Секреты: `secrets/telegram_token` (токен бота, 0600) и `secrets/api_token` (bearer-токен HTTP API, 0600, ≥ 32 байт; нужен при `network.http.enabled: true`). Данные: `~/.local/share/assistantd/state.db`; сокет: `$XDG_RUNTIME_DIR/assistantd/control.sock`. Полное описание всех полей policy/monitors и установки systemd-юнита — в [RUNNING.md](RUNNING.md#python-демон-assistantd).

CLI (общается с демоном через Unix-сокет; после установки — `.venv/bin/assistant`):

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
.venv/bin/assistant runs
.venv/bin/assistant runs <run-id>
.venv/bin/assistant audit --limit 20
.venv/bin/assistant reload
.venv/bin/assistant doctor
```

Telegram-команды: `/status`, `/reminders`, `/monitors`, `/rules [list|enable|disable <id>]`, `/runs [n]`, `/remind in 30m текст`, `/remind at 2026-12-20T09:00 текст`, `/cancel <id>`, `/run <имя> [аргументы…]`, `/sh <команда>` (если включено), `/help`.

Ручное управление (подтверждение приходит сообщением с кнопками):

```text
/run backup_tmp --fast
/run backup_tmp
/sh df -h /
```

HTTP API демона (при `network.http.enabled: true`; токен из `secrets/api_token`):

```sh
curl -s -X POST http://127.0.0.1:8787/rpc \
  -H "Authorization: Bearer $(cat ~/.config/assistantd/secrets/api_token)" \
  -H 'content-type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"reminders.add","params":{"text":"перерыв","in":"10m"}}'
```

Установка systemd-юнита (`Type=notify`, `Restart=always`, `WatchdogSec=60`, `NoNewPrivileges=true`):

```sh
ln -sf "$PWD/.venv/bin/assistantd" ~/.local/bin/assistantd
install -Dm644 systemd/assistantd.service ~/.config/systemd/user/assistantd.service
systemctl --user enable --now assistantd
loginctl enable-linger "$USER"
```

## Быстрый старт: веб-панель

Требования: Node.js 22.12+; PostgreSQL нужен только для demo-режима встроенного ядра (без `DATABASE_URL` — память процесса).

```sh
npm ci
npm run build

# demo-режим (встроенное TS-ядро):
npm run start -- -H 127.0.0.1 -p 3000

# режим демона по HTTP JSON-RPC (в policy.yaml демона network.http.enabled: true):
ASSISTANTD_RPC_URL=http://127.0.0.1:8787 \
ASSISTANTD_RPC_TOKEN="$(cat ~/.config/assistantd/secrets/api_token)" \
ASSISTANTD_WEB_TOKEN="<секрет панели ≥ 32 символов>" \
npm run start -- -H 127.0.0.1 -p 3000
```

Панель доступна только с loopback; секрет `ASSISTANTD_WEB_TOKEN` вводится в разделе «Конфиг» → «Режим демона» и хранится только в памяти вкладки (до ввода панель показывает только транспорт и статус «закрыто»). Для legacy-режима используйте `ASSISTANTD_SOCKET=/run/user/1000/assistantd/control.sock` вместо `ASSISTANTD_RPC_URL`/`ASSISTANTD_RPC_TOKEN`. Переменные окружения и описание `.env.example` — в [RUNNING.md](RUNNING.md).

## Структура репозитория

- `src/assistantd/` — Python-демон: `daemon.py`, `api.py`, `rpc.py`, `reminders.py`, `scheduler.py`, `outbox_sender.py`, `manual_run.py`, `housekeeping.py`, `bus.py`, `cli.py`, `config/`, `monitors/`, `rules/`, `executor/`, `store/`, `channels/`.
- `src/app/`, `src/components/`, `src/core/`, `src/lib/`, `src/db/`, `server.mjs` — веб-панель Next.js и встроенное TS-ядро demo-режима.
- `tests/` — pytest (Python); `tests/web/` — Vitest (веб-стенд).
- `systemd/assistantd.service` — пользовательский юнит systemd.
- `docs/superpowers/specs/`, `docs/superpowers/plans/` — спецификация и план Этапа 1.
- [RUNNING.md](RUNNING.md) — подробные инструкции по запуску, настройке и проверкам.
- [docs/STAGE1-WEB-STATUS.md](docs/STAGE1-WEB-STATUS.md) — история замечаний и детали веб-стенда Этапа 1.

## Безопасность и ограничения

- Демон работает от пользователя, отказывается запускаться под root; БД 0600, каталог данных 0700, сокет 0600 с проверкой UID через `SO_PEERCRED`.
- Токены хранятся в файлах 0600, не пишутся в YAML, БД, логи, аудит и тексты ошибок; аргументы в аудите редактируются.
- HTTP API по умолчанию выключен; при включении обязательны bearer-токен, непустой `allowed_cidrs` и файл токена 0600 (≥ 32 байт). Наружу порт не публикуется; для удалённого доступа рекомендован Tailscale Serve.
- Панель по умолчанию только loopback; удалённый доступ — явным `ASSISTANTD_ALLOW_REMOTE_PANEL=1`, для внешних клиентов — HTTP API.
- Правила и автореакции: изменяющие шаги (`run_script`, `systemctl`) разрешены только из `policy.scripts` и `policy.systemctl`, проверяются при загрузке; скрипты идут в песочнице `systemd-run --user`, `sudo -n` используется только для явно разрешённых пар `systemctl`; шаблоны не дают доступа к произвольным объектам; `defaults.dry_run: true` переводит правила в режим наблюдения; breaker отключает правило после серии падений.
- Ручное управление из Telegram: доступ к аккаунту из allowlist даёт запуск allow-list скриптов, а при включённом `/sh` — произвольных команд от вашего пользователя. Коды доступа или inline-подтверждение, `dry_run`, лимиты и `NoNewPrivileges=yes` снижают риск, но не заменяют защиту Telegram-аккаунта. Код не защищает другие каналы управления; sudo не используется.

## Документация

- [Дизайн и спецификация](docs/superpowers/specs/2026-12-19-local-assistant-design.md)
- [План реализации — Этап 1](docs/superpowers/plans/2026-12-19-local-assistant-stage1.md)
- [RUNNING.md — запуск, настройка и коды доступа](RUNNING.md)
- [Этап 6: эксплуатация и hardening](docs/STAGE6-HARDENING.md)
- [Статус веб-стенда Этапа 1](docs/STAGE1-WEB-STATUS.md)
