import { sql, type SQL } from "drizzle-orm";
import { getDb, type DbHandle } from "@/db";
import {
  LATEST_SCHEMA_VERSION,
  MIGRATIONS,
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
  Reminder,
  ReminderCounts,
} from "./types";

type Row = Record<string, unknown>;
type Executable = Pick<DbHandle, "execute">;

async function rows(handle: Executable, query: SQL): Promise<Row[]> {
  const res = (await handle.execute(query)) as Row[] | { rows?: Row[] };
  if (Array.isArray(res)) return res;
  if (res && Array.isArray(res.rows)) return res.rows;
  return [];
}

function toBool(v: unknown): boolean {
  return v === 1 || v === "1" || v === true;
}

function mapReminder(r: Row): Reminder {
  return {
    id: Number(r.id),
    text: String(r.text),
    dueAt: String(r.due_at),
    createdAt: String(r.created_at),
    createdBy: String(r.created_by),
    status: String(r.status) as Reminder["status"],
    misfire: toBool(r.misfire),
    snoozeCount: Number(r.snooze_count ?? 0),
    notifiedAt: r.notified_at ? String(r.notified_at) : null,
    generation: Number(r.generation ?? 0),
  };
}

function mapOutbox(r: Row): OutboxRow {
  let payload: OutboxRow["payload"] = { text: "", severity: "info" };
  try {
    const parsed = JSON.parse(String(r.payload ?? "{}"));
    if (parsed && typeof parsed === "object") payload = parsed as OutboxRow["payload"];
  } catch {
    /* повреждённый payload не должен ронять панель */
  }
  return {
    id: Number(r.id),
    channel: String(r.channel) as OutboxRow["channel"],
    reminderId: r.reminder_id === null || r.reminder_id === undefined ? null : Number(r.reminder_id),
    generation: r.generation === null || r.generation === undefined ? null : Number(r.generation),
    dedupKey: r.dedup_key ? String(r.dedup_key) : null,
    payload,
    status: String(r.status) as OutboxRow["status"],
    attempts: Number(r.attempts ?? 0),
    nextAttemptAt: String(r.next_attempt_at),
    lastError: r.last_error ? String(r.last_error) : null,
    createdAt: String(r.created_at),
    sentAt: r.sent_at ? String(r.sent_at) : null,
  };
}

function mapAudit(r: Row): AuditRow {
  let args: unknown = null;
  if (r.args_redacted) {
    try {
      args = JSON.parse(String(r.args_redacted));
    } catch {
      args = String(r.args_redacted);
    }
  }
  return {
    id: Number(r.id),
    ts: String(r.ts),
    actor: String(r.actor),
    actorId: r.actor_id ? String(r.actor_id) : null,
    action: String(r.action),
    target: r.target ? String(r.target) : null,
    argsRedacted: args,
    result: String(r.result),
    detail: r.detail ? String(r.detail) : null,
    reminderId:
      r.reminder_id === null || r.reminder_id === undefined ? null : Number(r.reminder_id),
  };
}

/** PostgreSQL-хранилище боевого режима панели (демо-сессии и состояние ядра). */
export class PgStore implements Store {
  readonly kind = "postgres" as const;

  private constructor(readonly db: DbHandle) {}

  static async connect(): Promise<PgStore | null> {
    const cached = await getDb();
    return cached ? new PgStore(cached.db) : null;
  }

