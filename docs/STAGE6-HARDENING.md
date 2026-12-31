# Установка, эксплуатация и приёмка assistantd (этап 6)

Целевая среда: Linux с systemd user manager, Python ≥ 3.12. Выполняйте от
непривилегированного пользователя. Инструкция использует стандартные XDG-пути;
если они переопределены, используйте соответствующие каталоги и тот же UID у CLI
и демона. Для приёмки используйте отдельную тестовую машину/учётную запись,
особенно для аварийного рестарта и привилегированных действий.

## 1. Установка с нуля

Установите Python с venv, Git, systemd и необходимые компоненты для выбранных
каналов/мониторов (например, в Debian/Ubuntu: `libnotify-bin`, `iputils-ping`,
`lm-sensors`, `curl`, `openssl`, `sqlite3`). Desktop требует работающего
сеанса уведомлений. Tailscale и Ollama опциональны.

```sh
git clone https://github.com/Revaks/assistantd.git
cd assistantd
python3 --version   # >= 3.12
python3 -m venv .venv
.venv/bin/python -m pip install -e .
install -d -m 700 ~/.config/assistantd/secrets ~/.config/assistantd/scripts
install -d -m 700 ~/.local/share/assistantd
install -d ~/.local/bin
ln -sfn "$PWD/.venv/bin/assistantd" ~/.local/bin/assistantd
ln -sfn "$PWD/.venv/bin/assistant" ~/.local/bin/assistant
```

Первый запуск возможен без policy; минимальный `~/.config/assistantd/policy.yaml`
для машины без графического сеанса:

```yaml
desktop:
  enabled: false
network:
  http:
    enabled: false
```

Для Telegram добавьте в тот же файл (замените ID на собственный числовой user_id;
не username/chat_id):

```yaml
telegram:
  allowed_user_ids: [123456789]
  manual:
    confirm: true
    shell:
      enabled: false
```

Создайте своего бота, откройте с ним личный чат и сохраните токен в
`~/.config/assistantd/secrets/telegram_token` (ввод в редакторе, не в аргументах
команды, не в репозитории):

```sh
umask 077
touch ~/.config/assistantd/secrets/telegram_token
chmod 600 ~/.config/assistantd/secrets/telegram_token
"${EDITOR:-nano}" ~/.config/assistantd/secrets/telegram_token
```

Не используйте общий бот для двух процессов polling. Если Telegram не настроен,
включите desktop в графическом сеансе для получения напоминаний; иначе
напоминания будут храниться, но получателя уведомлений нет.

Запуск/перезапуск через systemd:

```sh
install -Dm644 systemd/assistantd.service ~/.config/systemd/user/assistantd.service
systemctl --user daemon-reload
loginctl enable-linger "$USER"   # если требует прав, попросите администратора
systemctl --user enable --now assistantd
systemctl --user status assistantd --no-pager
~/.local/bin/assistant doctor
~/.local/bin/assistant status
journalctl --user -u assistantd -n 100 --no-pager
```

`Type=notify` ждёт `READY=1`; heartbeat каждые 20 с, `WatchdogSec=60`,
`Restart=always`. При reload через CLI `assistant reload` или SIGHUP неверная
конфигурация не заменяет последнюю рабочую. При обновлении пакета сначала
остановите сервис, сделайте резервную копию данных, обновите checkout/venv,
затем запустите сервис. Не запускайте вручную второй экземпляр с той же БД.

## 2. Диагностика, восстановление и retention

`assistant doctor` — проверка работающего демона, без изменения конфигурации,
без тестовых уведомлений и без privileged-команд. Код 0 — все проверки OK,
1 — есть ошибка/нет связи; 2 — неверные аргументы CLI. Проверяются:

* актуальность policy/monitors/rules/jobs и секретов на диске (невалидная
  конфигурация/нужен reload), доступность SQLite и частные права каталога 0700,
  файла 0600, Unix-сокета 0600, фактическое соединение с сокетом;
* исполняемые скрипты, наличие инструментов для sandbox/systemctl, конфликт
  sudo и NoNewPrivileges, HTTP token (если API включён), слушающий HTTP-сервер,
  Telegram getMe с таймаутом и notify-send при включённом desktop;
* живые core workers, pending/dead outbox, до трёх последних ошибок outbox
  и runs соответственно (без тел сообщений и аргументов, с редакцией секретов);
  исторические ошибки показываются как информация и сами по себе не делают
  сервис нездоровым; journal/sensors/ping/tailscale — если соответствующие
  мониторы настроены.

