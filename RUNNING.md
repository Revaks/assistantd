# assistantd — первый вертикальный срез

Ранний Python-срез: напоминания, Unix-сокет JSON-RPC, CLI и доставка через `notify-send`. Это ещё не полный Этап 1 из спецификации и плана — YAML-конфиг, Telegram, HTTP API, ретраи outbox и остальные задачи плана пока не реализованы.

## Автономная часть (Linux, Python 3.12+, systemd --user)

Запускать от обычного пользователя. Для оповещений нужен `notify-send` из libnotify и работающий сервер уведомлений в пользовательской сессии.

```sh
V=$HOME/.local/share/assistantd/venv
python3 -m venv "$V"
"$V/bin/pip" install .
mkdir -p ~/.config/systemd/user
install -m644 assistantd.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now assistantd
"$V/bin/assistant" add 10m 'Сделать перерыв'
"$V/bin/assistant" list
# Подставьте номер из списка
"$V/bin/assistant" snooze 1 5m
"$V/bin/assistant" done 1
```

`cancel ID` отменяет напоминание. Время в списке — UTC. База: `$XDG_STATE_HOME/assistantd/state.db` (по умолчанию `~/.local/state/assistantd/state.db`). Только демон открывает базу. Сокет: `$XDG_RUNTIME_DIR/assistantd/control.sock`. При старте обрабатываются пропущенные напоминания. `notified` означает постановку в очередь, не подтверждение получения. После неудачной попытки desktop запись остаётся в outbox как dead. После сбоя между отправкой и фиксацией возможен повтор.

Тесты: `PYTHONPATH=src python3 -m unittest discover -s tests -v`.

## Что дальше

Проект развивается по спецификации и плану:

- [Дизайн и спецификация](docs/superpowers/specs/2026-12-19-local-assistant-design.md)
- [План реализации — Этап 1](docs/superpowers/plans/2026-12-19-local-assistant-stage1.md)

Telegram, сетевой HTTP RPC, конфигурация, аудит и ретраи outbox пока не реализованы.
