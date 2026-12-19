# Задача #4: [Stage 1 / Python] Tasks 1–4: каркас, policy.yaml, миграции и репозитории

Вы — исполнитель этой задачи в проекте `assistantd`. Работайте строго по брифу и не расширяйте объём.

## 1. Где работать

Работайте в своём рабочем каталоге. Пакет задачи опубликован в репозитории проекта: каталог `issue-4` ветки `packets`. Открывайте файлы только по ссылкам из раздела 2 — каждая ведёт на небольшой файл; остальной репозиторий читать не нужно, это расходует лимит.

Запрещено: выходить за пределы рабочего каталога; выполнять `git commit`, `git push`, менять ветки (шаги «Commit» в плане пропускайте — коммит и PR делает конвейер); обращаться к сети, кроме открытия ссылок из этого брифа и установки зависимостей; добавлять личные данные, токены, пароли, пути вида `/home/<имя>`.

## 2. Прочитать сначала

1. План: цель, архитектура, стек, Global Constraints и Review Focus — [plan/header.md](https://github.com/Revaks/assistantd/blob/packets/issue-4/plan/header.md).
2. Отчёт предыдущего исполнителя — часть задачи уже сделана, не переделывайте её, а продолжайте с незаконченного: [PREVIOUS_RESULT.md](https://github.com/Revaks/assistantd/blob/packets/issue-4/PREVIOUS_RESULT.md).
3. План, Task 3 — [plan/task-3.md](https://github.com/Revaks/assistantd/blob/packets/issue-4/plan/task-3.md).
4. План, Task 4 — [plan/task-4.md](https://github.com/Revaks/assistantd/blob/packets/issue-4/plan/task-4.md).
5. План, Stage 1 Definition of Done — [plan/dod.md](https://github.com/Revaks/assistantd/blob/packets/issue-4/plan/dod.md).
6. Спека, §5.2 — [spec/section-5.2.md](https://github.com/Revaks/assistantd/blob/packets/issue-4/spec/section-5.2.md).
7. Спека, §6.2 — [spec/section-6.2.md](https://github.com/Revaks/assistantd/blob/packets/issue-4/spec/section-6.2.md).
8. Файлы проекта (13): [src/assistantd/timeutil.py](https://github.com/Revaks/assistantd/blob/packets/issue-4/src/assistantd/timeutil.py), [tests/test_timeutil.py](https://github.com/Revaks/assistantd/blob/packets/issue-4/tests/test_timeutil.py), [NEXT_STEPS.md](https://github.com/Revaks/assistantd/blob/a54c4de6fdaabd979e4ec48482fdff7a058746f5/NEXT_STEPS.md), [README.md](https://github.com/Revaks/assistantd/blob/a54c4de6fdaabd979e4ec48482fdff7a058746f5/README.md), [assistantd.service](https://github.com/Revaks/assistantd/blob/a54c4de6fdaabd979e4ec48482fdff7a058746f5/assistantd.service), [docs/STAGE1-WEB-STATUS.md](https://github.com/Revaks/assistantd/blob/a54c4de6fdaabd979e4ec48482fdff7a058746f5/docs/STAGE1-WEB-STATUS.md), [pyproject.toml](https://github.com/Revaks/assistantd/blob/a54c4de6fdaabd979e4ec48482fdff7a058746f5/pyproject.toml), [src/assistantd/__init__.py](https://github.com/Revaks/assistantd/blob/a54c4de6fdaabd979e4ec48482fdff7a058746f5/src/assistantd/__init__.py), [src/assistantd/cli.py](https://github.com/Revaks/assistantd/blob/a54c4de6fdaabd979e4ec48482fdff7a058746f5/src/assistantd/cli.py), [src/assistantd/daemon.py](https://github.com/Revaks/assistantd/blob/a54c4de6fdaabd979e4ec48482fdff7a058746f5/src/assistantd/daemon.py), [src/assistantd/store.py](https://github.com/Revaks/assistantd/blob/a54c4de6fdaabd979e4ec48482fdff7a058746f5/src/assistantd/store.py), [tests/test_audit.py](https://github.com/Revaks/assistantd/blob/a54c4de6fdaabd979e4ec48482fdff7a058746f5/tests/test_audit.py), [tests/test_core.py](https://github.com/Revaks/assistantd/blob/a54c4de6fdaabd979e4ec48482fdff7a058746f5/tests/test_core.py).

## 3. Объём

Можно создавать и менять:
- `src/assistantd/**`, `tests/**`
- `pyproject.toml`, `assistantd.service`, `systemd/**`

Не трогать:
- веб-стенд: `src/app/**`, `src/components/**`, `src/core/**`, `src/lib/**`, `src/db/**`, `package.json`, `package-lock.json`, `server.mjs`
- `.github/**`, `.agents/**`, `.gitignore`, `tools/**`
- документы (`*.md`), если задача прямо их не требует

Задачи плана в этом куске: Task 3, Task 4.

## 4. Жёсткие ограничения

- Python ≥ 3.12, пакет `assistantd` в `src/`; таймстемпы — ISO 8601 UTC с миллисекундами и `Z`.
- Токены (`api_token`, `telegram_token`) никогда не попадают в логи, аудит, сообщения об ошибках и YAML.
- `network.http.enabled` по умолчанию `false`; каталог сокета `0700`, сам сокет `0600`.
- Полный список — в разделе «Global Constraints» выдержки из плана; отклоняться от него нельзя.

## 5. Критерий готовности

Выполните команды в своём рабочем каталоге проекта и приведите их вывод в `RESULT.md`:

```sh
python3 -m venv .venv            # если .venv ещё нет
.venv/bin/pip install -e .       # зависимости из pyproject.toml
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
```

Ожидается: тесты зелёные, существующие `tests/test_core.py` и `tests/test_audit.py` продолжают проходить; критерии готовности из текста задачи выполнены.

## 6. Порядок работы

Выполняйте задачи плана по порядку. После каждой задачи прогоняйте тесты и дописывайте итог в `RESULT.md`. Если понимаете, что не успеваете выполнить всё, остановитесь на границе задачи и честно опишите, что осталось. Никогда не ослабляйте и не удаляйте тест, чтобы получить зелёный результат.

## 7. Результат

Верните результат **текстом в ответе**. Для каждого нового и изменённого файла — отдельный блок:

```
===== ФАЙЛ: путь/в/репозитории =====
<полное содержимое файла целиком, без markdown-ограждений>
===== КОНЕЦ ФАЙЛА =====
```

Файл `RESULT.md` приведите в том же формате. Неизменённые файлы не повторяйте. Если интерфейс позволяет скачать архив — приложите его с теми же файлами в исходных путях.

```markdown
# RESULT — issue #4

## Сделано
- Task 1: … (по каждой задаче плана)

## Файлы
- путь — создан/изменён

## Проверки
$ <команда>
<вывод>

## Не сделано / препятствия

## Допущения и вопросы
```

## 8. Исходная формулировка задачи

Задача для агента-исполнителя. Источник истины: `docs/superpowers/specs/2026-12-19-local-assistant-design.md` и `docs/superpowers/plans/2026-12-19-local-assistant-stage1.md` (Tasks 1–4). Контекст текущего состояния: `NEXT_STEPS.md`, `docs/STAGE1-WEB-STATUS.md`.

**Цель:** привести Python-срез (`src/assistantd/`) к структуре плана Этапа 1 в части фундамента (Tasks 1–4), не ломая текущий рабочий срез напоминаний.

**Объём:**
- Task 1: зависимости в `pyproject.toml`, `paths.py` (XDG-пути), расширенный `timeutil.py` (формат UTC с мс, парсинг ISO/duration, расчёт `at`/`in` с локальной таймзоной), тесты.
- Task 2: `config/models.py` + `config/loader.py` — `policy.yaml` по спеке §5.2 через pydantic v2 (`extra=forbid`), дефолты, валидация CIDR, путей скриптов, прав/длины `api_token` и `telegram_token`, `config_hash`, атомарный `reload()` с last-known-good; ошибки не должны содержать секреты.
- Task 3: `store/db.py` (WAL, `isolation_level=None`, вложенные savepoint-транзакции), `store/migrations.py` (полная схема §6.2 из 12 таблиц, версионированные миграции, `UnsupportedSchemaError`), `store/meta.py`, `audit.py` (`AuditLogger`, `redact_args`).
- Task 4: `store/reminders.py`, `store/outbox.py`, `store/processed.py` с интерфейсами из плана Task 4.
- Существующие `daemon.py`/`cli.py` и тесты `tests/test_core.py`, `tests/test_audit.py` должны продолжать работать (обновить импорты/шим при необходимости); новое покрытие — по плану.
- Веб-стенд и Telegram не трогать — это следующие задачи.

**Ограничения:** ветка от `main` + PR; без персональных данных и секретов; Python ≥ 3.12; зависимости ставятся в `.venv`; тесты запускаются `PYTHONPATH=src python3 -m unittest discover -s tests -v` (или pytest, если добавишь его в dev-зависимости — тогда укажи команду в PR).

**Критерии готовности:** все тесты Tasks 1–4 и существующие тесты проходят; схема создаёт все 12 таблиц; невалидный конфиг отклоняется с понятной ошибкой без утечки токена; `reload()` сохраняет last-known-good; в PR — список изменённых файлов и вывод тестов.