Наличие notify-send не гарантирует доставку в конкретный графический сеанс;
проверка systemd-run/sudoers не выполняет реальные команды. См. чеклист ниже.

Для отладки: `assistant status`, `assistant runs`, `assistant audit --limit 50`,
журнал systemd. Outbox хранит результат независимо от Telegram. После
сбоя Telegram доставка desktop и новые напоминания продолжаются. При
явном выключении Telegram уже сохранённые pending-сообщения ждут
повторного включения, не расходуя попытки. Повторы
Telegram имеют backoff/Retry-After; после исчерпания попыток сообщение остаётся
в dead, а не теряется (ручной retry через панель / RPC `outbox.retry`).
Перед retry убедитесь, что уведомление ещё актуально.

Гарантии: атомарная запись напоминания и его outbox, dedup событий/запусков,
недопущение повторного запуска прерванного run. В confirm-mode число уже
начатых запусков за окно плюс живых ожидающих подтверждений ограничено
тем же max_runs; повтор события не создаёт вторую кнопку, а разрешённое
или истёкшее подтверждение удаляет неотправленный запрос. Для внешнего получателя
уведомления гарантии exactly-once нет: если сообщение дошло до Telegram, но
процесс погиб до записи sent, повтор возможен. Уже начатый внешний side effect
не откатывается; interrupted run проверяет оператор, автоматическое повторение
опасных шагов запрещено. Завершение/snooze/cancel удаляет ещё не отправленные
устаревшие сообщения; уже находящиеся в полёте неотзываемы.

Retention по умолчанию: events 30, runs/steps и разрешённые подтверждения 90,
audit 180, sent outbox 7, processed messages 7 дней. Очистка при старте и
ежедневно (или RPC `housekeeping.run`); pending/dead outbox, напоминания и
незавершённые runs/подтверждения сохраняются. Сроки меняются в `retention`.
История не является бессрочным архивом.

Резервная копия (на остановленном сервисе; каталог назначения частный):

```sh
systemctl --user stop assistantd
umask 077
mkdir -p "$HOME/assistantd-backup"
sqlite3 "$HOME/.local/share/assistantd/state.db" ".backup '$HOME/assistantd-backup/state.db'"
sqlite3 "$HOME/assistantd-backup/state.db" 'PRAGMA integrity_check;'
cp -a "$HOME/.config/assistantd" "$HOME/assistantd-backup/config"
systemctl --user start assistantd
```

Не копируйте только активный state.db при живом WAL. Для восстановления
остановите сервис, сохраните отдельно текущую БД вместе с WAL/SHM, восстановите
копию с mode 0600 и проверьте владельца/конфиг перед запуском. Копии содержат
секреты/персональные данные.

## 3. Скрипты и песочница

Allowlist в `policy.yaml`; пример безопасного локального smoke-скрипта:

```sh
printf '#!/bin/sh\nprintf "smoke OK\\n"\n' > ~/.config/assistantd/scripts/smoke.sh
chmod 700 ~/.config/assistantd/scripts/smoke.sh
```

```yaml
scripts:
  smoke:
    path: scripts/smoke.sh
    timeout: 15s
    sandbox:
      read_write_paths: []
```

`assistant reload`. В Telegram используйте `/run smoke`, затем approve.
Автоматические и ручные allowlist-скрипты запускаются через `systemd-run --user`
с `NoNewPrivileges=yes`, `PrivateTmp=yes`, `RuntimeMaxSec`,
`ProtectSystem=strict` и явно разрешёнными `ReadWritePaths` (если нужны).
Не разрешайте запись в весь home, /etc или каталог с секретами. На некоторых
Linux-конфигурациях mount namespace для user units недоступен: проверьте
реальный запуск, не отключайте защиту автоматически при его отказе.
Это не сетевой sandbox и не изоляция от всех доступных пользователю секретов;
allowlist-скрипты должны быть доверенными. `/sh` по умолчанию выключен;
при явном включении он НЕ использует ProtectSystem=strict, поэтому не
включайте его ради обычного администрирования.

## 4. systemctl и sudoers (только опционально)

Предпочтительно управлять собственными user units без sudo: в policy укажите
`scope: user`, `sudo: false`, конкретный unit и подмножество start/stop/restart.

Для system scope с sudo используйте отдельный непривилегированный аккаунт,
свой тестовый root-owned unit, только точную команду и аргументы.
Пример для условного пользователя `assistantuser` и тестового
`assistantd-smoke.service` (не копируйте без адаптации):

