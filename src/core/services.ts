import { formatDuration, formatUtc, isMisfire, parseReminderDue, utcNow } from "@/lib/timeutil";
import { RPC_CODES, RpcError, redactArgs, redactText } from "@/lib/rpc";
import type { EventBus } from "./bus";
import type { PolicyConfig } from "./policy";
import { TransportError, type OutboxTransport } from "./transports";
import type {
  AuditFilter,
  ListFilter,
  NewOutbox,
  OutboxPatch,
  ReminderPatch,
  Store,
} from "./store";
import type {
  AuditRow,
  ChannelName,
  OutboxRow,
  Reminder,
  ReminderCounts,
  Severity,
} from "./types";

export interface Clock {
  now(): Date;
}

export class SystemClock implements Clock {
  now(): Date {
    return utcNow();
  }
}

/** Аудит: все изменяющие действия, аргументы редактируются (спека §11.2). */
export class AuditLogger {
  constructor(
    private readonly store: Store,
    private readonly bus: EventBus,
    private readonly clock: Clock = new SystemClock(),
  ) {}

  async write(entry: {
    actor: string;
    actorId?: string | null;
    action: string;
    target?: string | null;
    args?: unknown;
    result: string;
    detail?: string | null;
    reminderId?: number | null;
  }): Promise<AuditRow> {
    const ts = formatUtc(this.clock.now());
    const row = await this.store.appendAudit({
      ts,
      actor: entry.actor,
      actorId: entry.actorId ?? null,
      action: entry.action,
      target: entry.target ?? null,
      argsRedacted: redactArgs(entry.args ?? null),
      result: entry.result,
      detail: entry.detail ? redactText(entry.detail) : null,
      reminderId: entry.reminderId ?? null,
    });
    this.bus.publish({
      kind: "log",
      ts,
      payload: { action: row.action, result: row.result, actor: row.actor, reminderId: row.reminderId },
    });
    return row;
  }

  list(filter?: AuditFilter): Promise<AuditRow[]> {
    return this.store.listAudit(filter);
  }
}

export interface ReminderServiceDeps {
  store: Store;
  audit: AuditLogger;
  bus: EventBus;
  policy: () => PolicyConfig;
  clock: Clock;
  enabledChannels: () => ChannelName[];
  wakeOutbox: () => void;
}

export class ReminderService {
  constructor(private readonly deps: ReminderServiceDeps) {}

  private now(): Date {
    return this.deps.clock.now();
  }

  async list(filter: ListFilter = {}): Promise<Reminder[]> {
    return this.deps.store.listReminders({
      ...filter,
      limit: Math.min(filter.limit ?? this.deps.policy().reminders.max_per_page, 200),
    });
  }

  counts(): Promise<ReminderCounts> {
    return this.deps.store.reminderCounts();
  }

  get(id: number): Promise<Reminder | null> {
    return this.deps.store.getReminder(id);
  }

  /** Лимит текста — из policy (default 4096, фикс P0-1 «500 вместо 4096»). */
  validateText(raw: unknown): string {
    if (typeof raw !== "string") throw new RpcError(RPC_CODES.INVALID_PARAMS, "text должен быть строкой");
    const text = raw.trim();
    if (!text) throw new RpcError(RPC_CODES.INVALID_PARAMS, "текст напоминания не может быть пустым");
    const limit = this.deps.policy().reminders.text_limit;
    if (text.length > limit) {
      throw new RpcError(RPC_CODES.INVALID_PARAMS, `текст длиннее лимита policy (${limit} символов)`);
    }
    return text;
  }

  async add(input: {
    text: unknown;
    at?: string | null;
    in?: string | null;
    actor: string;
    actorId?: string | null;
  }): Promise<Reminder> {
    const now = this.now();
    const text = this.validateText(input.text);
    let due: Date;
    try {
      due = parseReminderDue({ at: input.at ?? null, in: input.in ?? null, now });
    } catch (err) {
      throw new RpcError(RPC_CODES.INVALID_PARAMS, err instanceof Error ? err.message : String(err));
    }
    const row = await this.deps.store.insertReminder({
      text,
      dueAt: formatUtc(due),
      createdAt: formatUtc(now),
      createdBy: input.actor,
    });
    await this.deps.audit.write({
      actor: input.actor,
      actorId: input.actorId ?? null,
      action: "reminder.add",
      target: String(row.id),
      reminderId: row.id,
      args: { text, due_at: row.dueAt, in: input.in ?? null, at: input.at ?? null },
      result: "ok",
    });
    await this.deps.store.appendEvent({
      ts: row.createdAt,
      kind: "reminder.added",
      payload: { id: row.id, due_at: row.dueAt },
    });
    this.deps.bus.publish({ kind: "reminder.added", ts: row.createdAt, payload: { id: row.id, text: row.text } });
    this.deps.wakeOutbox();
    return row;
  }

