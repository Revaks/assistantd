import {
  LATEST_SCHEMA_VERSION,
  MIGRATIONS,
  TABLE_NAMES,
  UnsupportedSchemaError,
} from "./migrations";
import type {
  AuditFilter,
  ListFilter,
  NewAudit,
  NewOutbox,
  NewReminder,
  OutboxPatch,
  ReminderPatch,
  Store,
} from "./store";
import type {
  AuditRow,
  EventRow,
  OutboxCounts,
  OutboxRow,
  OutboxStatus,
  Reminder,
  ReminderCounts,
} from "./types";

/**
 * Референсное хранилище «память»: используется, когда PostgreSQL не настроен
 * (фикс P0-5 — панель обязана стартовать без БД) и для selftest'ов.
 */
export class MemoryStore implements Store {
  readonly kind = "memory" as const;

  private reminders = new Map<number, Reminder>();
  private outbox = new Map<number, OutboxRow>();
  private audit: AuditRow[] = [];
  private events: EventRow[] = [];
  private meta = new Map<string, string>();
  private processed = new Map<number, string>();
  private ids = new Map<string, number>();
  private versions: number[] = [];

  async migrate(): Promise<void> {
    const current = this.versions.length ? Math.max(...this.versions) : 0;
    if (current > LATEST_SCHEMA_VERSION) throw new UnsupportedSchemaError(current);
    for (const m of MIGRATIONS) if (!this.versions.includes(m.version)) this.versions.push(m.version);
  }

  async listTables(): Promise<string[]> {
    return [...TABLE_NAMES];
  }

  async schemaVersion(): Promise<number> {
    return this.versions.length ? Math.max(...this.versions) : 0;
  }

  async close(): Promise<void> {
    /* noop */
  }

  async metaGet(key: string): Promise<string | null> {
    return this.meta.get(key) ?? null;
  }

  async metaSet(key: string, value: string): Promise<void> {
    this.meta.set(key, value);
  }

  async nextNumericId(key: string): Promise<number> {
    const next = (this.ids.get(key) ?? 0) + 1;
    this.ids.set(key, next);
    return next;
  }

  async insertReminder(row: NewReminder): Promise<Reminder> {
    const reminder: Reminder = {
      id: await this.nextNumericId("reminders"),
      text: row.text,
      dueAt: row.dueAt,
      createdAt: row.createdAt,
      createdBy: row.createdBy,
      status: "pending",
      misfire: false,
      snoozeCount: 0,
      notifiedAt: null,
      generation: 0,
    };
    this.reminders.set(reminder.id, reminder);
    return { ...reminder };
  }

  async getReminder(id: number): Promise<Reminder | null> {
    const r = this.reminders.get(id);
    return r ? { ...r } : null;
  }

  async listReminders(filter: ListFilter = {}): Promise<Reminder[]> {
    let rows = [...this.reminders.values()];
    if (filter.status && filter.status !== "all") rows = rows.filter((r) => r.status === filter.status);
    if (filter.search) {
      const q = filter.search.toLowerCase();
      rows = rows.filter((r) => r.text.toLowerCase().includes(q));
    }
    rows.sort((a, b) => (a.dueAt < b.dueAt ? -1 : a.dueAt > b.dueAt ? 1 : b.id - a.id));
    return rows.slice(0, filter.limit ?? 50).map((r) => ({ ...r }));
  }

  async dueReminders(nowIso: string, limit = 100): Promise<Reminder[]> {
    return [...this.reminders.values()]
      .filter((r) => r.status === "pending" && r.dueAt <= nowIso)
      .sort((a, b) => (a.dueAt < b.dueAt ? -1 : 1))
      .slice(0, limit)
      .map((r) => ({ ...r }));
  }

  async updateReminder(id: number, patch: ReminderPatch): Promise<Reminder | null> {
    const r = this.reminders.get(id);
    if (!r) return null;
    const next: Reminder = { ...r, ...stripUndefined(patch) };
    this.reminders.set(id, next);
    return { ...next };
  }

