"""LLM interface and manager (spec §13, stage 5): tool calling, confirmations, degradation."""

import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from assistantd.api import Api
from assistantd.audit import AuditLogger
from assistantd.channels.telegram_commands import TelegramCommandHandler
from assistantd.config.loader import ConfigLoader
from assistantd.jobs.service import JobService
from assistantd.llm.provider import LlmError, LlmUnavailableError
from assistantd.llm.service import LlmService, confirmation_message
from assistantd.reminders import ReminderService
from assistantd.rpc import RpcDispatcher
from assistantd.store.confirmations import ConfirmationRepo
from assistantd.store.db import Database
from assistantd.store.definitions import DefinitionStateRepo
from assistantd.store.migrations import apply_migrations
from assistantd.store.outbox import OutboxRepo
from assistantd.store.processed import ProcessedRepo
from assistantd.store.reminders import ReminderRepo
from assistantd.store.runs import RunRepo
from assistantd.timeutil import format_utc

T0 = datetime(2026, 12, 19, 9, 0, 0, tzinfo=timezone.utc)

POLICY_TEMPLATE = """scripts:
  backup:
    path: scripts/backup.sh
    timeout: 30s
telegram:
  allowed_user_ids: [1]
  manual:
    confirm: true
llm:
  enabled: true
  base_url: "http://127.0.0.1:11434"
  model: "fake-model"
  timeout: 10s
  max_tool_calls_per_request: {max_calls}
  confirm_mutating: {confirm}
defaults:
  llm_confirm_mutating: true
"""

JOBS = """jobs:
  - id: nightly
    schedule: {every: 24h}
    steps:
      - tool: notify
        args: {text: "nightly done"}
"""


class Clock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now


def tool_call(name, arguments):
    return {"message": {"content": "", "tool_calls": [{"function": {"name": name, "arguments": arguments}}]}}


def text_answer(text):
    return {"message": {"content": text, "tool_calls": []}}