```yaml
systemctl:
  - unit: assistantd-smoke.service
    scope: system
    actions: [restart]
    sudo: true
```

Администратор проверяет `/usr/bin/systemctl` и создаёт файл
`sudo visudo -f /etc/sudoers.d/assistantd-smoke` со строкой:

```sudoers
assistantuser ALL=(root) NOPASSWD: /usr/bin/systemctl restart assistantd-smoke.service
```

Проверить синтаксис `sudo visudo -c`. От аккаунта сервиса проверить разрешение
`sudo -n -l /usr/bin/systemctl restart assistantd-smoke.service` и отказ
`sudo -n -l /usr/bin/systemctl stop assistantd-smoke.service`.
Не разрешать произвольные unit, wildcard, shell, edit, daemon-reload, sudo ALL.
Убедитесь, что пользователь не может менять root-owned unit/его исполняемые
файлы, окружение и пути. Действие `systemctl` в executor проверяет эту policy
ещё раз и вызывает `sudo -n /usr/bin/systemctl restart …`.

**Важно:** штатный assistantd.service оставляет `NoNewPrivileges=true`; sudo
из такого демона не сможет повысить привилегии. Не меняйте это по умолчанию.
Если вам действительно нужно управление system unit, администратор должен
явно принять риск, настроить точечный sudoers, затем для этого отдельного
сервиса через `systemctl --user edit assistantd` добавить:

```ini
[Service]
NoNewPrivileges=no
```

Перечитать и перезапустить юнит, проверить `assistant doctor`, выполнить
разрешённое действие через тестовое confirm-правило и проверить отказ
неразрешённого. Если NoNewPrivileges унаследовано от user manager, эта
настройка не поможет; не ослабляйте глобальные ограничения для обхода.
Верните NoNewPrivileges=true и удалите sudoers, если привилегии не нужны.
Подробности: [systemd.exec](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html).

## 5. HTTP API и Tailscale Serve

HTTP выключен по умолчанию. Для локального API создайте случайный bearer:

```sh
umask 077
openssl rand -hex 32 > ~/.config/assistantd/secrets/api_token
chmod 600 ~/.config/assistantd/secrets/api_token
```

Добавьте в policy (не открывайте порт на публичном интерфейсе):

```yaml
network:
  http:
    enabled: true
    bind: 127.0.0.1
    port: 8787
    allowed_cidrs: ["127.0.0.1/32"]
    token_file: secrets/api_token
```

`assistant reload`; локальный запрос без токена должен дать 401.

```sh
curl -s -o /dev/null -w '%{http_code}\n' \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"system.status","params":{}}' \
  http://127.0.0.1:8787/rpc
# Передаём заголовок через stdin curl, не аргументы процессов.
printf 'header = "Authorization: Bearer %s"\n' "$(cat ~/.config/assistantd/secrets/api_token)" |
  curl -sS --config - -H 'Content-Type: application/json' \
    -d '{"jsonrpc":"2.0","id":1,"method":"system.status","params":{}}' \
    http://127.0.0.1:8787/rpc
```

Не используйте shell tracing, URL query с токеном, `curl -v` или логирование
заголовков. API использует TCP peer для CIDR, не X-Forwarded-For; 401 при
неверном токене, 403 за пределами CIDR, 429 при лимите неудачных auth,
413 при Python HTTP body больше 1 MiB. RPC дополнительно ограничивает
вложенность JSON до 128 уровней, ответ -32700 при превышении.
Web demo API имеет отдельные лимиты.

Для доступа с доверенных устройств, вошедших в тот же tailnet, установите и
авторизуйте Tailscale, ограничьте доступ к узлу/HTTPS-порту правилами tailnet,
на сервере выполните (при необходимости с участием администратора):

```sh
tailscale status
tailscale serve --bg http://127.0.0.1:8787
tailscale serve status
```