  async migrate(): Promise<void> {
    const existing = await rows(
      this.db,
      sql`select table_name as t from information_schema.tables where table_schema = 'public'`,
    );
    const hasMigrations = existing.some((r) => String(r.t) === "schema_migrations");
    if (!hasMigrations) {
      for (const statement of MIGRATIONS[0].statements) {
        await this.db.execute(sql.raw(statement));
      }
      for (const m of MIGRATIONS.slice(1)) {
        for (const statement of m.statements) await this.db.execute(sql.raw(statement));
      }
      const now = new Date().toISOString();
      for (const m of MIGRATIONS) {
        await this.db.execute(
          sql`insert into schema_migrations (version, applied_at) values (${m.version}, ${now})
              on conflict (version) do nothing`,
        );
      }
      return;
    }
    const versionRows = await rows(this.db, sql`select version as v from schema_migrations`);
    const current = versionRows.reduce((acc, r) => Math.max(acc, Number(r.v) || 0), 0);
    if (current > LATEST_SCHEMA_VERSION) throw new UnsupportedSchemaError(current);
    const now = new Date().toISOString();
    for (const m of MIGRATIONS) {
      if (m.version <= current) continue;
      for (const statement of m.statements) await this.db.execute(sql.raw(statement));
      await this.db.execute(
        sql`insert into schema_migrations (version, applied_at) values (${m.version}, ${now})
            on conflict (version) do nothing`,
      );
    }
  }

  async listTables(): Promise<string[]> {
    const res = await rows(
      this.db,
      sql`select table_name as t from information_schema.tables where table_schema = 'public'`,
    );
    return res.map((r) => String(r.t));
  }

  async schemaVersion(): Promise<number> {
    try {
      const res = await rows(this.db, sql`select coalesce(max(version), 0) as v from schema_migrations`);
      return Number(res[0]?.v ?? 0);
    } catch {
      return 0;
    }
  }

  async close(): Promise<void> {
    /* пул живёт в globalThis: переиспользуется между запросами */
  }

  async metaGet(key: string): Promise<string | null> {
    const res = await rows(this.db, sql`select value from meta where key = ${key}`);
    return res.length ? String(res[0].value) : null;
  }

  async metaSet(key: string, value: string): Promise<void> {
    await this.db.execute(
      sql`insert into meta (key, value) values (${key}, ${value})
          on conflict (key) do update set value = excluded.value`,
    );
  }

  async nextNumericId(): Promise<number> {
    throw new Error("nextNumericId не используется в боевом режиме");
  }

  async insertReminder(row: NewReminder): Promise<Reminder> {
    const res = await rows(
      this.db,
      sql`insert into reminders (text, due_at, created_at, created_by)
          values (${row.text}, ${row.dueAt}, ${row.createdAt}, ${row.createdBy})
          returning *`,
    );
    return mapReminder(res[0]);
  }

  async getReminder(id: number): Promise<Reminder | null> {
    const res = await rows(this.db, sql`select * from reminders where id = ${id}`);
    return res.length ? mapReminder(res[0]) : null;
  }

  async listReminders(filter: ListFilter = {}): Promise<Reminder[]> {
    const where: SQL[] = [];
    if (filter.status && filter.status !== "all") where.push(sql`status = ${filter.status}`);
    if (filter.search) where.push(sql`lower(text) like lower(${"%" + filter.search + "%"})`);
    const clause = where.length ? sql`where ${sql.join(where, sql` and `)}` : sql``;
    const limit = Math.min(Math.max(filter.limit ?? 50, 1), 200);
    const res = await rows(
      this.db,
      sql`select * from reminders ${clause} order by due_at asc, id desc limit ${limit}`,
    );
    return res.map(mapReminder);
  }

  async dueReminders(nowIso: string, limit = 100): Promise<Reminder[]> {
    const res = await rows(
      this.db,
      sql`select * from reminders where status = 'pending' and due_at <= ${nowIso}
          order by due_at asc limit ${Math.min(limit, 200)}`,
    );
    return res.map(mapReminder);
  }

  async updateReminder(id: number, patch: ReminderPatch): Promise<Reminder | null> {
    const sets: SQL[] = [];
    if (patch.text !== undefined) sets.push(sql`text = ${patch.text}`);
    if (patch.dueAt !== undefined) sets.push(sql`due_at = ${patch.dueAt}`);
    if (patch.status !== undefined) sets.push(sql`status = ${patch.status}`);
    if (patch.misfire !== undefined) sets.push(sql`misfire = ${patch.misfire ? 1 : 0}`);
    if (patch.snoozeCount !== undefined) sets.push(sql`snooze_count = ${patch.snoozeCount}`);
    if (patch.notifiedAt !== undefined) sets.push(sql`notified_at = ${patch.notifiedAt}`);
    if (patch.generation !== undefined) sets.push(sql`generation = ${patch.generation}`);
    if (!sets.length) return this.getReminder(id);
    const res = await rows(
      this.db,
      sql`update reminders set ${sql.join(sets, sql`, `)} where id = ${id} returning *`,
    );
    return res.length ? mapReminder(res[0]) : null;
  }