  private async requireActive(id: number): Promise<Reminder> {
    const row = await this.deps.store.getReminder(id);
    if (!row) throw new RpcError(RPC_CODES.NOT_FOUND, `напоминание ${id} не найдено`);
    return row;
  }

  async done(id: number, actor: string, actorId?: string | null): Promise<Reminder> {
    const row = await this.requireActive(id);
    if (row.status === "done") throw new RpcError(RPC_CODES.POLICY_DENIED, "напоминание уже выполнено");
    if (row.status === "cancelled") {
      throw new RpcError(RPC_CODES.POLICY_DENIED, "отменённое напоминание нельзя отметить выполненным");
    }
    const updated = await this.deps.store.updateReminder(id, { status: "done" });
    await this.deps.audit.write({
      actor,
      actorId,
      action: "reminder.done",
      target: String(id),
      reminderId: id,
      result: "ok",
    });
    this.deps.bus.publish({ kind: "reminder.done", ts: formatUtc(this.now()), payload: { id } });
    return updated ?? row;
  }

  async cancel(id: number, actor: string, actorId?: string | null): Promise<Reminder> {
    const row = await this.requireActive(id);
    if (row.status === "done") {
      throw new RpcError(RPC_CODES.POLICY_DENIED, "выполненное напоминание нельзя отменить");
    }
    const updated = await this.deps.store.updateReminder(id, { status: "cancelled" });
    await this.deps.audit.write({
      actor,
      actorId,
      action: "reminder.cancel",
      target: String(id),
      reminderId: id,
      result: "ok",
    });
    this.deps.bus.publish({ kind: "reminder.cancelled", ts: formatUtc(this.now()), payload: { id } });
    return updated ?? row;
  }

  /** Snooze → pending, snooze_count+1, сбрасываются notified_at и misfire (глобальные ограничения плана). */
  async snooze(
    id: number,
    minutes: number,
    actor: string,
    actorId?: string | null,
  ): Promise<Reminder> {
    const row = await this.requireActive(id);
    if (row.status === "done" || row.status === "cancelled") {
      throw new RpcError(RPC_CODES.POLICY_DENIED, `нельзя отложить напоминание в статусе ${row.status}`);
    }
    if (!Number.isInteger(minutes) || minutes < 1 || minutes > 1440) {
      throw new RpcError(RPC_CODES.INVALID_PARAMS, "minutes: целое от 1 до 1440");
    }
    const now = this.now();
    const due = new Date(now.getTime() + minutes * 60_000);
    const updated = await this.deps.store.updateReminder(id, {
      status: "pending",
      dueAt: formatUtc(due),
      snoozeCount: row.snoozeCount + 1,
      notifiedAt: null,
      misfire: false,
      generation: row.generation + 1,
    });
    await this.deps.store.deletePendingOutboxForReminder(id);
    await this.deps.audit.write({
      actor,
      actorId,
      action: "reminder.snooze",
      target: String(id),
      reminderId: id,
      args: { minutes },
      result: "ok",
    });
    this.deps.bus.publish({ kind: "reminder.snoozed", ts: formatUtc(now), payload: { id, minutes } });
    this.deps.wakeOutbox();
    return updated ?? row;
  }

  /**
   * Startup/periodic reconciliation: всё, что просрочено и pending, доставляется
   * с пометкой misfire (спека §12.1 п.5).
   */
  async reconcileDue(limit = 50): Promise<{ fired: number; misfired: number }> {
    const now = this.now();
    const due = await this.deps.store.dueReminders(formatUtc(now), limit);
    let misfired = 0;
    for (const reminder of due) {
      const res = await this.fire(reminder, now);
      if (res.reminder?.misfire) misfired += 1;
    }
    return { fired: due.length, misfired };
  }

