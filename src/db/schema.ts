import { integer, pgTable, primaryKey, smallint, text, unique } from "drizzle-orm/pg-core";

/**
 * Схема Этапа 1 (спека §6.2). Источник истины для рантайма — `src/core/migrations.ts`
 * с версионированными миграциями; здесь то же описание в Drizzle для инструментов
 * (`drizzle-kit`) и типобезопасных запросов в будущем.
 */

export const schemaMigrations = pgTable("schema_migrations", {
  version: integer("version").primaryKey(),
  appliedAt: text("applied_at").notNull(),
});

export const meta = pgTable("meta", {
  key: text("key").primaryKey(),
  value: text("value").notNull(),
});

export const reminders = pgTable("reminders", {
  id: integer("id").generatedByDefaultAsIdentity().primaryKey(),
  text: text("text").notNull(),
  dueAt: text("due_at").notNull(),
  createdAt: text("created_at").notNull(),
  createdBy: text("created_by").notNull().default("user"),
  status: text("status").notNull().default("pending"),
  misfire: smallint("misfire").notNull().default(0),
  snoozeCount: integer("snooze_count").notNull().default(0),
  notifiedAt: text("notified_at"),
  generation: integer("generation").notNull().default(0),
});

export const outbox = pgTable("outbox", {
  id: integer("id").generatedByDefaultAsIdentity().primaryKey(),
  channel: text("channel").notNull(),
  reminderId: integer("reminder_id"),
  generation: integer("generation"),
  dedupKey: text("dedup_key"),
  payload: text("payload").notNull(),
  severity: text("severity").notNull().default("info"),
  status: text("status").notNull().default("pending"),
  attempts: integer("attempts").notNull().default(0),
  nextAttemptAt: text("next_attempt_at").notNull(),
  lastError: text("last_error"),
  createdAt: text("created_at").notNull(),
  sentAt: text("sent_at"),
});

export const auditLog = pgTable("audit_log", {
  id: integer("id").generatedByDefaultAsIdentity().primaryKey(),
  ts: text("ts").notNull(),
  actor: text("actor").notNull(),
  actorId: text("actor_id"),
  action: text("action").notNull(),
  target: text("target"),
  argsRedacted: text("args_redacted"),
  result: text("result").notNull(),
  detail: text("detail"),
  reminderId: integer("reminder_id"),
});

export const events = pgTable("events", {
  id: integer("id").generatedByDefaultAsIdentity().primaryKey(),
  ts: text("ts").notNull(),
  kind: text("kind").notNull(),
  payload: text("payload").notNull(),
});

export const processedMessages = pgTable("processed_messages", {
  updateId: integer("update_id").primaryKey(),
  ts: text("ts").notNull(),
});

export const monitorState = pgTable("monitor_state", {
  monitorId: text("monitor_id").primaryKey(),
  state: text("state").notNull(),
  since: text("since").notNull(),
  value: text("value"),
  consecutiveErrors: integer("consecutive_errors").notNull().default(0),
  updatedAt: text("updated_at").notNull(),
});

export const runs = pgTable("runs", {
  id: text("id").primaryKey(),
  defType: text("def_type").notNull(),
  defId: text("def_id").notNull(),
  triggerType: text("trigger_type").notNull(),
  status: text("status").notNull().default("queued"),
  createdAt: text("created_at").notNull(),
  startedAt: text("started_at"),
  finishedAt: text("finished_at"),
  error: text("error"),
});

export const runSteps = pgTable(
  "run_steps",
  {
    id: integer("id").generatedByDefaultAsIdentity().primaryKey(),
    runId: text("run_id").notNull(),
    idx: integer("idx").notNull(),
    tool: text("tool").notNull(),
    status: text("status").notNull().default("queued"),
    args: text("args"),
    output: text("output"),
    exitCode: integer("exit_code"),
    startedAt: text("started_at"),
    finishedAt: text("finished_at"),
    error: text("error"),
  },
  (t) => [unique("run_steps_run_id_idx_key").on(t.runId, t.idx)],
);

export const definitionState = pgTable(
  "definition_state",
  {
    defType: text("def_type").notNull(),
    defId: text("def_id").notNull(),
    lastRunAt: text("last_run_at"),
    nextRunAt: text("next_run_at"),
    consecutiveFailures: integer("consecutive_failures").notNull().default(0),
    disabledUntil: text("disabled_until"),
  },
  (t) => [primaryKey({ columns: [t.defType, t.defId] })],
);

export const pendingConfirmations = pgTable("pending_confirmations", {
  id: text("id").primaryKey(),
  runId: text("run_id"),
  kind: text("kind").notNull(),
  payload: text("payload").notNull(),
  createdAt: text("created_at").notNull(),
  expiresAt: text("expires_at").notNull(),
  status: text("status").notNull().default("pending"),
  answeredAt: text("answered_at"),
  answeredBy: text("answered_by"),
});