  async reminderCounts(): Promise<ReminderCounts> {
    const res = await rows(this.db, sql`select status, count(*)::int as n from reminders group by status`);
    const acc: ReminderCounts = { pending: 0, notified: 0, done: 0, cancelled: 0, total: 0 };
    for (const r of res) {
      const n = Number(r.n) || 0;
      const status = String(r.status) as keyof ReminderCounts;
      if (status in acc) acc[status] += n;
      acc.total += n;
    }
    return acc;
  }

  async enqueueOutbox(row: NewOutbox): Promise<{ row: OutboxRow; deduped: boolean }> {
    const payload = JSON.stringify({
      text: row.text,
      severity: row.severity,
      ...(row.reminderId ? { reminderId: row.reminderId } : {}),
    });
    try {
      const res = await rows(
        this.db,
        sql`insert into outbox (channel, reminder_id, generation, dedup_key, payload, severity, status,
                                attempts, next_attempt_at, created_at)
             values (${row.channel}, ${row.reminderId}, ${row.generation}, ${row.dedupKey}, ${payload},
                     ${row.severity}, 'pending', 0, ${row.nextAttemptAt}, ${row.createdAt})
             returning *`,
      );
      return { row: mapOutbox(res[0]), deduped: false };
    } catch (err) {
      if (isUniqueViolation(err)) {
        const found = await rows(
          this.db,
          row.reminderId !== null && row.generation !== null
            ? sql`select * from outbox where channel = ${row.channel} and reminder_id = ${row.reminderId}
                   and generation = ${row.generation} limit 1`
            : sql`select * from outbox where dedup_key = ${row.dedupKey} limit 1`,
        );
        if (found.length) return { row: mapOutbox(found[0]), deduped: true };
      }
      throw err;
    }
  }

  async getOutbox(id: number): Promise<OutboxRow | null> {
    const res = await rows(this.db, sql`select * from outbox where id = ${id}`);
    return res.length ? mapOutbox(res[0]) : null;
  }

  async listOutbox(
    filter: { status?: OutboxRow["status"] | "all"; limit?: number } = {},
  ): Promise<OutboxRow[]> {
    const where: SQL[] = [];
    if (filter.status && filter.status !== "all") where.push(sql`status = ${filter.status}`);
    const clause = where.length ? sql`where ${sql.join(where, sql` and `)}` : sql``;
    const res = await rows(
      this.db,
      sql`select * from outbox ${clause}
          order by (status = 'pending') desc, next_attempt_at asc, id desc
          limit ${Math.min(filter.limit ?? 50, 200)}`,
    );
    return res.map(mapOutbox);
  }

  async dueOutbox(nowIso: string, limit = 25): Promise<OutboxRow[]> {
    const res = await rows(
      this.db,
      sql`select * from outbox where status = 'pending' and next_attempt_at <= ${nowIso}
          order by next_attempt_at asc limit ${Math.min(limit, 100)}`,
    );
    return res.map(mapOutbox);
  }

  async deletePendingOutboxForReminder(reminderId: number): Promise<number> {
    const res = (await this.db.execute(
      sql`delete from outbox where reminder_id = ${reminderId} and status = 'pending'`,
    )) as { rowCount?: number } | unknown;
    if (res && typeof res === "object" && "rowCount" in res) {
      return Number((res as { rowCount?: number }).rowCount ?? 0);
    }
    return 0;
  }

