import type {
  AuditRow,
  ChannelName,
  EventRow,
  OutboxCounts,
  OutboxRow,
  OutboxStatus,
  Reminder,
  ReminderCounts,
  ReminderStatus,
  Severity,
} from "./types";

export interface NewReminder {
  text: string;
  dueAt: string;
  createdAt: string;
  createdBy: string;
}

export interface NewOutbox {
  channel: ChannelName;
  reminderId: number | null;
  generation: number | null;
  dedupKey: string | null;
  text: string;
  severity: Severity;
  nextAttemptAt: string;
  createdAt: string;
}

export interface NewAudit {
  ts: string;
  actor: string;
  actorId?: string | null;
  action: string;
  target?: string | null;
  argsRedacted?: unknown;
  result: string;
  detail?: string | null;
  reminderId?: number | null;
}

export interface ReminderPatch {
  text?: string;
  dueAt?: string;
  status?: ReminderStatus;
  misfire?: boolean;
  snoozeCount?: number;
  notifiedAt?: string | null;
  generation?: number;
}

export interface OutboxPatch {
  status?: OutboxStatus;
  attempts?: number;
  nextAttemptAt?: string;
  lastError?: string | null;
  sentAt?: string | null;
}

export interface ListFilter {
  status?: ReminderStatus | "all";
  search?: string;
  limit?: number;
}

export interface AuditFilter {
  limit?: number;
  action?: string;
  reminderId?: number;
  actor?: string;
  search?: string;
}

export type StoreKind = "postgres" | "memory";

/**
 * Единый интерфейс хранилища. `fireReminderAtomic` — единственный составной
 * запрос, которому действительно нужна атомарность (напоминание + очередь).
 */
export interface Store {
  readonly kind: StoreKind;
  migrate(): Promise<void>;
  listTables(): Promise<string[]>;
  schemaVersion(): Promise<number>;
  close(): Promise<void>;

  metaGet(key: string): Promise<string | null>;
  metaSet(key: string, value: string): Promise<void>;

  insertReminder(row: NewReminder): Promise<Reminder>;
  getReminder(id: number): Promise<Reminder | null>;
  listReminders(filter?: ListFilter): Promise<Reminder[]>;
  dueReminders(nowIso: string, limit?: number): Promise<Reminder[]>;
  updateReminder(id: number, patch: ReminderPatch): Promise<Reminder | null>;
  reminderCounts(): Promise<ReminderCounts>;

  enqueueOutbox(row: NewOutbox): Promise<{ row: OutboxRow; deduped: boolean }>;
  getOutbox(id: number): Promise<OutboxRow | null>;
  listOutbox(filter?: { status?: OutboxStatus | "all"; limit?: number }): Promise<OutboxRow[]>;
  dueOutbox(nowIso: string, limit?: number): Promise<OutboxRow[]>;
  updateOutbox(id: number, patch: OutboxPatch): Promise<OutboxRow | null>;
  /** Snooze: удалить ещё не отправленные уведомления старой generation. */
  deletePendingOutboxForReminder(reminderId: number): Promise<number>;
  outboxCounts(): Promise<OutboxCounts>;
  pruneOutboxSent(beforeIso: string): Promise<number>;

  /** Атомарно: пометить напоминание notified (+generation) и поставить строки в outbox. */
  fireReminderAtomic(
    reminderId: number,
    patch: ReminderPatch,
    rows: NewOutbox[],
  ): Promise<{ reminder: Reminder | null; enqueued: OutboxRow[] }>;

  appendAudit(row: NewAudit): Promise<AuditRow>;
  listAudit(filter?: AuditFilter): Promise<AuditRow[]>;
  pruneAudit(beforeIso: string): Promise<number>;
  countAudit(): Promise<number>;

  appendEvent(row: { ts: string; kind: string; payload: unknown }): Promise<EventRow>;
  listEvents(limit?: number): Promise<EventRow[]>;
  pruneEvents(beforeIso: string): Promise<number>;

  markProcessed(updateId: number, ts: string): Promise<boolean>;
  pruneProcessed(beforeIso: string): Promise<number>;

}
