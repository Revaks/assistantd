"""Manual control from Telegram (spec §10.2, levels 2-3): commands, confirmations, policy and audit."""

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from assistantd.audit import AuditLogger
from assistantd.channels.telegram_commands import (
    BUTTON_CANCEL,
    BUTTON_RUN,
    NO_MANUAL,
    UNKNOWN_BUTTON,
    TelegramCommandHandler,
    recover_confirmations,
    stale_manual_units,
)
from assistantd.config.models import PolicyConfig
from assistantd.manual_run import KIND_SCRIPT, KIND_SHELL, ManualOutcome, ManualRunner
from assistantd.reminders import ReminderService
from assistantd.store.confirmations import APPROVED, DENIED, EXPIRED, PENDING, ConfirmationRepo
from assistantd.store.db import Database
from assistantd.store.migrations import apply_migrations
from assistantd.store.outbox import OutboxRepo
from assistantd.store.processed import ProcessedRepo
from assistantd.store.reminders import ReminderRepo

T0 = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
SCRIPT = "scripts/backup.sh"
ME = dict(user_id=1, chat_id=1, chat_type="private")


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now

    def advance(self, delta):
        self.now += delta


class Executor:
    """Fake of manual_run.execute_command: records the prepared argv and returns a canned outcome."""

    def __init__(self):
        self.calls = []
        self.outcome = ManualOutcome(exit_code=0, stdout="готово\n")
        self.gate = None
        self.started = asyncio.Event()
        self.cancelled = False

    async def __call__(self, argv, *, timeout_seconds, max_output, grace_seconds, unit=None):
        self.calls.append({"argv": list(argv), "timeout": timeout_seconds, "max_output": max_output,
                           "unit": unit})
        self.started.set()
        if self.gate is not None:
            try:
                await self.gate.wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        return self.outcome


def policy_doc(*, allowed=(1,), confirm=True, shell_enabled=True, shell_timeout="60s", shell_max=4096,
               dry_run=False, scripts=True):
    return {
        "telegram": {"allowed_user_ids": list(allowed), "manual": {
            "confirm": confirm,
            "shell": {"enabled": shell_enabled, "timeout": shell_timeout, "max_output": shell_max}}},
        "scripts": {"backup": {"path": SCRIPT, "timeout": "30s", "sandbox": {
            "read_write_paths": ["/tmp"], "memory_max": "256M", "cpu_quota": "50%"}}} if scripts else {},
        "defaults": {"dry_run": dry_run},
    }


def build(tmp_path, *, allowed=(1,), confirm=True, shell_enabled=True, shell_timeout="60s", shell_max=4096,
          dry_run=False, manual=True):
    tmp_path.mkdir(parents=True, exist_ok=True)
    db = Database(tmp_path / "s.db")
    db.open()
    apply_migrations(db.conn)
    repo, outbox, processed = ReminderRepo(db), OutboxRepo(db), ProcessedRepo(db)
    audit = AuditLogger(db)
    svc = ReminderService(db=db, repo=repo, outbox=outbox, desktop_enabled=lambda: True,
                          telegram_enabled=lambda: True, now=lambda: T0, audit=audit)
    (tmp_path / "scripts").mkdir(exist_ok=True)
    script = tmp_path / SCRIPT
    script.write_text("#!/bin/sh\nexit 0\n")
    os.chmod(script, 0o755)
    holder = {"policy": PolicyConfig.model_validate(policy_doc(
        allowed=allowed, confirm=confirm, shell_enabled=shell_enabled,
        shell_timeout=shell_timeout, shell_max=shell_max, dry_run=dry_run))}
    clock, executor = Clock(), Executor()
    confirmations = ConfirmationRepo(db)
    options = dict(db=db, reminders=svc, outbox=outbox, processed=processed,
                   allowed_user_ids=set(allowed), status_provider=lambda: "STATUS", now=clock)
    if manual:
        runner = ManualRunner(config_dir=tmp_path, policy_provider=lambda: holder["policy"],
                              home=tmp_path / "home", execute=executor)
        handler = TelegramCommandHandler(**options, confirmations=confirmations, manual=runner, audit=audit)
    else:
        runner = None
        handler = TelegramCommandHandler(**options)
    return SimpleNamespace(db=db, repo=repo, outbox=outbox, audit=audit, confirmations=confirmations,
                           runner=runner, handler=handler, executor=executor, holder=holder, clock=clock,
                           tmp_path=tmp_path)


async def send(s, update_id, text=None, callback_data=None, **who):
    return await s.handler.handle_update(update_id=update_id, text=text, callback_data=callback_data,
                                         **{**ME, **who})


def payloads(s):
    return [m.payload for m in s.outbox.due(s.clock.now + timedelta(seconds=1))]


def texts(s):
    return [p["text"] for p in payloads(s)]


def audit_rows(s):
    return [(r[0], r[1], r[2], r[3], r[4], r[5]) for r in s.db.conn.execute(
        "SELECT actor, actor_id, action, target, result, detail FROM audit_log ORDER BY id")]