Следуйте подсказкам Tailscale об HTTPS/MagicDNS. Проверяйте URL, который
показал serve status, с другого разрешённого устройства через HTTPS
`https://<имя-узла>.<tailnet>.ts.net/rpc`, с тем же bearer, доставленным
безопасным способом. Повторите без токена (401) и с запрещённого tailnet
устройства (отказ на уровне tailnet). Serve проксирует TCP от localhost:
CIDR приложения видит loopback, поэтому разграничение tailnet пользователей
обеспечивают ACL/grants Tailscale плюс bearer приложения, а не X-Forwarded-For.
Не включайте Funnel. При удалении этой конфигурации используйте
`tailscale serve reset` только если на узле нет других нужных Serve-сервисов.
Официальная инструкция: [Tailscale Serve](https://tailscale.com/kb/1312/serve).

## 6. Приёмка по §14 спецификации

Автоматизированные проверки (из корня репозитория):

```sh
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m pytest -q
.venv/bin/python -m pytest -q tests/test_stage6.py tests/test_rule_engine.py \
  tests/test_outbox_sender.py tests/test_scheduler.py tests/test_housekeeping.py tests/test_daemon.py
```

Тесты этапа 6 используют временную БД и каналы-заменители, проверяют 100
одновременных напоминаний + ещё одно во время зависания Telegram, отказ и
повторы с сохранением очереди через reopen, дедупликацию и лимиты на 1500
событиях и два шторма confirm (500 повторов и 500 разных событий), SIGKILL дочернего процесса с сохранённым run,
актуальность конфигурации, права, редакцию ошибок, остановку core worker,
watchdog и retention. Полная suite включает интеграции этапов 1–5.

### Чеклист на настоящей целевой машине (не считается выполненным по unit-тестам)

Запишите версию commit, дату, окружение и результат каждого пункта.
Используйте тестовое окружение, не прерывайте работающий production.

- [ ] Установка с нуля по §1, reboot/выход из сессии с linger, юнит active, READY и doctor OK (настроенные каналы/мониторы).
- [ ] CLI и Telegram /status, напоминание через 1 минуту; кнопки готово/отложить; чужие user_id и callback игнорируются.
- [ ] Пропущенное напоминание: остановить демон, дождаться дедлайна, запустить, получить пометку «Пропущено»; один dedup на канал.
- [ ] Тестовый disk monitor с низкими порогами, debounce, warn/crit/recovery; тестовое правило с echo/notify; dry-run, confirm approve/deny/expire, повторный approve, лимит и breaker.
- [ ] Jobs (cron/interval/at, misfire, без перекрытий), отключённая Ollama не останавливает slash-команды и jobs.
- [ ] Реальный systemd-run sandbox: smoke, запись только в тестовый ReadWritePaths, отказ записи в другой заранее подготовленный каталог; таймаут/отмена завершают transient unit (проверить systemctl --user). /sh выключен; если предусмотрен opt-in, отдельно проверить подтверждение/таймаут/макс. вывод и безопасные аргументы. Никаких разрушительных команд.
- [ ] Прервать тестовый run через SIGKILL main process, убедиться в рестарте, статусе interrupted и алерте, отсутствии повторного внешнего действия. Проверить очередь/напоминания и debounce/misfire.
- [ ] Watchdog: на тестовом юните запомнить MainPID/NRestarts (`systemctl --user show assistantd -p MainPID -p NRestarts`), временно остановить main process SIGSTOP (`systemctl --user kill --kill-whom=main --signal=SIGSTOP assistantd`). Дождаться watchdog timeout и перезапуска, проверить новый PID, NRestarts, журнал и doctor. Ограничить ожидание 2–3 минутами; если юнит завис, SIGCONT, stop/start и расследование, не считать тест успешным.
- [ ] Шторм алертов и 100 тестовых напоминаний на отдельном канале; недоступность Telegram (fault injection через панель или тестовая сетевая изоляция), desktop/планировщик продолжают работать, после восстановления очередь ретраится, dead сохраняются.
- [ ] Retention: на временной БД с заранее состаренными тестовыми строками запустить housekeeping, проверить удаление только истёкших строк, сохранность pending/dead, активных runs/подтверждений и напоминаний.
- [ ] При необходимости sudoers: реальное разрешённое действие на отдельном unit и отказ другого; без sudo (дефолт) unit сохраняет NoNewPrivileges=true.
- [ ] HTTP: loopback с корректным/неверным/отсутствующим токеном, отказ CIDR, rate limit. Отдельно — доступ через Serve c другого устройства и отказ по tailnet ACL, tailscale_status с выключенным тестовым пиром.
- [ ] Секреты отсутствуют в выводе doctor, журнале, аудите; права конфигурации, secrets, SQLite и сокета, резервное копирование/восстановление на тестовом экземпляре.

Этап 6 считается полностью принятым только после прохождения этого чеклиста
на целевой системе. Наличие PR и успешная suite сами по себе недостаточны.