  async updateOutbox(id: number, patch: OutboxPatch): Promise<OutboxRow | null> {
    const sets: SQL[] = [];
    if (patch.status !== undefined) sets.push(sql`status = ${patch.status}`);
    if (patch.attempts !== undefined) sets.push(sql`attempts = ${patch.attempts}`);
    if (patch.nextAttemptAt !== undefined) sets.push(sql`next_attempt_at = ${patch.nextAttemptAt}`);
    if (patch.lastError !== undefined) sets.push(sql`last_error = ${patch.lastError}`);
    if (patch.sentAt !== undefined) sets.push(sql`sent_at = ${patch.sentAt}`);
    if (!sets.length) return this.getOutbox(id);
    const res = await rows(
      this.db,
      sql`update outbox set ${sql.join(sets, sql`, `)} where id = ${id} returning *`,
    );
    return res.length ? mapOutbox(res[0]) : null;
  }

  async outboxCounts(): Promise<OutboxCounts> {
    const res = await rows(this.db, sql`select status, count(*)::int as n from outbox group by status`);
    const acc: OutboxCounts = { pending: 0, sent: 0, dead: 0, total: 0 };
    for (const r of res) {
      const n = Number(r.n) || 0;
      const status = String(r.status) as keyof OutboxCounts;
      if (status in acc) acc[status] += n;
      acc.total += n;
    }
    return acc;
  }

  async pruneOutboxSent(beforeIso: string): Promise<number> {
    const res = await rows(
      this.db,
      sql`delete from outbox where status = 'sent' and coalesce(sent_at, created_at) < ${beforeIso} returning id`,
    );
    return res.length;
  }

  async fireReminderAtomic(
    reminderId: number,
    patch: ReminderPatch,
    rowsToInsert: NewOutbox[],
  ): Promise<{ reminder: Reminder | null; enqueued: OutboxRow[] }> {
    const cached = await getDb();
    if (!cached) throw new Error("БД недоступна");
    return cached.db.transaction(async (tx) => {
      const exec: Executable = tx;
      const sets: SQL[] = [];
      if (patch.status !== undefined) sets.push(sql`status = ${patch.status}`);
      if (patch.misfire !== undefined) sets.push(sql`misfire = ${patch.misfire ? 1 : 0}`);
      if (patch.notifiedAt !== undefined) sets.push(sql`notified_at = ${patch.notifiedAt}`);
      if (patch.generation !== undefined) sets.push(sql`generation = ${patch.generation}`);
      if (patch.dueAt !== undefined) sets.push(sql`due_at = ${patch.dueAt}`);
      if (patch.text !== undefined) sets.push(sql`text = ${patch.text}`);
      if (patch.snoozeCount !== undefined) sets.push(sql`snooze_count = ${patch.snoozeCount}`);
      let updated: Row[] = [];
      if (sets.length) {
        updated = await rows(
          exec,
          sql`update reminders set ${sql.join(sets, sql`, `)} where id = ${reminderId} returning *`,
        );
      } else {
        updated = await rows(exec, sql`select * from reminders where id = ${reminderId}`);
      }
      const enqueued: OutboxRow[] = [];
      for (const row of rowsToInsert) {
        const payload = JSON.stringify({
          text: row.text,
          severity: row.severity,
          ...(row.reminderId ? { reminderId: row.reminderId } : {}),
        });
        try {
          const inserted = await rows(
            exec,
            sql`insert into outbox (channel, reminder_id, generation, dedup_key, payload, severity,
                                    status, attempts, next_attempt_at, created_at)
                 values (${row.channel}, ${row.reminderId}, ${row.generation}, ${row.dedupKey}, ${payload},
                         ${row.severity}, 'pending', 0, ${row.nextAttemptAt}, ${row.createdAt})
                 returning *`,
          );
          if (inserted.length) enqueued.push(mapOutbox(inserted[0]));
        } catch (err) {
          if (!isUniqueViolation(err)) throw err; // дедупликация — штатная ситуация
        }
      }
      return {
        reminder: updated.length ? mapReminder(updated[0]) : null,
        enqueued,
      };
    });
  }