def last_args(s):
    row = s.db.conn.execute("SELECT args_redacted_json FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
    return json.loads(row[0])


# --- request, buttons and audit --------------------------------------------


async def test_run_requests_confirmation_with_the_exact_command_and_buttons(tmp_path):
    s = build(tmp_path)
    assert await send(s, 1, "/run backup --fast") is True
    assert s.executor.calls == []
    row = s.confirmations.get(1)
    assert row is not None
    assert (row.kind, row.def_type, row.def_id, row.status, row.user_id, row.channel) == (
        KIND_SCRIPT, "manual", "backup", PENDING, 1, "telegram")
    assert {k: v for k, v in row.payload.items() if k != "unit"} == {
        "script": "backup", "args": ["--fast"], "chat_id": 1}
    assert row.payload["unit"].startswith("assistantd-manual-")
    assert (row.created_at, row.expires_at) == (T0, T0 + timedelta(minutes=10))
    message = payloads(s)[0]
    assert message["chat_id"] == 1
    assert "Подтвердите выполнение:" in message["text"] and "/run backup --fast" in message["text"]
    assert str((tmp_path / SCRIPT).resolve()) in message["text"] and "таймаут: 30 с" in message["text"]
    assert message["inline_keyboard"] == [[
        {"text": BUTTON_RUN, "callback_data": "manual:approve:1"},
        {"text": BUTTON_CANCEL, "callback_data": "manual:deny:1"}]]
    assert audit_rows(s) == [("user", "1", "manual.run_script", "backup", "requested", "confirmation 1")]
    assert last_args(s) == {"script": "backup", "args": ["--fast"]}


async def test_approve_runs_the_prepared_command_and_posts_the_result(tmp_path):
    s = build(tmp_path)
    await send(s, 1, "/run backup --fast")
    assert await send(s, 2, callback_data="manual:approve:1") is True
    await s.handler.wait_background()
    assert len(s.executor.calls) == 1
    call = s.executor.calls[0]
    argv = call["argv"]
    separator = argv.index("--")
    assert argv[separator:] == ["--", str((tmp_path / SCRIPT).resolve()), "--fast"]
    assert f"--working-directory={tmp_path / 'scripts'}" in argv
    for prop in ("NoNewPrivileges=yes", "PrivateTmp=yes", "RuntimeMaxSec=30s", "ProtectSystem=strict",
                 "ReadWritePaths=/tmp", "MemoryMax=256M", "CPUQuota=50%"):
        assert prop in argv
    assert (call["timeout"], call["max_output"]) == (30, 65536)
    assert call["unit"].startswith("assistantd-manual-") and f"--unit={call['unit']}" in argv
    row = s.confirmations.get(1)
    assert row.payload["unit"] == call["unit"]          # исполняется ровно тот юнит, что записан в payload
    assert (row.status, row.resolved_at) == (APPROVED, T0)
    messages = texts(s)
    assert messages[1] == "▶️ Запускаю…"
    assert messages[2].startswith("✅ Скрипт «backup» выполнен (код 0)")
    assert "stdout:\nготово" in messages[2]
    assert audit_rows(s) == [
        ("user", "1", "manual.run_script", "backup", "requested", "confirmation 1"),
        ("user", "1", "manual.run_script", "backup", "ok", "exit=0 timeout=False"),
    ]


async def test_deny_cancels_and_a_later_press_does_nothing(tmp_path):
    s = build(tmp_path)
    await send(s, 1, "/run backup")
    assert await send(s, 2, callback_data="manual:deny:1") is True
    row = s.confirmations.get(1)
    assert (row.status, row.resolved_at) == (DENIED, T0)
    assert s.executor.calls == []
    assert texts(s)[-1] == "❌ Отменено."
    assert audit_rows(s)[-1] == ("user", "1", "manual.run_script", "backup", "denied", "denied_by_user")
    assert await send(s, 3, callback_data="manual:approve:1") is True
    assert texts(s)[-1] == "Ошибка: подтверждение уже обработано."
    assert s.executor.calls == []
    assert len(audit_rows(s)) == 2


async def test_double_approve_while_running_runs_once(tmp_path):
    s = build(tmp_path)
    await send(s, 1, "/run backup")
    s.executor.gate = asyncio.Event()
    assert await send(s, 2, callback_data="manual:approve:1") is True
    await asyncio.wait_for(s.executor.started.wait(), 2.0)
    row = s.confirmations.get(1)
    assert (row.status, row.resolved_at) == (APPROVED, None)
    assert await send(s, 3, callback_data="manual:approve:1") is True
    assert texts(s)[-1] == "Ошибка: подтверждение уже выполняется."
    assert await send(s, 4, callback_data="manual:deny:1") is True
    assert texts(s)[-1] == "Ошибка: подтверждение уже выполняется."
    assert len(s.executor.calls) == 1
    s.executor.gate.set()
    await s.handler.wait_background()
    assert len(s.executor.calls) == 1
    row = s.confirmations.get(1)
    assert (row.status, row.resolved_at) == (APPROVED, T0)
    terminal = [r for r in audit_rows(s) if r[4] == "ok"]
    assert len(terminal) == 1


async def test_expired_confirmation_is_refused_and_swept(tmp_path):
    s = build(tmp_path)
    await send(s, 1, "/run backup")
    await send(s, 2, "/run backup")
    s.clock.advance(timedelta(minutes=10))
    assert await send(s, 3, callback_data="manual:approve:1") is True
    assert texts(s)[-1] == "Ошибка: подтверждение истекло."
    assert s.executor.calls == []
    first = s.confirmations.get(1)
    assert (first.status, first.resolved_at) == (EXPIRED, T0 + timedelta(minutes=10))
    # второй тоже просрочен и переведён в expired при обработке обновления
    second = s.confirmations.get(2)
    assert (second.status, second.resolved_at) == (EXPIRED, T0 + timedelta(minutes=10))
    kinds = [(r[2], r[4], r[5]) for r in audit_rows(s)]
    assert kinds == [
        ("manual.run_script", "requested", "confirmation 1"),
        ("manual.run_script", "requested", "confirmation 2"),
        ("manual.run_script", "expired", "expired"),
        ("manual.run_script", "expired", "expired"),
    ]
    assert await send(s, 4, callback_data="manual:deny:1") is True
    assert texts(s)[-1] == "Ошибка: подтверждение истекло."


async def test_unrelated_update_sweeps_overdue_confirmations(tmp_path):
    s = build(tmp_path)
    await send(s, 1, "/run backup")
    s.clock.advance(timedelta(minutes=11))
    assert await send(s, 2, "/status") is True
    assert texts(s)[-1] == "STATUS"
    assert s.confirmations.get(1).status == EXPIRED
    assert [r[4] for r in audit_rows(s)] == ["requested", "expired"]
    assert s.executor.calls == []


# --- foreign user, wrong chat, bad buttons ---------------------------------


async def test_foreign_allowlisted_user_and_wrong_chat_cannot_press_the_button(tmp_path):
    s = build(tmp_path, allowed=(1, 2))
    await send(s, 1, "/run backup")
    assert await send(s, 2, callback_data="manual:approve:1", user_id=2, chat_id=1) is True
    assert texts(s)[-1] == "Ошибка: это подтверждение создано другим пользователем."
    assert audit_rows(s)[-1] == ("user", "2", "manual.run_script", "backup", "denied", "not_requester")
    assert s.confirmations.get(1).status == PENDING
    assert await send(s, 3, callback_data="manual:approve:1", user_id=1, chat_id=99) is True
    assert texts(s)[-1] == "Ошибка: это подтверждение создано в другом чате."
    assert audit_rows(s)[-1] == ("user", "1", "manual.run_script", "backup", "denied", "chat_mismatch")
    assert s.confirmations.get(1).status == PENDING
    assert s.executor.calls == []
    # чужой (не allowlisted) и групповой чат игнорируются молча
    before_audit, before_texts = len(audit_rows(s)), len(texts(s))
    assert await send(s, 4, callback_data="manual:approve:1", user_id=3, chat_id=1) is False
    assert await send(s, 5, callback_data="manual:approve:1", chat_id=-5, chat_type="group") is False
    assert len(audit_rows(s)) == before_audit and len(texts(s)) == before_texts
    # а свой пользователь в своём чате подтверждает
    assert await send(s, 6, callback_data="manual:approve:1") is True
    await s.handler.wait_background()
    assert len(s.executor.calls) == 1 and s.confirmations.get(1).status == APPROVED


async def test_unknown_manual_buttons_and_confirmation_ids_get_an_error(tmp_path):
    s = build(tmp_path)
    assert await send(s, 1, callback_data="manual:approve:x") is True
    assert texts(s)[-1] == UNKNOWN_BUTTON
    assert await send(s, 2, callback_data="manual:approve:99") is True
    assert texts(s)[-1] == "Ошибка: подтверждение #99 не найдено."
    # строка подтверждения не ручного вида — чужая кнопка
    other = s.confirmations.create(kind="rule_confirm", def_type="rule", def_id="r1", payload={},
                                   channel="telegram", user_id=1, created_at=T0,
                                   expires_at=T0 + timedelta(minutes=5))
    assert await send(s, 3, callback_data=f"manual:approve:{other}") is True
    assert texts(s)[-1] == UNKNOWN_BUTTON
    assert s.executor.calls == []


# --- /sh -------------------------------------------------------------------


async def test_sh_is_disabled_by_default_and_refused_with_audit(tmp_path):
    s = build(tmp_path, shell_enabled=False)
    assert await send(s, 1, "/sh echo hi") is True
    assert "выключен в policy" in texts(s)[-1]
    assert s.confirmations.count_pending_for_user(1) == 0
    assert audit_rows(s) == [("user", "1", "manual.shell", "shell", "denied", "disabled")]
    assert last_args(s) == {"command": "echo hi"}
    assert s.executor.calls == []


async def test_sh_enabled_requests_confirmation_and_runs_in_the_shell(tmp_path):
    s = build(tmp_path, shell_enabled=True, shell_timeout="45s", shell_max=2048)
    assert await send(s, 1, "/sh echo -n hi") is True
    row = s.confirmations.get(1)
    assert (row.kind, row.def_id) == (KIND_SHELL, "shell")
    assert {k: v for k, v in row.payload.items() if k != "unit"} == {"command": "echo -n hi", "chat_id": 1}
    assert row.payload["unit"].startswith("assistantd-manual-")
    message = texts(s)[0]
    assert "/sh echo -n hi" in message
    assert f"рабочий каталог: {tmp_path / 'home'}" in message and "таймаут: 45 с" in message
    assert await send(s, 2, callback_data="manual:approve:1") is True
    await s.handler.wait_background()
    call = s.executor.calls[0]
    argv = call["argv"]
    separator = argv.index("--")
    assert argv[separator:] == ["--", "/bin/sh", "-c", "echo -n hi"]
    assert f"--working-directory={tmp_path / 'home'}" in argv
    props = [argv[i + 1] for i, item in enumerate(argv) if item == "-p"]
    assert props == ["NoNewPrivileges=yes", "PrivateTmp=yes", "RuntimeMaxSec=45s"]
    assert not any(prop.startswith("ProtectSystem") for prop in props)
    assert (call["timeout"], call["max_output"]) == (45, 2048)
    assert row.payload["unit"] == call["unit"]
    assert texts(s)[-1].startswith("✅ Команда выполнена (код 0)")
    assert audit_rows(s)[-1] == ("user", "1", "manual.shell", "shell", "ok", "exit=0 timeout=False")


# --- confirm: false, limits, dry_run, bad input ----------------------------


async def test_run_without_confirmation_starts_at_once_and_audits_immediate(tmp_path):
    s = build(tmp_path, confirm=False)
    assert await send(s, 1, "/run backup") is True
    assert texts(s)[-1] == "⏳ Запускаю…"
    assert s.confirmations.count_pending_for_user(1) == 0
    assert s.executor.calls == []
    await s.handler.wait_background()
    assert len(s.executor.calls) == 1
    assert audit_rows(s) == [
        ("user", "1", "manual.run_script", "backup", "requested", "immediate"),
        ("user", "1", "manual.run_script", "backup", "ok", "exit=0 timeout=False"),
    ]


async def test_pending_limit_is_eight_per_user(tmp_path):
    s = build(tmp_path)
    for index in range(1, 9):
        assert await send(s, index, "/run backup") is True
    assert s.confirmations.count_pending_for_user(1) == 8
    assert await send(s, 9, "/run backup") is True
    assert "слишком много ожидающих подтверждений" in texts(s)[-1]
    assert s.confirmations.count_pending_for_user(1) == 8
    assert audit_rows(s)[-1] == ("user", "1", "manual.run_script", "backup", "denied", "too_many_pending")
    # другой пользователь не задет
    s.holder["policy"] = PolicyConfig.model_validate(policy_doc(allowed=(1, 2)))
    s.handler.allowed_user_ids.add(2)
    assert await send(s, 10, "/run backup", user_id=2, chat_id=2) is True
    assert "Подтвердите выполнение" in texts(s)[-1]


async def test_running_limit_is_four_manual_commands(tmp_path):
    s = build(tmp_path, confirm=False)
    s.executor.gate = asyncio.Event()
    for index in range(1, 5):
        assert await send(s, index, "/run backup") is True
    assert await send(s, 5, "/run backup") is True
    assert "уже выполняется 4" in texts(s)[-1]
    assert audit_rows(s)[-1] == ("user", "1", "manual.run_script", "backup", "denied", "busy")
    s.executor.gate.set()
    await s.handler.wait_background()
    assert len(s.executor.calls) == 4


async def test_dry_run_blocks_every_manual_command_even_with_confirm_false(tmp_path):
    for confirm in (True, False):
        s = build(tmp_path / f"dry-{confirm}", dry_run=True, confirm=confirm, shell_enabled=True)
        assert await send(s, 1, "/run backup") is True
        assert "dry_run" in texts(s)[-1]
        assert s.confirmations.count_pending_for_user(1) == 0
        assert audit_rows(s)[-1] == ("user", "1", "manual.run_script", "backup", "denied", "dry_run")
        assert await send(s, 2, "/sh echo hi") is True
        assert "dry_run" in texts(s)[-1]
        assert s.confirmations.count_pending_for_user(1) == 0
        assert audit_rows(s)[-1] == ("user", "1", "manual.shell", "shell", "denied", "dry_run")
        assert await send(s, 3, "/status") is True
        assert texts(s)[-1] == "STATUS"
        await s.handler.wait_background()
        assert s.executor.calls == []


async def test_bad_manual_input_creates_nothing_and_writes_the_reason_to_the_audit(tmp_path):
    s = build(tmp_path, shell_enabled=True)
    cases = [
        (1, "/run", "нужно имя"),
        (2, "/run 'unclosed", "кавычки"),
        (3, "/run missing", "не найден"),
        (4, "/run backup " + "a" * 4097, "длиннее 4096"),
        (5, "/run backup " + " ".join(["x"] * 33), "слишком много аргументов"),
        (6, "/sh", "нужна команда"),
    ]
    for update_id, text, needle in cases:
        assert await send(s, update_id, text) is True
        assert needle in texts(s)[-1], (text, texts(s)[-1])
    assert s.confirmations.count_pending_for_user(1) == 0
    assert s.executor.calls == []
    rows = audit_rows(s)
    assert [r[2] for r in rows[:5]] == ["manual.run_script"] * 5
    assert all(r[4] == "error" for r in rows[:5])
    assert rows[5] == ("user", "1", "manual.shell", "shell", "error", "empty command")
    # payload/args не содержат секретов, но фиксируют попытку
    assert rows[2][3] == "missing"


# --- policy revalidation ---------------------------------------------------


async def test_approve_revalidates_the_policy_for_scripts_and_shell(tmp_path):
    # скрипт убрали из policy после запроса
    s = build(tmp_path / "script")
    await send(s, 1, "/run backup")
    s.holder["policy"] = PolicyConfig.model_validate(policy_doc(scripts=False))
    assert await send(s, 2, callback_data="manual:approve:1") is True
    assert "не найден" in texts(s)[-1]
    row = s.confirmations.get(1)
    assert (row.status, row.resolved_at) == (DENIED, T0)
    assert audit_rows(s)[-1] == ("user", "1", "manual.run_script", "backup", "denied", "скрипт или job «backup» не найден")
    assert s.executor.calls == []

    # /sh выключили после запроса
    s = build(tmp_path / "shell", shell_enabled=True)
    await send(s, 1, "/sh echo hi")
    s.holder["policy"] = PolicyConfig.model_validate(policy_doc(shell_enabled=False))
    assert await send(s, 2, callback_data="manual:approve:1") is True
    assert "выключен в policy" in texts(s)[-1]
    row = s.confirmations.get(1)
    assert (row.status, row.resolved_at) == (DENIED, T0)
    assert audit_rows(s)[-1][4] == "denied" and "выключен" in audit_rows(s)[-1][5]
    assert s.executor.calls == []


async def test_approve_revalidates_dry_run_after_the_request(tmp_path):
    s = build(tmp_path)
    await send(s, 1, "/run backup")
    s.holder["policy"] = PolicyConfig.model_validate(policy_doc(dry_run=True))
    assert await send(s, 2, callback_data="manual:approve:1") is True
    assert "dry_run" in texts(s)[-1]
    row = s.confirmations.get(1)
    assert (row.status, row.resolved_at) == (DENIED, T0)
    assert audit_rows(s)[-1] == ("user", "1", "manual.run_script", "backup", "denied", "dry_run")
    assert s.executor.calls == []


async def test_execution_start_revalidates_the_policy_and_finishes_the_row(tmp_path):
    s = build(tmp_path, shell_enabled=True)
    await send(s, 1, "/sh echo hi")
    posts = []
    s.handler._spawn = lambda post: posts.append(post)      # держим задачу до смены policy
    assert await send(s, 2, callback_data="manual:approve:1") is True
    assert len(posts) == 1
    row = s.confirmations.get(1)
    assert (row.status, row.resolved_at) == (APPROVED, None)
    s.holder["policy"] = PolicyConfig.model_validate(policy_doc(shell_enabled=False))
    await posts[0]()
    assert s.executor.calls == []
    row = s.confirmations.get(1)
    assert (row.status, row.resolved_at) == (DENIED, T0)
    assert "❌ Не выполнено" in texts(s)[-1] and "выключен в policy" in texts(s)[-1]
    assert audit_rows(s)[-1][4] == "denied" and "выключен" in audit_rows(s)[-1][5]
    assert await s.handler.wait_background() == None


async def test_execution_start_revalidation_of_dry_run_sets_the_detail(tmp_path):
    s = build(tmp_path)
    await send(s, 1, "/run backup")
    posts = []
    s.handler._spawn = lambda post: posts.append(post)
    assert await send(s, 2, callback_data="manual:approve:1") is True
    s.holder["policy"] = PolicyConfig.model_validate(policy_doc(dry_run=True))
    await posts[0]()
    assert s.executor.calls == []
    row = s.confirmations.get(1)
    assert (row.status, row.resolved_at) == (DENIED, T0)
    assert audit_rows(s)[-1] == ("user", "1", "manual.run_script", "backup", "denied", "dry_run")
    assert "dry_run" in texts(s)[-1]


async def test_execution_start_revalidation_of_the_allowed_list(tmp_path):
    s = build(tmp_path)
    await send(s, 1, "/run backup")
    posts = []
    s.handler._spawn = lambda post: posts.append(post)
    assert await send(s, 2, callback_data="manual:approve:1") is True
    s.handler.allowed_user_ids.discard(1)
    await posts[0]()
    assert s.executor.calls == []
    row = s.confirmations.get(1)
    assert (row.status, row.resolved_at) == (DENIED, T0)
    assert "пользователь больше не в allowlist" in texts(s)[-1]
    assert audit_rows(s)[-1] == ("user", "1", "manual.run_script", "backup", "denied", "not_allowed")


async def test_shutdown_cancels_running_commands_and_interrupts_their_confirmations(tmp_path):
    s = build(tmp_path, confirm=False)
    s.executor.gate = asyncio.Event()
    assert await send(s, 1, "/run backup") is True
    await asyncio.wait_for(s.executor.started.wait(), 2.0)
    await s.handler.shutdown()
    assert s.executor.cancelled is True
    assert s.handler._tasks == set()
    await asyncio.wait_for(s.handler.wait_background(), 1.0)
    assert texts(s) == ["⏳ Запускаю…"]                         # немедленный запуск строки подтверждения не имеет
    assert [r[4] for r in audit_rows(s)] == ["requested"]

    s2 = build(tmp_path / "confirm")
    await send(s2, 2, "/run backup")
    s2.executor.gate = asyncio.Event()
    assert await send(s2, 3, callback_data="manual:approve:1") is True
    await asyncio.wait_for(s2.executor.started.wait(), 2.0)
    await s2.handler.shutdown()
    assert s2.executor.cancelled is True
    row = s2.confirmations.get(1)
    assert (row.status, row.resolved_at) == (EXPIRED, T0)       # остановка не оставляет approved навсегда
    assert audit_rows(s2)[-1] == ("user", "1", "manual.run_script", "backup", "expired", "interrupted")
    assert "исполнение прервано рестартом, результат неизвестен" in texts(s2)[-1]


async def test_shutdown_without_notify_writes_no_chat_message(tmp_path):
    s = build(tmp_path)
    await send(s, 1, "/run backup")
    s.executor.gate = asyncio.Event()
    assert await send(s, 2, callback_data="manual:approve:1") is True
    await asyncio.wait_for(s.executor.started.wait(), 2.0)
    await s.handler.shutdown(notify=False)
    row = s.confirmations.get(1)
    assert (row.status, row.resolved_at) == (EXPIRED, T0)
    assert audit_rows(s)[-1] == ("user", "1", "manual.run_script", "backup", "expired", "interrupted")
    assert not any("прервано рестартом" in p["text"] for p in payloads(s))


def test_stale_manual_units_lists_units_of_unfinished_confirmations(tmp_path):
    s = build(tmp_path, manual=False)
    cid = s.confirmations.create(
        kind=KIND_SHELL, def_type="manual", def_id="shell",
        payload={"command": "sleep 99", "chat_id": 1, "unit": "assistantd-manual-old"},
        channel="telegram", user_id=1, created_at=T0, expires_at=T0 + timedelta(minutes=5))
    s.confirmations.claim(cid, APPROVED, now=T0)
    s.confirmations.create(
        kind=KIND_SHELL, def_type="manual", def_id="shell", payload={"command": "x", "chat_id": 1},
        channel="telegram", user_id=1, created_at=T0, expires_at=T0 + timedelta(minutes=5))
    assert stale_manual_units(s.confirmations) == ["assistantd-manual-old"]
    with s.db.transaction():
        recover_confirmations(confirmations=s.confirmations, audit=s.audit, outbox=s.outbox, now=T0)
    assert stale_manual_units(s.confirmations) == []


async def test_confirmation_payload_keeps_the_unit_that_runs_and_recovery_stops_it(tmp_path, monkeypatch):
    from assistantd import manual_run
    s = build(tmp_path)
    await send(s, 1, "/run backup")
    payload_unit = s.confirmations.get(1).payload["unit"]
    s.executor.gate = asyncio.Event()
    assert await send(s, 2, callback_data="manual:approve:1") is True
    await asyncio.wait_for(s.executor.started.wait(), 2.0)
    assert s.executor.calls[0]["unit"] == payload_unit
    # аварийное падение: задачи снимаются без shutdown(), строка остаётся approved с NULL resolved_at
    tasks = list(s.handler._tasks)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    s.handler._tasks.difference_update(tasks)
    row = s.confirmations.get(1)
    assert (row.status, row.resolved_at) == (APPROVED, None)
    stale = stale_manual_units(s.confirmations)
    assert stale == [payload_unit]
    stopped = []

    async def fake_stop(unit):
        stopped.append(unit)

    monkeypatch.setattr(manual_run, "_stop_unit", fake_stop)
    await manual_run.stop_units(stale)                  # порядок daemon: остановить юнит до пометки expired
    assert stopped == [payload_unit]
    with s.db.transaction():
        recover_confirmations(confirmations=s.confirmations, audit=s.audit, outbox=s.outbox, now=T0)
    row = s.confirmations.get(1)
    assert (row.status, row.resolved_at) == (EXPIRED, T0)
    assert stale_manual_units(s.confirmations) == []


# --- results, secrets, recovery --------------------------------------------


async def test_result_message_and_audit_for_failures_timeouts_and_truncation(tmp_path):
    s = build(tmp_path, confirm=False)
    s.executor.outcome = ManualOutcome(exit_code=2, stdout="out\n", stderr="boom\n")
    await send(s, 1, "/run backup")
    await s.handler.wait_background()
    assert texts(s)[-1].startswith("❌ Скрипт «backup» завершился с кодом 2")
    assert "stderr:\nboom" in texts(s)[-1]
    assert audit_rows(s)[-1] == ("user", "1", "manual.run_script", "backup", "error", "exit=2 timeout=False")

    s.executor.outcome = ManualOutcome(exit_code=None, timed_out=True)
    await send(s, 2, "/sh sleep 99")
    await s.handler.wait_background()
    assert texts(s)[-1] == "❌ Команда: таймаут (лимит 60 с)"
    assert audit_rows(s)[-1] == ("user", "1", "manual.shell", "shell", "error", "exit=None timeout=True")

    s.executor.outcome = ManualOutcome(exit_code=0, stdout="x", truncated=True)
    await send(s, 3, "/run backup")
    await s.handler.wait_background()
    assert "вывод обрезан (лимит 65536 байт на поток)" in texts(s)[-1]
    assert audit_rows(s)[-1][4] == "ok"


async def test_command_with_a_secret_like_argument_runs_exactly_and_is_redacted_in_audit(tmp_path):
    s = build(tmp_path, shell_enabled=True)
    secret = "SUPERSECRETTOKEN0123456789abcdefghij"
    command = f"echo Bearer {secret}"
    assert await send(s, 1, f"/sh {command}") is True
    row = s.confirmations.get(1)
    assert row.payload["command"] == command                  # payload не редактируется
    assert "Bearer" in texts(s)[0]                           # в сообщении — как ввёл пользователь
    assert audit_rows(s)[-1][5] == "confirmation 1"
    assert last_args(s) == {"command": "echo ***"}
    assert secret not in json.dumps(last_args(s))
    assert await send(s, 2, callback_data="manual:approve:1") is True
    await s.handler.wait_background()
    argv = s.executor.calls[0]["argv"]
    separator = argv.index("--")
    assert argv[separator:] == ["--", "/bin/sh", "-c", command]   # исполняется точно payload
    rest = s.db.conn.execute(
        "SELECT args_redacted_json FROM audit_log WHERE action = 'manual.shell' ORDER BY id").fetchall()
    assert all(secret not in row[0] for row in rest)


async def test_key_value_secrets_in_manual_audit_are_redacted(tmp_path):
    s = build(tmp_path, shell_enabled=True)
    command = "echo api_key=abc123 password=short Authorization: Basic dXNlcjpwYXNz"
    assert await send(s, 1, f"/sh {command}") is True
    assert last_args(s) == {"command": "echo api_key=*** password=*** Authorization: ***"}
    assert "abc123" not in json.dumps(last_args(s)) and "short" not in json.dumps(last_args(s))
    assert "dXNlcjpwYXNz" not in json.dumps(last_args(s))
    assert s.confirmations.get(1).payload["command"] == command

    s2 = build(tmp_path / "run")
    assert await send(s2, 1, "/run backup api_key=abc123 password=short") is True
    assert last_args(s2) == {"script": "backup", "args": ["api_key=***", "password=***"]}
    assert "abc123" not in json.dumps(last_args(s2)) and "short" not in json.dumps(last_args(s2))


def test_recover_confirmations_expires_overdue_and_interrupted_rows(tmp_path):
    s = build(tmp_path, manual=False)
    confirmations, outbox, audit = s.confirmations, s.outbox, s.audit
    overdue = confirmations.create(kind=KIND_SCRIPT, def_type="manual", def_id="backup",
                                   payload={"script": "backup", "args": [], "chat_id": 1}, channel="telegram",
                                   user_id=1, created_at=T0 - timedelta(minutes=5), expires_at=T0 - timedelta(seconds=1))
    future = confirmations.create(kind=KIND_SCRIPT, def_type="manual", def_id="backup",
                                  payload={"script": "backup", "args": [], "chat_id": 1}, channel="telegram",
                                  user_id=1, created_at=T0, expires_at=T0 + timedelta(minutes=5))
    interrupted = confirmations.create(kind=KIND_SHELL, def_type="manual", def_id="shell",
                                       payload={"command": "echo hi", "chat_id": 7}, channel="telegram",
                                       user_id=1, created_at=T0, expires_at=T0 + timedelta(minutes=5))
    assert confirmations.claim(interrupted, APPROVED, now=T0) is True
    finished = confirmations.create(kind=KIND_SCRIPT, def_type="manual", def_id="backup",
                                    payload={"script": "backup", "args": [], "chat_id": 1}, channel="telegram",
                                    user_id=1, created_at=T0, expires_at=T0 + timedelta(minutes=5))
    confirmations.claim(finished, APPROVED, now=T0)
    confirmations.finish(finished, now=T0)
    denied = confirmations.create(kind=KIND_SCRIPT, def_type="manual", def_id="backup",
                                  payload={"script": "backup", "args": [], "chat_id": 1}, channel="telegram",
                                  user_id=1, created_at=T0, expires_at=T0 + timedelta(minutes=5))
    confirmations.claim(denied, DENIED, now=T0)

    with s.db.transaction():
        result = recover_confirmations(confirmations=confirmations, audit=audit, outbox=outbox, now=T0)
    assert result == {"expired": 1, "interrupted": 1}
    assert confirmations.get(overdue).status == EXPIRED
    assert confirmations.get(future).status == PENDING
    row = confirmations.get(interrupted)
    assert (row.status, row.resolved_at) == (EXPIRED, T0)
    assert confirmations.get(finished).status == APPROVED and confirmations.get(finished).resolved_at == T0
    assert confirmations.get(denied).status == DENIED
    rows = [(r[2], r[3], r[4], r[5]) for r in s.db.conn.execute(
        "SELECT actor, actor_id, action, target, result, detail FROM audit_log ORDER BY id")]
    assert rows == [("manual.run_script", "backup", "expired", "expired"),
                    ("manual.shell", "shell", "expired", "interrupted")]
    messages = [m.payload for m in outbox.due(T0 + timedelta(seconds=1))]
    assert len(messages) == 1 and messages[0]["chat_id"] == 7
    assert "прервано рестартом, результат неизвестен" in messages[0]["text"]


async def test_handler_without_manual_wiring_answers_no_manual(tmp_path):
    s = build(tmp_path, manual=False)
    assert await send(s, 1, "/run backup") is True
    assert texts(s)[-1] == NO_MANUAL
    assert await send(s, 2, "/sh echo hi") is True
    assert texts(s)[-1] == NO_MANUAL
    assert audit_rows(s) == []
    assert s.confirmations.get(1) is None


async def test_secret_like_script_name_is_redacted_in_confirmation_audit(tmp_path):
    s = build(tmp_path)
    secret_name = "s" * 40
    doc = s.holder["policy"].model_dump()
    doc["scripts"][secret_name] = {"path": SCRIPT, "timeout": "30s", "sandbox": {}}
    s.holder["policy"] = PolicyConfig.model_validate(doc)
    assert await send(s, 1, f"/run {secret_name}") is True
    assert s.confirmations.get(1) is not None
    assert await send(s, 2, callback_data="manual:deny:1") is True
    rows = s.db.conn.execute(
        "SELECT target, args_redacted_json, detail FROM audit_log ORDER BY id").fetchall()
    assert len(rows) == 2
    for target, args, detail in rows:
        assert secret_name not in json.dumps([target, args, detail])
        assert target == "***"
    assert "***" in rows[1][1]                   # script name в args подтверждения тоже отредактирован
    assert secret_name in texts(s)[0]            # пользователю в чат — его текст
    assert s.executor.calls == []


async def test_parse_error_and_unknown_name_do_not_leak_secrets_into_audit(tmp_path):
    s = build(tmp_path)
    secret = "S" * 40
    assert await send(s, 1, f"/run 'Bearer {secret}") is True       # незакрытая кавычка, в тексте Bearer-токен
    assert await send(s, 2, f"/run {secret}") is True              # неизвестное имя = секретоподобная строка
    dump = json.dumps([tuple(row) for row in s.db.conn.execute(
        "SELECT target, args_redacted_json, detail FROM audit_log ORDER BY id").fetchall()])
    assert secret not in dump
    rows = s.db.conn.execute("SELECT target, args_redacted_json, detail FROM audit_log ORDER BY id").fetchall()
    assert "***" in rows[0][1] and rows[0][2] is not None and "***" not in (rows[0][2] or "")
    assert rows[1][0] == "***" and secret not in rows[1][1] and "***" in rows[1][1]
    assert secret in texts(s)[-1]                                   # ответ пользователю — только ему в чат
    assert s.confirmations.count_pending_for_user(1) == 0
    assert s.executor.calls == []


def test_recovery_and_expiry_ignore_non_manual_confirmations(tmp_path):
    s = build(tmp_path, manual=False)
    overdue_rule = s.confirmations.create(
        kind="confirm", def_type="rule", def_id="r1", payload={}, channel="telegram", user_id=1,
        created_at=T0 - timedelta(minutes=5), expires_at=T0 - timedelta(seconds=1))
    approved_rule = s.confirmations.create(
        kind="confirm", def_type="rule", def_id="r1", payload={}, channel="telegram", user_id=1,
        created_at=T0, expires_at=T0 + timedelta(minutes=5))
    s.confirmations.claim(approved_rule, APPROVED, now=T0)
    with s.db.transaction():
        result = recover_confirmations(confirmations=s.confirmations, audit=s.audit, outbox=s.outbox, now=T0)
    assert result == {"expired": 0, "interrupted": 0}
    assert s.confirmations.get(overdue_rule).status == PENDING
    assert (s.confirmations.get(approved_rule).status, s.confirmations.get(approved_rule).resolved_at) == (APPROVED, None)
    assert audit_rows(s) == []
    assert s.outbox.count_pending() == 0

async def test_access_code_runs_once_per_update_without_confirmation_or_secret_in_db(tmp_path):
    from assistantd.store.otp import OtpRepo
    s = build(tmp_path)
    doc = policy_doc()
    doc['telegram']['manual']['otp'] = {'enabled': True}
    s.holder['policy'] = PolicyConfig.model_validate(doc)
    code = OtpRepo(s.db).generate(count=1, uses=2, ttl_seconds=86400, label='', now=s.clock.now)[0]
    await send(s, 100, text=f'/sh {code} echo hello')
    await send(s, 100, text=f'/sh {code} echo hello')
    await s.handler.wait_background()
    assert len(s.executor.calls) == 1
    assert OtpRepo(s.db).list(now=s.clock.now)[0]['used_count'] == 1
    assert not any(code in str(tuple(row)) for table in ('audit_log','outbox','processed_messages') for row in s.db.conn.execute(f'SELECT * FROM {table}'))
    assert all('inline_keyboard' not in p for p in payloads(s))


async def test_access_code_not_spent_for_unknown_script_or_dry_run(tmp_path):
    from assistantd.store.otp import OtpRepo
    s = build(tmp_path)
    doc = policy_doc(); doc['telegram']['manual']['otp'] = {'enabled': True}
    s.holder['policy'] = PolicyConfig.model_validate(doc)
    code = OtpRepo(s.db).generate(count=1, uses=2, ttl_seconds=86400, label='', now=s.clock.now)[0]
    await send(s, 101, text=f'/run {code} missing')
    doc['defaults']['dry_run'] = True
    s.holder['policy'] = PolicyConfig.model_validate(doc)
    await send(s, 102, text=f'/sh {code} true')
    assert OtpRepo(s.db).list(now=s.clock.now)[0]['used_count'] == 0

async def test_old_confirmation_cannot_bypass_enabled_access_codes(tmp_path):
    s = build(tmp_path)
    await send(s, 200, text='/sh echo hello')
    button = payloads(s)[0]['inline_keyboard'][0][0]['callback_data']
    doc = policy_doc(); doc['telegram']['manual']['otp'] = {'enabled': True}
    s.holder['policy'] = PolicyConfig.model_validate(doc)
    await send(s, 201, callback_data=button)
    await s.handler.wait_background()
    assert s.executor.calls == []
    assert 'код' in texts(s)[-1]

async def test_job_requires_code_and_consumes_it(tmp_path):
    from assistantd.store.otp import OtpRepo
    s = build(tmp_path)
    doc = policy_doc(); doc['telegram']['manual']['otp'] = {'enabled': True}
    s.holder['policy'] = PolicyConfig.model_validate(doc)
    class Jobs:
        calls = []
        def get_job(self, name): return SimpleNamespace(enabled=True) if name == 'daily' else None
        def run_manually(self, name, **kwargs): self.calls.append(name); return 'run-1'
        async def wait_for_run(self, *args, **kwargs): return None
    jobs = Jobs(); s.handler._jobs = jobs
    code = OtpRepo(s.db).generate(count=1, uses=2, ttl_seconds=86400, label='', now=s.clock.now)[0]
    await send(s, 301, text='/run invalid daily')
    assert jobs.calls == []
    await send(s, 302, text=f'/run {code} daily')
    await s.handler.wait_background()
    assert jobs.calls == ['daily']
    assert OtpRepo(s.db).list(now=s.clock.now)[0]['used_count'] == 1
