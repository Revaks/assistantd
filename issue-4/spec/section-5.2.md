### 5.2. policy.yaml

```yaml
telegram:
  allowed_user_ids: [100000001]     # пример; укажите свой Telegram user_id; обязателен, если канал включён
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
