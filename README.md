# assistantd

Локальный автономный ИИ-ассистент для Linux-системы: напоминания и таймеры, мониторинг состояния с алертами, автоматические реакции по правилам, управление через Telegram, локальную сеть и Tailscale. В перспективе — запуск скриптов и цепочек по расписанию и LLM-управленец.

## Документы

- [Дизайн и спецификация](docs/superpowers/specs/2026-12-19-local-assistant-design.md)
- [План реализации — Этап 1](docs/superpowers/plans/2026-12-19-local-assistant-stage1.md)
- [Замечания и следующие шаги](NEXT_STEPS.md)
- [Статус веб-стенда Этапа 1](docs/STAGE1-WEB-STATUS.md)

## Код

- **Python-демон** (`src/assistantd/`): напоминания на интервал и абсолютное время, Unix-сокет, CLI, systemd, доставка через `notify-send`, журнал событий. Инструкция — раздел «Автономная часть» в [RUNNING.md](RUNNING.md).
- **Веб-стенд Этапа 1** (Next.js + TypeScript-эталонное ядро): встроенное ядро повторяет контракты плана (12 таблиц, outbox с ретраями, JSON-RPC, аудит, policy, doctor), HTTP JSON-RPC `/api/rpc`, панель с SSE; умеет работать без PostgreSQL (память) или проксировать вызовы в Unix-сокет Python-демона. Инструкция — [RUNNING.md](RUNNING.md), детали и проверки — [docs/STAGE1-WEB-STATUS.md](docs/STAGE1-WEB-STATUS.md).

Конфигурация YAML, Telegram-команды и полный перенос Python-демона на план Этапа 1 (Tasks 1–15) ещё не реализованы.