  async reminderCounts(): Promise<ReminderCounts> {
    const acc: ReminderCounts = { pending: 0, notified: 0, done: 0, cancelled: 0, total: 0 };
    for (const r of this.reminders.values()) {
      acc[r.status] += 1;
      acc.total += 1;
    }
    return acc;
  }

  async enqueueOutbox(row: NewOutbox): Promise<{ row: OutboxRow; deduped: boolean }> {
    const existing = this.findOutboxDuplicate(row);
    if (existing) return { row: { ...existing }, deduped: true };
    const created: OutboxRow = {
      id: await this.nextNumericId("outbox"),
      channel: row.channel,
      reminderId: row.reminderId,
      generation: row.generation,
      dedupKey: row.dedupKey,
      payload: { text: row.text, severity: row.severity, ...(row.reminderId ? { reminderId: row.reminderId } : {}) },
      status: "pending",
      attempts: 0,
      nextAttemptAt: row.nextAttemptAt,
      lastError: null,
      createdAt: row.createdAt,
      sentAt: null,
    };
    this.outbox.set(created.id, created);
    return { row: { ...created }, deduped: false };
  }

  private findOutboxDuplicate(row: NewOutbox): OutboxRow | undefined {
    if (row.reminderId !== null && row.generation !== null) {
      const hit = [...this.outbox.values()].find(
        (o) =>
          o.channel === row.channel &&
          o.reminderId === row.reminderId &&
          o.generation === row.generation,
      );
      if (hit) return hit;
    }
    if (row.dedupKey) {
      const hit = [...this.outbox.values()].find((o) => o.dedupKey === row.dedupKey);
      if (hit) return hit;
    }
    return undefined;
  }

  async getOutbox(id: number): Promise<OutboxRow | null> {
    const o = this.outbox.get(id);
    return o ? { ...o } : null;
  }

  async listOutbox(filter: { status?: OutboxStatus | "all"; limit?: number } = {}): Promise<OutboxRow[]> {
    let rows = [...this.outbox.values()];
    if (filter.status && filter.status !== "all") rows = rows.filter((r) => r.status === filter.status);
    rows.sort((a, b) => (a.nextAttemptAt < b.nextAttemptAt ? -1 : a.nextAttemptAt > b.nextAttemptAt ? 1 : b.id - a.id));
    return rows.slice(0, filter.limit ?? 50).map((r) => ({ ...r }));
  }

  async dueOutbox(nowIso: string, limit = 25): Promise<OutboxRow[]> {
    return [...this.outbox.values()]
      .filter((o) => o.status === "pending" && o.nextAttemptAt <= nowIso)
      .sort((a, b) => (a.nextAttemptAt < b.nextAttemptAt ? -1 : 1))
      .slice(0, limit)
      .map((o) => ({ ...o }));
  }

  async deletePendingOutboxForReminder(reminderId: number): Promise<number> {
    let removed = 0;
    for (const [id, row] of this.outbox) {
      if (row.reminderId === reminderId && row.status === "pending") {
        this.outbox.delete(id);
        removed += 1;
      }
    }
    return removed;
  }

  async updateOutbox(id: number, patch: OutboxPatch): Promise<OutboxRow | null> {
    const o = this.outbox.get(id);
    if (!o) return null;
    const next: OutboxRow = { ...o, ...stripUndefined(patch) };
    this.outbox.set(id, next);
    return { ...next };
  }

  async outboxCounts(): Promise<OutboxCounts> {
    const acc: OutboxCounts = { pending: 0, sent: 0, dead: 0, total: 0 };
    for (const o of this.outbox.values()) {
      acc[o.status] += 1;
      acc.total += 1;
    }
    return acc;
  }

  async pruneOutboxSent(beforeIso: string): Promise<number> {
    let n = 0;
    for (const [id, o] of this.outbox) {
      if (o.status === "sent" && (o.sentAt ?? o.createdAt) < beforeIso) {
        this.outbox.delete(id);
        n += 1;
      }
    }
    return n;
  }