  buildText(reminder: Reminder, now: Date): { text: string; severity: Severity } {
    const lateMs = now.getTime() - new Date(reminder.dueAt).getTime();
    if (lateMs > this.deps.policy().reminders.misfire_grace_seconds * 1000) {
      return {
        text: `⏰ Пропущено (${formatDuration(lateMs)} назад)\n${reminder.text}`,
        severity: "warning",
      };
    }
    return { text: `⏰ ${reminder.text}`, severity: "info" };
  }

  /** Помечает notified и ставит сообщения в очередь; дедуп по (reminder, generation, channel). */
  async fire(reminder: Reminder, now: Date = this.now()): Promise<{ reminder: Reminder | null; queued: number }> {
    const nowIso = formatUtc(now);
    const misfire = isMisfire(new Date(reminder.dueAt), now);
    const { text, severity } = this.buildText(reminder, now);
    const channels = this.deps.enabledChannels();
    const rows: NewOutbox[] = channels.map((channel) => ({
      channel,
      reminderId: reminder.id,
      generation: reminder.generation,
      dedupKey: null,
      text,
      severity,
      nextAttemptAt: nowIso,
      createdAt: nowIso,
    }));
    const { reminder: updated, enqueued } = await this.deps.store.fireReminderAtomic(reminder.id, {
      status: "notified",
      notifiedAt: nowIso,
      misfire,
      generation: reminder.generation,
    }, rows);

    await this.deps.audit.write({
      actor: "system",
      action: "reminder.notified",
      target: String(reminder.id),
      reminderId: reminder.id,
      args: { channels, misfire, queued: enqueued.length, due_at: reminder.dueAt },
      result: enqueued.length ? "ok" : "duplicate",
    });
    await this.deps.store.appendEvent({
      ts: nowIso,
      kind: "reminder.fired",
      payload: { id: reminder.id, misfire, channels, generation: reminder.generation },
    });
    this.deps.bus.publish({
      kind: "reminder.fired",
      ts: nowIso,
      payload: { id: reminder.id, text: reminder.text, misfire, queued: enqueued.length },
    });
    this.deps.wakeOutbox();
    return { reminder: updated, queued: enqueued.length };
  }

  async update(id: number, patch: ReminderPatch): Promise<Reminder | null> {
    return this.deps.store.updateReminder(id, patch);
  }
}

export interface OutboxSenderDeps {
  store: Store;
  audit: AuditLogger;
  bus: EventBus;
  policy: () => PolicyConfig;
  clock: Clock;
  transports: Map<ChannelName, OutboxTransport>;
}

export interface TickResult {
  attempted: number;
  sent: number;
  retried: number;
  dead: number;
}

/**
 * Outbox-отправитель с экспоненциальным backoff 5с → 1ч, максимумом попыток
 * и обработкой 429 retry_after (фикс P0-3, спека §10.4).
 */
export class OutboxSender {
  constructor(private readonly deps: OutboxSenderDeps) {}

  backoffMs(attempts: number): number {
    const { backoff_start_seconds: start, backoff_max_seconds: max } = this.deps.policy().outbox;
    return Math.min(start * 1000 * 2 ** Math.max(0, attempts - 1), max * 1000);
  }

  async processOnce(limit = 25): Promise<TickResult> {
    const now = this.deps.clock.now();
    const due = await this.deps.store.dueOutbox(formatUtc(now), limit);
    const result: TickResult = { attempted: due.length, sent: 0, retried: 0, dead: 0 };
    for (const row of due) {
      const outcome = await this.attempt(row, now);
      result[outcome] += 1;
    }
    return result;
  }

