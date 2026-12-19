/** Типы доменной модели Этапа 1 (спека §6). */

export type ReminderStatus = "pending" | "notified" | "done" | "cancelled";
export type OutboxStatus = "pending" | "sent" | "dead";
export type ChannelName = "desktop" | "telegram";
export type Severity = "info" | "warning" | "critical";

export interface Reminder {
  id: number;
  text: string;
  dueAt: string;
  createdAt: string;
  createdBy: string;
  status: ReminderStatus;
  misfire: boolean;
  snoozeCount: number;
  notifiedAt: string | null;
  generation: number;
}

export interface OutboxRow {
  id: number;
  channel: ChannelName;
  reminderId: number | null;
  generation: number | null;
  dedupKey: string | null;
  payload: { text: string; severity: Severity; reminderId?: number };
  status: OutboxStatus;
  attempts: number;
  nextAttemptAt: string;
  lastError: string | null;
  createdAt: string;
  sentAt: string | null;
}

export interface AuditRow {
  id: number;
  ts: string;
  actor: string;
  actorId: string | null;
  action: string;
  target: string | null;
  argsRedacted: unknown;
  result: string;
  detail: string | null;
  reminderId: number | null;
}

export interface EventRow {
  id: number;
  ts: string;
  kind: string;
  payload: unknown;
}

export interface ReminderCounts {
  pending: number;
  notified: number;
  done: number;
  cancelled: number;
  total: number;
}

export interface OutboxCounts {
  pending: number;
  sent: number;
  dead: number;
  total: number;
}

export const EXPECTED_TABLES = [
  "schema_migrations",
  "meta",
  "reminders",
  "outbox",
  "audit_log",
  "events",
  "processed_messages",
  "monitor_state",
  "runs",
  "run_steps",
  "definition_state",
  "pending_confirmations",
] as const;

export const TEXT_LIMIT = 4096;