  async fireReminderAtomic(
    reminderId: number,
    patch: ReminderPatch,
    rows: NewOutbox[],
  ): Promise<{ reminder: Reminder | null; enqueued: OutboxRow[] }> {
    const reminder = await this.updateReminder(reminderId, patch);
    const enqueued: OutboxRow[] = [];
    for (const row of rows) {
      const res = await this.enqueueOutbox(row);
      if (!res.deduped) enqueued.push(res.row);
    }
    return { reminder, enqueued };
  }

  async appendAudit(row: NewAudit): Promise<AuditRow> {
    const created: AuditRow = {
      id: await this.nextNumericId("audit_log"),
      ts: row.ts,
      actor: row.actor,
      actorId: row.actorId ?? null,
      action: row.action,
      target: row.target ?? null,
      argsRedacted: row.argsRedacted ?? null,
      result: row.result,
      detail: row.detail ?? null,
      reminderId: row.reminderId ?? null,
    };
    this.audit.push(created);
    if (this.audit.length > 5000) this.audit.splice(0, this.audit.length - 5000);
    return { ...created };
  }

  async listAudit(filter: AuditFilter = {}): Promise<AuditRow[]> {
    let rows = [...this.audit];
    if (filter.action) rows = rows.filter((r) => r.action === filter.action);
    if (filter.actor) rows = rows.filter((r) => r.actor === filter.actor);
    if (filter.reminderId !== undefined) rows = rows.filter((r) => r.reminderId === filter.reminderId);
    if (filter.search) {
      const q = filter.search.toLowerCase();
      rows = rows.filter(
        (r) =>
          r.action.toLowerCase().includes(q) ||
          (r.target ?? "").toLowerCase().includes(q) ||
          (r.detail ?? "").toLowerCase().includes(q) ||
          String(r.argsRedacted ?? "").toLowerCase().includes(q),
      );
    }
    rows.sort((a, b) => (a.ts === b.ts ? b.id - a.id : a.ts < b.ts ? 1 : -1));
    return rows.slice(0, filter.limit ?? 100).map((r) => ({ ...r }));
  }

  async pruneAudit(beforeIso: string): Promise<number> {
    const before = this.audit.length;
    this.audit = this.audit.filter((r) => r.ts >= beforeIso);
    return before - this.audit.length;
  }

  async countAudit(): Promise<number> {
    return this.audit.length;
  }

  async appendEvent(row: { ts: string; kind: string; payload: unknown }): Promise<EventRow> {
    const created: EventRow = {
      id: await this.nextNumericId("events"),
      ts: row.ts,
      kind: row.kind,
      payload: row.payload,
    };
    this.events.push(created);
    if (this.events.length > 2000) this.events.splice(0, this.events.length - 2000);
    return { ...created };
  }

  async listEvents(limit = 50): Promise<EventRow[]> {
    return this.events.slice(-limit).reverse().map((e) => ({ ...e }));
  }

  async pruneEvents(beforeIso: string): Promise<number> {
    const before = this.events.length;
    this.events = this.events.filter((e) => e.ts >= beforeIso);
    return before - this.events.length;
  }

  async markProcessed(updateId: number, ts: string): Promise<boolean> {
    if (this.processed.has(updateId)) return false;
    this.processed.set(updateId, ts);
    return true;
  }

  async pruneProcessed(beforeIso: string): Promise<number> {
    const before = this.processed.size;
    for (const [id, ts] of this.processed) if (ts < beforeIso) this.processed.delete(id);
    return before - this.processed.size;
  }

  /** Только для selftest: полное состояние. */
  debugSnapshot(): { reminders: number; outbox: number; audit: number } {
    return { reminders: this.reminders.size, outbox: this.outbox.size, audit: this.audit.length };
  }
}

function stripUndefined<T extends object>(patch: T): Partial<T> {
  const out: Partial<T> = {};
  for (const [k, v] of Object.entries(patch) as Array<[keyof T, T[keyof T]]>) {
    if (v !== undefined) out[k] = v;
  }
  return out;
}