  async appendAudit(row: NewAudit): Promise<AuditRow> {
    const res = await rows(
      this.db,
      sql`insert into audit_log (ts, actor, actor_id, action, target, args_redacted, result, detail, reminder_id)
          values (${row.ts}, ${row.actor}, ${row.actorId ?? null}, ${row.action}, ${row.target ?? null},
                  ${row.argsRedacted === undefined ? null : JSON.stringify(row.argsRedacted)},
                  ${row.result}, ${row.detail ?? null}, ${row.reminderId ?? null})
          returning *`,
    );
    return mapAudit(res[0]);
  }

  async listAudit(filter: AuditFilter = {}): Promise<AuditRow[]> {
    const where: SQL[] = [];
    if (filter.action) where.push(sql`action = ${filter.action}`);
    if (filter.actor) where.push(sql`actor = ${filter.actor}`);
    if (filter.reminderId !== undefined) where.push(sql`reminder_id = ${filter.reminderId}`);
    if (filter.search) {
      where.push(
        sql`(lower(action) like lower(${"%" + filter.search + "%"})
             or lower(coalesce(detail,'')) like lower(${"%" + filter.search + "%"})
             or lower(coalesce(args_redacted,'')) like lower(${"%" + filter.search + "%"}))`,
      );
    }
    const clause = where.length ? sql`where ${sql.join(where, sql` and `)}` : sql``;
    const res = await rows(
      this.db,
      sql`select * from audit_log ${clause} order by ts desc, id desc limit ${Math.min(filter.limit ?? 100, 500)}`,
    );
    return res.map(mapAudit);
  }

  async pruneAudit(beforeIso: string): Promise<number> {
    const res = await rows(this.db, sql`delete from audit_log where ts < ${beforeIso} returning id`);
    return res.length;
  }

  async countAudit(): Promise<number> {
    const res = await rows(this.db, sql`select count(*)::int as n from audit_log`);
    return Number(res[0]?.n ?? 0);
  }

  async appendEvent(row: { ts: string; kind: string; payload: unknown }): Promise<EventRow> {
    const res = await rows(
      this.db,
      sql`insert into events (ts, kind, payload) values (${row.ts}, ${row.kind}, ${JSON.stringify(row.payload ?? null)})
          returning *`,
    );
    const r = res[0];
    let payload: unknown = null;
    try {
      payload = JSON.parse(String(r.payload));
    } catch {
      payload = String(r.payload);
    }
    return { id: Number(r.id), ts: String(r.ts), kind: String(r.kind), payload };
  }

  async listEvents(limit = 50): Promise<EventRow[]> {
    const res = await rows(
      this.db,
      sql`select * from events order by ts desc, id desc limit ${Math.min(limit, 200)}`,
    );
    return res.map((r) => {
      let payload: unknown = null;
      try {
        payload = JSON.parse(String(r.payload));
      } catch {
        payload = String(r.payload);
      }
      return { id: Number(r.id), ts: String(r.ts), kind: String(r.kind), payload };
    });
  }

  async pruneEvents(beforeIso: string): Promise<number> {
    const res = await rows(this.db, sql`delete from events where ts < ${beforeIso} returning id`);
    return res.length;
  }

  async markProcessed(updateId: number, ts: string): Promise<boolean> {
    try {
      await this.db.execute(
        sql`insert into processed_messages (update_id, ts) values (${updateId}, ${ts})`,
      );
      return true;
    } catch (err) {
      if (isUniqueViolation(err)) return false;
      throw err;
    }
  }

  async pruneProcessed(beforeIso: string): Promise<number> {
    const res = await rows(this.db, sql`delete from processed_messages where ts < ${beforeIso} returning update_id`);
    return res.length;
  }
}

export function isUniqueViolation(err: unknown): boolean {
  const code = (err as { code?: string } | null)?.code;
  return code === "23505" || /duplicate key/i.test(err instanceof Error ? err.message : String(err));
}