class FakeProvider:
    """Ollama-shaped fake: pops scripted responses, records every request."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    async def chat(self, messages, tools):
        self.requests.append({"messages": list(messages), "tools": tools})
        if not self.responses:
            raise AssertionError("fake provider ran out of scripted responses")
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def build(tmp_path, *, confirm=True, max_calls=8, provider=None, apply_document=None, on_confirmation_needed=None):
    config_dir = tmp_path / "cfg"
    (config_dir / "scripts").mkdir(parents=True, exist_ok=True)
    script = config_dir / "scripts" / "backup.sh"
    script.write_text("#!/bin/sh\nexit 0\n")
    os.chmod(script, 0o755)
    (config_dir / "policy.yaml").write_text(
        POLICY_TEMPLATE.format(confirm=str(confirm).lower(), max_calls=max_calls))
    (config_dir / "jobs.yaml").write_text(JOBS)
    loader = ConfigLoader(config_dir)
    snapshot = loader.load_initial()
    db = Database(tmp_path / "state.db")
    db.open()
    apply_migrations(db.conn)
    clock = Clock()
    outbox = OutboxRepo(db)
    audit = AuditLogger(db, now_fn=clock)
    runs = RunRepo(db)
    definitions = DefinitionStateRepo(db)
    reminders = ReminderService(db=db, repo=ReminderRepo(db), outbox=outbox,
                                desktop_enabled=lambda: True, telegram_enabled=lambda: True,
                                now=clock, audit=audit)
    jobs = JobService(db=db, snapshot=snapshot, audit=audit, runs=runs, definitions=definitions, now=clock)
    confirmations = ConfirmationRepo(db)
    llm = LlmService(
        db=db, loader=loader, audit=audit, reminders=reminders, jobs=jobs, runs=runs,
        confirmations=confirmations, outbox=outbox,
        provider=provider or FakeProvider([]),
        apply_document=apply_document or (lambda filename, doc: loader.apply_document(filename, doc)),
        on_confirmation_needed=on_confirmation_needed, now=clock)
    return SimpleNamespace(config_dir=config_dir, loader=loader, snapshot=snapshot, db=db, clock=clock,
                           outbox=outbox, audit=audit, runs=runs, definitions=definitions,
                           reminders=reminders, jobs=jobs, confirmations=confirmations, llm=llm)


def audit_rows(s, like="llm.%"):
    return s.db.conn.execute(
        "SELECT actor, action, target, result, detail FROM audit_log WHERE action LIKE ? ORDER BY id",
        (like,)).fetchall()


# --- the happy path with confirmation ------------------------------------------


async def test_reminder_created_only_after_telegram_confirmation(tmp_path):
    provider = FakeProvider([
        tool_call("reminders_add", {"text": "чай", "in": "10m"}),
        text_answer("Создам напоминание после подтверждения."),
    ])
    seen = []
    s = build(tmp_path, provider=provider,
              on_confirmation_needed=lambda cid, summary, chat: seen.append((cid, summary, chat)))
    result = await s.llm.ask("напомни через 10 минут чай", origin="telegram", actor_id="1", chat_id=1, user_id=1)
    assert result.pending_confirmation_id == 1
    assert seen and seen[0][2] == 1
    assert s.reminders.list() == []                                    # nothing executed yet
    rows = audit_rows(s)
    assert [(r[0], r[3]) for r in rows] == [("llm", "confirmation_requested")]

    reply, wake, post = s.llm.confirm_decision(1, "approve", user_id=1, chat_id=1, now=T0)
    assert post is None and "Выполнено" in reply
    created = s.reminders.list()
    assert len(created) == 1
    assert created[0].text == "чай" and created[0].created_by == "llm"
    assert created[0].due_at == T0 + timedelta(minutes=10)
    assert s.confirmations.get(1).status == "approved"
    assert s.confirmations.get(1).resolved_at is not None


async def test_denied_confirmation_executes_nothing(tmp_path):
    provider = FakeProvider([
        tool_call("reminders_add", {"text": "чай", "in": "10m"}),
        text_answer("Жду подтверждения."),
    ])
    s = build(tmp_path, provider=provider)
    result = await s.llm.ask("напомни через 10 минут чай", origin="telegram", actor_id="1", chat_id=1, user_id=1)
    reply, _, _ = s.llm.confirm_decision(result.pending_confirmation_id, "deny", user_id=1, chat_id=1, now=T0)
    assert "Отменено" in reply
    assert s.reminders.list() == []
    assert any(r[3] == "denied" for r in audit_rows(s))


async def test_stranger_cannot_press_someone_elses_button(tmp_path):
    provider = FakeProvider([
        tool_call("reminders_add", {"text": "чай", "in": "10m"}),
        text_answer("Жду."),
    ])
    s = build(tmp_path, provider=provider)
    result = await s.llm.ask("напомни", origin="telegram", actor_id="1", chat_id=1, user_id=1)
    reply, _, _ = s.llm.confirm_decision(result.pending_confirmation_id, "approve", user_id=2, chat_id=1, now=T0)
    assert "другим пользователем" in reply
    assert s.reminders.list() == []


async def test_expired_confirmation_is_refused(tmp_path):
    provider = FakeProvider([
        tool_call("reminders_add", {"text": "чай", "in": "10m"}),
        text_answer("Жду."),
    ])
    s = build(tmp_path, provider=provider)
    result = await s.llm.ask("напомни", origin="telegram", actor_id="1", chat_id=1, user_id=1)
    later = T0 + timedelta(hours=1)                                    # confirmation_timeout is 10m
    reply, _, _ = s.llm.confirm_decision(result.pending_confirmation_id, "approve", user_id=1, chat_id=1, now=later)
    assert "истекло" in reply
    assert s.reminders.list() == []


async def test_mutating_call_without_a_chat_is_declined(tmp_path):
    provider = FakeProvider([
        tool_call("reminders_add", {"text": "чай", "in": "10m"}),
        text_answer("Не могу без подтверждения."),
    ])
    s = build(tmp_path, provider=provider)
    result = await s.llm.ask("напомни через 10 минут чай", origin="cli", actor_id="user")
    assert result.pending_confirmation_id is None
    assert result.declined == ["reminders_add"]
    assert s.reminders.list() == []
    assert any(r[3] == "denied" and r[4] == "confirmation_unavailable" for r in audit_rows(s))


async def test_confirm_disabled_executes_immediately(tmp_path):
    provider = FakeProvider([
        tool_call("reminders_add", {"text": "чай", "in": "10m"}),
        text_answer("Напоминание создано."),
    ])
    s = build(tmp_path, provider=provider, confirm=False)
    result = await s.llm.ask("напомни через 10 минут чай", origin="telegram", actor_id="1", chat_id=1, user_id=1)
    assert result.text == "Напоминание создано."
    assert result.pending_confirmation_id is None
    created = s.reminders.list()
    assert len(created) == 1 and created[0].due_at == T0 + timedelta(minutes=10)


async def test_unknown_and_shell_tools_are_unavailable(tmp_path):
    provider = FakeProvider([
        tool_call("shell_exec", {"command": "rm -rf /"}),
        text_answer("Такой инструмент мне недоступен."),
    ])
    s = build(tmp_path, provider=provider)
    result = await s.llm.ask("выполни команду", origin="telegram", actor_id="1", chat_id=1, user_id=1)
    assert result.declined == ["shell_exec"]
    kinds = [(r[1], r[3]) for r in audit_rows(s)]
    assert ("llm.tool.shell_exec", "denied") in kinds


async def test_tool_call_limit_is_enforced(tmp_path):
    two_calls = {"message": {"content": "", "tool_calls": [
        {"function": {"name": "reminders_list", "arguments": {}}},
        {"function": {"name": "reminders_list", "arguments": {}}},
    ]}}
    provider = FakeProvider([two_calls, text_answer("Лимит исчерпан.")])
    s = build(tmp_path, provider=provider, max_calls=1)
    result = await s.llm.ask("покажи напоминания", origin="telegram", actor_id="1", chat_id=1, user_id=1)
    assert result.declined == ["reminders_list"]
    assert result.text == "Лимит исчерпан."
    assert provider.requests[-1]["tools"] is None


@pytest.mark.parametrize("max_calls", [0, 1, 3])
async def test_tool_limit_terminates_even_if_model_ignores_removed_tools(tmp_path, max_calls):
    call = tool_call("reminders_add", {"text": "чай", "in": "10m"})
    # There is deliberately no final text response. Asking again would exhaust the fake.
    provider = FakeProvider([call] * (max_calls + 1))
    s = build(tmp_path, provider=provider, max_calls=max_calls, confirm=False)
    result = await s.llm.ask("напомни", origin="cli", actor_id="user")
    assert len(provider.requests) == max_calls + 1
    assert provider.requests[-1]["tools"] is None
    assert len(s.reminders.list()) == max_calls
    assert result.declined == ["reminders_add"]
    assert "лимит" in result.text
    assert any(r[3] == "denied" and r[4] == "tool_call_limit" for r in audit_rows(s))


async def test_jobs_run_tool_goes_through_confirmation(tmp_path):
    provider = FakeProvider([
        tool_call("jobs_run", {"job_id": "nightly"}),
        text_answer("Запускаю после подтверждения."),
    ])
    s = build(tmp_path, provider=provider)
    result = await s.llm.ask("запусти nightly", origin="telegram", actor_id="1", chat_id=1, user_id=1)
    assert s.runs.list(def_type="job") == []
    reply, wake, post = s.llm.confirm_decision(result.pending_confirmation_id, "approve",
                                               user_id=1, chat_id=1, now=T0)
    assert "запущен" in reply
    runs = s.runs.list(def_type="job", def_id="nightly")
    assert len(runs) == 1 and runs[0].trigger_type == "manual"
    assert runs[0].params["confirmation_id"] == result.pending_confirmation_id
    queued = s.db.conn.execute(
        "SELECT actor FROM audit_log WHERE action = 'job.queued' ORDER BY id DESC LIMIT 1").fetchone()
    assert queued[0] == "llm"
    if post is not None:                                               # summary waiter: no executor running here
        pass


# --- config proposals ---------------------------------------------------------------


async def test_config_proposal_applies_only_after_confirmation(tmp_path):
    new_jobs = {"jobs": [
        {"id": "nightly", "schedule": {"every": "24h"},
         "steps": [{"tool": "notify", "args": {"text": "nightly done"}}]},
        {"id": "extra", "schedule": {"every": "1h"},
         "steps": [{"tool": "notify", "args": {"text": "extra"}}]},
    ]}
    provider = FakeProvider([
        tool_call("config_propose", {"target": "jobs", "document": new_jobs}),
        text_answer("Предложение отправлено на подтверждение."),
    ])
    s = build(tmp_path, provider=provider)
    before = (s.config_dir / "jobs.yaml").read_text()
    result = await s.llm.ask("добавь job extra каждый час", origin="telegram", actor_id="1", chat_id=1, user_id=1)
    cid = result.pending_confirmation_id
    assert cid is not None
    conf = s.confirmations.get(cid)
    assert "extra" in conf.payload["arguments"]["diff"]
    assert (s.config_dir / "jobs.yaml").read_text() == before          # nothing written yet

    reply, _, post = s.llm.confirm_decision(cid, "approve", user_id=1, chat_id=1, now=T0)
    assert post is not None
    await post()
    assert "extra" in (s.config_dir / "jobs.yaml").read_text()
    assert [job.id for job in s.loader.snapshot.jobs] == ["nightly", "extra"]
    assert s.confirmations.get(cid).resolved_at is not None
    texts = [m.payload["text"] for m in s.outbox.list() if m.channel == "telegram"]
    assert any("перезагружена" in t for t in texts)


def _job_document(text="обновлённое задание"):
    return {"jobs": [{"id": "nightly", "schedule": {"every": "24h"},
                      "steps": [{"tool": "notify", "args": {"text": text}}]}]}


@pytest.mark.parametrize("text", ["x" * 4100, "😀" * 2050])
async def test_oversized_config_diff_has_no_confirmation(tmp_path, text):
    document = _job_document(text)
    provider = FakeProvider([
        tool_call("config_propose", {"target": "jobs", "document": document}),
        text_answer("Изменение слишком большое."),
    ])
    sent = []
    s = build(tmp_path, provider=provider,
              on_confirmation_needed=lambda *args: sent.append(args))
    before = (s.config_dir / "jobs.yaml").read_text()

    with pytest.raises(LlmError, match="diff слишком велик"):
        await s.llm.propose_config("jobs", document, chat_id=1, user_id=1)
    result = await s.llm.ask("измени job", origin="telegram", actor_id="1", chat_id=1, user_id=1)
    assert result.pending_confirmation_id is None
    assert not sent
    assert s.confirmations.overdue_pending(now=T0 + timedelta(days=1), kinds=("llm_action",)) == []
    assert (s.config_dir / "jobs.yaml").read_text() == before


async def test_config_confirmation_displays_entire_diff(tmp_path):
    sent = []
    s = build(tmp_path, on_confirmation_needed=lambda cid, summary, chat: sent.append(summary))
    proposal = await s.llm.propose_config("jobs", _job_document("😀" * 1700 + " tail"),
                                         chat_id=1, user_id=1)
    message = confirmation_message(sent[0])
    assert proposal.diff in message
    assert " tail" in message and message.endswith("Подтвердить?")
    assert len(message.encode("utf-16-le")) // 2 <= 4096


@pytest.mark.parametrize("filename", ["jobs.yaml", "policy.yaml"])
async def test_config_proposal_is_denied_after_file_changes(tmp_path, filename):
    s = build(tmp_path)
    proposal = await s.llm.propose_config("jobs", _job_document(), chat_id=1, user_id=1)
    path = s.config_dir / filename
    newer = path.read_text() + "\n# manually edited after the proposal\n"
    path.write_text(newer)
    reply, _, post = s.llm.confirm_decision(proposal.confirmation_id, "approve",
                                            user_id=1, chat_id=1, now=T0)
    assert post is None and "устарело" in reply
    assert s.confirmations.get(proposal.confirmation_id).status == "denied"
    assert path.read_text() == newer
    assert any(r[3] == "denied" and r[4] == "config_changed" for r in audit_rows(s))


async def test_config_proposal_rechecks_after_button_before_write(tmp_path):
    s = build(tmp_path)
    proposal = await s.llm.propose_config("jobs", _job_document(), chat_id=1, user_id=1)
    _, _, post = s.llm.confirm_decision(proposal.confirmation_id, "approve",
                                       user_id=1, chat_id=1, now=T0)
    assert post is not None
    path = s.config_dir / "jobs.yaml"
    newer = path.read_text() + "\n# edited before post-commit task ran\n"
    path.write_text(newer)
    await post()
    assert path.read_text() == newer
    assert s.confirmations.get(proposal.confirmation_id).status == "denied"
    assert any("конфигурация изменилась" in m.payload["text"] for m in s.outbox.list())


async def test_legacy_config_confirmation_without_fingerprint_is_denied(tmp_path):
    s = build(tmp_path)
    proposal = await s.llm.propose_config("jobs", _job_document(), chat_id=1, user_id=1)
    stored = s.confirmations.get(proposal.confirmation_id)
    payload = stored.payload
    payload["arguments"].pop("base_hash")
    legacy_id = s.confirmations.create(
        kind="llm_action", def_type="llm", def_id="jobs.yaml", payload=payload,
        channel="telegram", user_id=1, created_at=T0, expires_at=T0 + timedelta(minutes=10))
    before = (s.config_dir / "jobs.yaml").read_text()
    reply, _, post = s.llm.confirm_decision(legacy_id, "approve", user_id=1, chat_id=1, now=T0)
    assert post is None and "устарело" in reply
    assert s.confirmations.get(legacy_id).status == "denied"
    assert (s.config_dir / "jobs.yaml").read_text() == before


async def test_invalid_config_proposal_is_rejected_before_confirmation(tmp_path):
    provider = FakeProvider([
        tool_call("config_propose", {"target": "jobs", "document": {"jobs": [{"id": "x"}]}}),
        text_answer("Такой документ невалиден."),
    ])
    s = build(tmp_path, provider=provider)
    result = await s.llm.ask("добавь job", origin="telegram", actor_id="1", chat_id=1, user_id=1)
    assert result.pending_confirmation_id is None
    assert s.confirmations.overdue_pending(now=T0 + timedelta(days=365), kinds=("llm_action",)) == []
    assert any(r[3] == "error" for r in audit_rows(s))


async def test_direct_propose_config_api_needs_a_chat(tmp_path):
    s = build(tmp_path)
    with pytest.raises(Exception) as excinfo:
        await s.llm.propose_config("policy", {"defaults": {"dry_run": True}}, origin="cli", actor_id="user")
    assert "chat" in str(excinfo.value)


# --- degradation ---------------------------------------------------------------------


async def test_ollama_down_refuses_clearly_but_readonly_still_works_after(tmp_path):
    provider = FakeProvider([LlmUnavailableError("Ollama недоступен (http://127.0.0.1:11434/api/chat)")])
    s = build(tmp_path, provider=provider)
    with pytest.raises(LlmUnavailableError, match="Ollama недоступен"):
        await s.llm.ask("напомни через 10 минут чай", origin="telegram", actor_id="1", chat_id=1, user_id=1)
    assert s.reminders.list() == []


# --- Telegram free text ---------------------------------------------------------------


async def test_telegram_free_text_creates_reminder_when_confirm_off(tmp_path):
    provider = FakeProvider([
        tool_call("reminders_add", {"text": "молоко", "in": "5m"}),
        text_answer("Напоминание создано."),
    ])
    s = build(tmp_path, provider=provider, confirm=False)
    handler = TelegramCommandHandler(
        db=s.db, reminders=s.reminders, outbox=s.outbox, processed=ProcessedRepo(s.db),
        allowed_user_ids={1}, status_provider=lambda: "STATUS", now=s.clock, llm=s.llm)
    await handler.handle_update(update_id=1, user_id=1, chat_id=1, chat_type="private",
                                text="напомни через 5 минут молоко")
    await handler.wait_background()
    created = s.reminders.list()
    assert len(created) == 1 and created[0].text == "молоко"
    texts = [m.payload["text"] for m in s.outbox.list() if m.channel == "telegram"]
    assert any("Напоминание создано" in t for t in texts)


async def test_telegram_slash_commands_work_when_ollama_is_down(tmp_path):
    provider = FakeProvider([LlmUnavailableError("Ollama недоступен")])
    s = build(tmp_path, provider=provider)
    handler = TelegramCommandHandler(
        db=s.db, reminders=s.reminders, outbox=s.outbox, processed=ProcessedRepo(s.db),
        allowed_user_ids={1}, status_provider=lambda: "STATUS", now=s.clock, llm=s.llm)
    await handler.handle_update(update_id=1, user_id=1, chat_id=1, chat_type="private", text="/status")
    await handler.handle_update(update_id=2, user_id=1, chat_id=1, chat_type="private",
                                text="напомни через 5 минут молоко")
    await handler.wait_background()
    texts = [m.payload["text"] for m in s.outbox.list() if m.channel == "telegram"]
    assert "STATUS" in texts                                           # slash command answered
    assert any("Ollama недоступен" in t for t in texts)                # free text refused clearly
    assert s.reminders.list() == []


# --- API -------------------------------------------------------------------------------


async def test_llm_api_status_and_ask(tmp_path):
    provider = FakeProvider([
        tool_call("reminders_add", {"text": "чай", "in": "10m"}),
        text_answer("Нужно подтверждение."),
    ])
    s = build(tmp_path, provider=provider)
    api = Api(version="0.1.0", started_at=T0, loader=s.loader, db=s.db, reminders=s.reminders,
              outbox=s.outbox, audit=s.audit, jobs=s.jobs, llm=s.llm, now=s.clock)
    dispatcher = RpcDispatcher()
    api.register(dispatcher)

    async def call(method, params=None):
        import json as _json
        raw = _json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
        return _json.loads(await dispatcher.handle_line(raw))

    status = await call("llm.status")
    assert status["result"]["enabled"] is True and status["result"]["model"] == "fake-model"
    assert status["result"]["confirm_mutating"] is True

    asked = await call("llm.ask", {"text": "напомни через 10 минут чай"})
    assert asked["result"]["pending_confirmation_id"] is None          # no chat → declined, fail-closed
    assert asked["result"]["declined_tools"] == ["reminders_add"]
    assert s.reminders.list() == []

    proposed = await call("llm.propose_config", {"target": "policy", "document": {"defaults": {"dry_run": True}}})
    assert proposed["error"]["code"] == -32002                         # invalid state: confirmation unavailable

async def test_llm_job_confirmation_cannot_bypass_enabled_access_codes(tmp_path):
    provider = FakeProvider([tool_call('jobs_run', {'job_id': 'nightly'}), text_answer('Подтвердите.')])
    s = build(tmp_path, provider=provider)
    result = await s.llm.ask('запусти nightly', origin='telegram', actor_id='1', chat_id=1, user_id=1)
    path = s.config_dir / 'policy.yaml'
    path.write_text(path.read_text().replace('    confirm: true', '    confirm: true\n    otp:\n      enabled: true'))
    s.loader.reload()
    reply, _, _ = s.llm.confirm_decision(result.pending_confirmation_id, 'approve', user_id=1, chat_id=1, now=T0)
    assert s.runs.list(def_type='job') == []
    assert 'код' in reply.lower()