  private async attempt(row: OutboxRow, now: Date): Promise<"sent" | "retried" | "dead"> {
    const nowIso = formatUtc(now);
    const attempts = row.attempts + 1;
    const transport = this.deps.transports.get(row.channel);
    if (!transport) {
      await this.finish(row, { status: "dead", attempts, lastError: `нет транспорта канала ${row.channel}`, sentAt: null }, nowIso, "dead", "transport отсутствует");
      return "dead";
    }
    try {
      await transport.send(row);
      await this.deps.store.updateOutbox(row.id, {
        status: "sent",
        attempts,
        sentAt: nowIso,
        nextAttemptAt: nowIso,
        lastError: null,
      });
      await this.deps.audit.write({
        actor: "system",
        action: "outbox.sent",
        target: String(row.id),
        reminderId: row.reminderId,
        args: { channel: row.channel, attempts },
        result: "ok",
      });
      this.deps.bus.publish({
        kind: "outbox.sent",
        ts: nowIso,
        payload: { id: row.id, channel: row.channel, reminderId: row.reminderId },
      });
      return "sent";
    } catch (err) {
      const te =
        err instanceof TransportError
          ? err
          : new TransportError(redactText(err instanceof Error ? err.message : String(err)), false);
      const max = this.deps.policy().outbox.max_attempts;
      const message = redactText(te.message);
      if (te.permanent || attempts >= max) {
        await this.finish(
          row,
          { status: "dead", attempts, lastError: message, sentAt: null },
          nowIso,
          "dead",
          te.permanent ? "permanent" : "исчерпан лимит попыток",
        );
        return "dead";
      }
      const delay = te.retryAfterMs ?? this.backoffMs(attempts);
      await this.deps.store.updateOutbox(row.id, {
        status: "pending",
        attempts,
        lastError: message,
        nextAttemptAt: formatUtc(new Date(now.getTime() + delay)),
      });
      await this.deps.store.appendEvent({
        ts: nowIso,
        kind: "outbox.retry",
        payload: { id: row.id, attempts, delay_ms: delay, error: message },
      });
      this.deps.bus.publish({
        kind: "outbox.retry",
        ts: nowIso,
        payload: { id: row.id, attempts, delay_ms: delay },
      });
      return "retried";
    }
  }

  private async finish(
    row: OutboxRow,
    patch: OutboxPatch,
    ts: string,
    action: "dead",
    reason: string,
  ): Promise<void> {
    await this.deps.store.updateOutbox(row.id, patch);
    await this.deps.audit.write({
      actor: "system",
      action: "outbox.dead",
      target: String(row.id),
      reminderId: row.reminderId,
      args: { channel: row.channel, attempts: patch.attempts ?? row.attempts, reason },
      result: "error",
      detail: patch.lastError ?? reason,
    });
    this.deps.bus.publish({
      kind: "outbox.dead",
      ts,
      payload: { id: row.id, channel: row.channel, reason: patch.lastError ?? reason },
    });
  }

  /** Ручной повтор из панели: не обнуляет счётчик попыток, только переносит срок. */
  async retryNow(id: number): Promise<OutboxRow | null> {
    const row = await this.deps.store.getOutbox(id);
    if (!row) throw new RpcError(RPC_CODES.NOT_FOUND, `запись outbox ${id} не найдена`);
    if (row.status === "sent") throw new RpcError(RPC_CODES.POLICY_DENIED, "сообщение уже доставлено");
    return this.deps.store.updateOutbox(id, {
      status: "pending",
      nextAttemptAt: formatUtc(this.deps.clock.now()),
    });
  }
}

export interface HousekeepingResult {
  events: number;
  audit: number;
  outbox_sent: number;
  processed_messages: number;
}

/**Retention-очистка (фикс P1-11): dead-строки outbox никогда не удаляются автоматически. */
export class Housekeeping {
  constructor(
    private readonly deps: { store: Store; policy: () => PolicyConfig; clock: Clock; bus: EventBus },
  ) {}

  async runOnce(): Promise<HousekeepingResult> {
    const now = this.deps.clock.now().getTime();
    const r = this.deps.policy().retention;
    const day = 86_400_000;
    const events = await this.deps.store.pruneEvents(formatUtc(new Date(now - r.events_days * day)));
    const audit = await this.deps.store.pruneAudit(formatUtc(new Date(now - r.audit_days * day)));
    const outboxSent = await this.deps.store.pruneOutboxSent(formatUtc(new Date(now - r.outbox_sent_days * day)));
    const processed = await this.deps.store.pruneProcessed(formatUtc(new Date(now - r.processed_messages_days * day)));
    const result = { events, audit, outbox_sent: outboxSent, processed_messages: processed };
    const ts = formatUtc(new Date(now));
    await this.deps.store.appendEvent({ ts, kind: "housekeeping", payload: result });
    this.deps.bus.publish({ kind: "housekeeping", ts, payload: result });
    return result;
  }
}


