import { RpcDispatcher, RPC_CODES, RpcError, redactArgs, redactText, type RpcContext } from "@/lib/rpc";
import {
  formatUtc,
  parseDuration,
  parseReminderDue,
  parseUtc,
  TimeError,
} from "@/lib/timeutil";
import { EventBus } from "./bus";
import { MemoryStore } from "./memoryStore";
import {
  DEFAULT_POLICY,
  ipInCidr,
  isCidr,
  validatePolicy,
  type PolicyConfig,
} from "./policy";
import { AuditLogger, OutboxSender, ReminderService, Housekeeping, type Clock } from "./services";
import { TransportError, type OutboxTransport } from "./transports";
import { renewLeaseInStore } from "./lease";
import { EXPECTED_TABLES, type ChannelName, type OutboxRow } from "./types";

export interface SelftestCase {
  name: string;
  group: string;
  ok: boolean;
  detail: string;
  ms: number;
}

export interface SelftestResult {
  total: number;
  passed: number;
  failed: number;
  duration_ms: number;
  started_at: string;
  cases: SelftestCase[];
}

class FakeClock implements Clock {
  constructor(public t: number) {}
  now(): Date {
    return new Date(this.t);
  }
  advance(ms: number): void {
    this.t += ms;
  }
}

type Behavior = "ok" | "retry" | "permanent" | "429";

class ScriptedTransport implements OutboxTransport {
  readonly sends: OutboxRow[] = [];
  queue: Behavior[] = [];
  defaultBehavior: Behavior;

  constructor(readonly name: ChannelName, defaultBehavior: Behavior = "ok") {
    this.defaultBehavior = defaultBehavior;
  }

  next(behavior: Behavior): void {
    this.queue.push(behavior);
  }

  async send(row: OutboxRow): Promise<void> {
    this.sends.push(row);
    const behavior = this.queue.shift() ?? this.defaultBehavior;
    if (behavior === "retry") throw new TransportError("канал недоступен (тест)", false);
    if (behavior === "permanent") throw new TransportError("403 Forbidden (тест)", true);
    if (behavior === "429") throw new TransportError("429 (тест)", false, 42_000);
  }

  async check(): Promise<{ ok: boolean; detail: string }> {
    return { ok: true, detail: "scripted" };
  }
}

function assert(condition: boolean, message: string): void {
  if (!condition) throw new Error(message);
}

function assertEqual<T>(actual: T, expected: T, message: string): void {
  if (actual !== expected) throw new Error(`${message}: ожидалось ${String(expected)}, получено ${String(actual)}`);
}

async function assertRejects(fn: () => unknown, predicate: (err: unknown) => boolean, message: string): Promise<void> {
  try {
    await fn();
  } catch (err) {
    if (!predicate(err)) throw new Error(`${message}: ошибка не та (${(err as Error).message})`);
    return;
  }
  throw new Error(`${message}: ошибка не выброшена`);
}

function makeHarness(policy: PolicyConfig = structuredClone(DEFAULT_POLICY)) {
  const store = new MemoryStore();
  const bus = new EventBus();
  const clock = new FakeClock(Date.UTC(2026, 11, 19, 9, 0, 0, 0));
  const audit = new AuditLogger(store, bus, clock);
  const desktop = new ScriptedTransport("desktop");
  const telegram = new ScriptedTransport("telegram");
  const transports = new Map<ChannelName, OutboxTransport>([
    ["desktop", desktop],
    ["telegram", telegram],
  ]);
  const reminders = new ReminderService({
    store,
    audit,
    bus,
    policy: () => policy,
    clock,
    enabledChannels: () =>
      [policy.desktop.enabled && "desktop", policy.telegram.enabled && "telegram"].filter(
        (c): c is ChannelName => Boolean(c),
      ),
    wakeOutbox: () => undefined,
  });
  const outbox = new OutboxSender({ store, audit, bus, policy: () => policy, clock, transports });
  const housekeeping = new Housekeeping({ store, policy: () => policy, clock, bus });
  return { store, bus, clock, audit, desktop, telegram, outbox, reminders, housekeeping, policy };
}

const INPROC: RpcContext = { transport: "inproc", actor: "selftest", actorId: null, remote: false };

/**
 * Встроенная проверка ядра (фикс P1-13): прогоняется прямо в панели, без
 * внешнего тест-раннера. Каждый кейс — изолированный harness на фиксированных часах.
 */
export interface SelftestCaseDef {
  group: string;
  name: string;
  run: () => string | void | Promise<string | void>;
}

/** The 22 cases of the built-in check, one entry each: the panel runs them and `npm test` runs them as tests. */
export const SELFTEST_CASES: SelftestCaseDef[] = [];

function define(group: string, name: string, fn: SelftestCaseDef["run"]): void {
  SELFTEST_CASES.push({ group, name, run: fn });
}

  /* ---------- timeutil ---------- */

  define("timeutil", "durations: 0s и корректные единицы", () => {
    assertEqual(parseDuration("0s"), 0, "0s");
    assertEqual(parseDuration("45m"), 45 * 60_000, "45m");
    assertEqual(parseDuration("2h"), 2 * 3_600_000, "2h");
    assertEqual(parseDuration("7d"), 7 * 86_400_000, "7d");
    return "s|m|h|d приняты";
  });

  define("timeutil", "durations: мусор отклоняется", () => {
    for (const bad of ["30", "1.5h", "-5m", "5x", "", "1w"]) {
      let threw = false;
      try {
        parseDuration(bad);
      } catch (err) {
        threw = err instanceof TimeError;
      }
      assert(threw, `«${bad}» должен отклоняться`);
    }
    return "6 вариантов отклонены";
  });

  define("timeutil", "ISO 8601 offset и миллисекунды", () => {
    const parsed = parseUtc("2026-12-19T12:00:00.123+03:00");
    assertEqual(formatUtc(parsed), "2026-12-19T09:00:00.123Z", "roundtrip");
    return "2026-12-19T09:00:00.123Z";
  });

  define("timeutil", "ровно одно из at/in (P1-10: единое правило)", async () => {
    const now = new Date(Date.UTC(2026, 11, 19, 9, 0, 0));
    assertEqual(parseReminderDue({ in: "30m", now }).getTime(), now.getTime() + 30 * 60_000, "in=30m");
    await assertRejects(
      () => parseReminderDue({ at: "2026-12-19T10:00:00Z", in: "30m", now }),
      (e) => e instanceof TimeError,
      "оба поля",
    );
    await assertRejects(() => parseReminderDue({ now }), (e) => e instanceof TimeError, "ни одного поля");
    await assertRejects(
      () => parseReminderDue({ at: "2026-12-19T08:00:00Z", now }),
      (e) => e instanceof TimeError && /прошлом/.test(e.message),
      "at в прошлом",
    );
    return "прошедший at отклонён, in=0s разрешён";
  });

  /* ---------- напоминания ---------- */

  define("reminders", "валидация текста: пустой и лимит 4096", async () => {
    const h = makeHarness();
    await h.store.migrate();
    await assertRejects(
      () => h.reminders.add({ text: "   ", in: "5m", actor: "selftest" }),
      (e) => e instanceof RpcError && e.code === RPC_CODES.INVALID_PARAMS,
      "пустой текст",
    );
    await assertRejects(
      () => h.reminders.add({ text: "a".repeat(4097), in: "5m", actor: "selftest" }),
      (e) => e instanceof RpcError && e.code === RPC_CODES.INVALID_PARAMS,
      "текст 4097",
    );
    const ok = await h.reminders.add({ text: "b".repeat(4096), in: "0s", actor: "selftest" });
    assertEqual(ok.text.length, 4096, "4096 принят");
    return "лимит из policy = 4096";
  });

  define("reminders", "reconcile помечает misfire и «Пропущено»", async () => {
    const h = makeHarness();
    await h.store.migrate();
    const row = await h.reminders.add({ text: "выключить плиту", in: "10s", actor: "selftest" });
    h.clock.advance(130_000);
    const res = await h.reminders.reconcileDue();
    assertEqual(res.fired, 1, "fired");
    assertEqual(res.misfired, 1, "misfired");
    await h.outbox.processOnce();
    const after = await h.store.getReminder(row.id);
    assertEqual(after?.status, "notified", "status");
    assertEqual(after?.misfire, true, "misfire");
    assert(h.desktop.sends[0].payload.text.startsWith("⏰ Пропущено"), "текст с пометкой");
    assertEqual(h.desktop.sends[0].payload.severity, "warning", "severity");
    return `просрочка ${formatUtc(new Date(row.dueAt))} → warning`;
  });

  define("reminders", "snooze: pending, счётчик, generation+1, сброс misfire", async () => {
    const h = makeHarness();
    await h.store.migrate();
    const row = await h.reminders.add({ text: "созвон", in: "0s", actor: "selftest" });
    h.clock.advance(70_000);
    await h.reminders.reconcileDue();
    const snoozed = await h.reminders.snooze(row.id, 15, "user");
    assertEqual(snoozed.status, "pending", "status → pending");
    assertEqual(snoozed.snoozeCount, 1, "snooze_count");
    assertEqual(snoozed.generation, 1, "generation");
    assertEqual(snoozed.misfire, false, "misfire сброшен");
    assertEqual(snoozed.notifiedAt, null, "notified_at сброшен");
    const stale = (await h.store.listOutbox({ status: "pending" })).filter((o) => o.reminderId === row.id);
    assertEqual(stale.length, 0, "pending outbox старой generation удалён");
    return "generation=1 после snooze, старый outbox очищен";
  });

  define("reminders", "done/cancel:Transition и статусы", async () => {
    const h = makeHarness();
    await h.store.migrate();
    const row = await h.reminders.add({ text: "чай", in: "5m", actor: "selftest" });
    await h.reminders.done(row.id, "user");
    assertEqual((await h.store.getReminder(row.id))?.status, "done", "done");
    await assertRejects(
      () => h.reminders.snooze(row.id, 5, "user"),
      (e) => e instanceof RpcError && e.code === RPC_CODES.POLICY_DENIED,
      "snooze после done",
    );
    await assertRejects(
      () => h.reminders.done(9999, "user"),
      (e) => e instanceof RpcError && e.code === RPC_CODES.NOT_FOUND,
      "нет такого id",
    );
    const second = await h.reminders.add({ text: "кофе", in: "5m", actor: "selftest" });
    await h.reminders.cancel(second.id, "user");
    assertEqual((await h.store.getReminder(second.id))?.status, "cancelled", "cancelled");
    return "запрещённые переходы → -32002, отсутствующий id → -32001";
  });

  /* ---------- outbox ---------- */

  define("outbox", "дедупликация по (reminder, generation, channel)", async () => {
    const h = makeHarness();
    await h.store.migrate();
    h.policy.telegram.enabled = true;
    const row = await h.reminders.add({ text: "повтор", in: "0s", actor: "selftest" });
    await h.reminders.reconcileDue();
    const again = await h.reminders.reconcileDue();
    assertEqual(again.fired, 0, "второго fire нет");
    const fetched = await h.store.getReminder(row.id);
    const res = await h.reminders.fire(fetched!, h.clock.now());
    assertEqual(res.queued, 0, "повторный fire не плодит дубль");
    const list = await h.store.listOutbox({ status: "all" });
    assertEqual(list.length, 2, "по одной строке на канал");
    return "2 строки (desktop+telegram), дублей нет";
  });

  define("outbox", "backoff 5s→1ч и максимум 10 попыток", async () => {
    const h = makeHarness();
    await h.store.migrate();
    h.policy.telegram.enabled = false;
    h.desktop.defaultBehavior = "retry";
    const row = await h.reminders.add({ text: "шторм", in: "0s", actor: "selftest" });
    await h.reminders.reconcileDue();
    const [queued] = (await h.store.listOutbox({ status: "pending" })).filter(
      (o) => o.reminderId === row.id && o.channel === "desktop",
    );
    assert(Boolean(queued), "строка в очереди");
    const delays: number[] = [];
    let current = queued;
    for (let i = 0; i < 12; i += 1) {
      h.clock.advance(2 * 3_600_000);
      await h.outbox.processOnce();
      const updated = (await h.store.getOutbox(current.id))!;
      if (updated.status === "dead") {
        assertEqual(updated.attempts, 10, "dead после 10 попыток");
        break;
      }
      delays.push(new Date(updated.nextAttemptAt).getTime() - h.clock.now().getTime());
      current = updated;
    }
    assertEqual(delays[0], 5_000, "первая пауза (5s * 2^0)");
    assertEqual(delays[1], 10_000, "вторая пауза (5s * 2^1)");
    assert(delays[delays.length - 1] <= 3_600_000, "пауза не больше часа");
    return `backoff: ${delays.slice(0, 4).map((d) => `${d / 1000}s`).join(", ")} → dead`;
  });

  define("outbox", "429 retry_after соблюдается", async () => {
    const h = makeHarness();
    await h.store.migrate();
    h.policy.telegram.enabled = false;
    h.desktop.next("429");
    await h.reminders.add({ text: "лимит частоты", in: "0s", actor: "selftest" });
    await h.reminders.reconcileDue();
    const queued = (await h.store.listOutbox({ status: "pending" }))[0];
    h.desktop.next("ok");
    await h.outbox.processOnce();
    const updated = (await h.store.getOutbox(queued.id))!;
    assertEqual(updated.status, "pending", "осталась в pending");
    const wait = new Date(updated.nextAttemptAt).getTime() - h.clock.now().getTime();
    assertEqual(wait, 42_000, "retry_after 42s");
    return "учтён parameters.retry_after";
  });

  define("outbox", "permanent-ошибка → dead без ретраев", async () => {
    const h = makeHarness();
    await h.store.migrate();
    h.policy.telegram.enabled = false;
    h.desktop.next("permanent");
    await h.reminders.add({ text: "заблокирован", in: "0s", actor: "selftest" });
    await h.reminders.reconcileDue();
    await h.outbox.processOnce();
    const row = (await h.store.listOutbox({ status: "all" }))[0];
    assertEqual(row.status, "dead", "dead");
    assertEqual(row.attempts, 1, "одна попытка");
    return "403 → dead сразу";
  });

  define("outbox", "dead-строки не удаляются housekeeping", async () => {
    const h = makeHarness();
    await h.store.migrate();
    const nowIso = formatUtc(h.clock.now());
    await h.store.enqueueOutbox({
      channel: "desktop",
      reminderId: null,
      generation: null,
      dedupKey: "dead-1",
      text: "мёртвое",
      severity: "critical",
      nextAttemptAt: nowIso,
      createdAt: nowIso,
    });
    const sentOld = await h.store.enqueueOutbox({
      channel: "desktop",
      reminderId: null,
      generation: null,
      dedupKey: "sent-1",
      text: "доставлено давно",
      severity: "info",
      nextAttemptAt: nowIso,
      createdAt: nowIso,
    });
    await h.store.updateOutbox(sentOld.row.id, {
      status: "sent",
      sentAt: formatUtc(new Date(h.clock.now().getTime() - 30 * 86_400_000)),
    });
    const dead = (await h.store.listOutbox({ status: "all" })).find((o) => o.dedupKey === "dead-1")!;
    await h.store.updateOutbox(dead.id, { status: "dead", lastError: "upstream" });
    await h.store.appendAudit({ ts: formatUtc(new Date(h.clock.now().getTime() - 400 * 86_400_000)), actor: "selftest", action: "ancient", result: "ok" });
    await h.store.appendAudit({ ts: nowIso, actor: "selftest", action: "recent", result: "ok" });

    const res = await h.housekeeping.runOnce();
    assertEqual(res.outbox_sent, 1, "sent удалён");
    assertEqual(res.audit, 1, "старый аудит удалён");
    const left = await h.store.listOutbox({ status: "all" });
    assert(left.some((o) => o.status === "dead"), "dead остался");
    return `events=${res.events} audit=${res.audit} outbox_sent=${res.outbox_sent}`;
  });

  /* ---------- JSON-RPC ---------- */

  define("rpc", "коды ошибок: -32700/-32600/-32601/-32602", async () => {
    const h = makeHarness();
    await h.store.migrate();
    const d = new RpcDispatcher();
    d.register("reminders.add", (p) => h.reminders.add({ text: p.text, in: p.in as string, actor: "rpc" }));
    const badJson = await d.handleRaw("{not json", INPROC);
    assert((badJson as { error: { code: number } }).error.code === RPC_CODES.PARSE_ERROR, "parse");
    const badEnvelope = await d.handleRaw(JSON.stringify({ jsonrpc: "1.0", id: 1, method: "reminders.add" }), INPROC);
    assert((badEnvelope as { error: { code: number } }).error.code === RPC_CODES.INVALID_REQUEST, "invalid request");
    const unknown = await d.handleRaw(JSON.stringify({ jsonrpc: "2.0", id: 2, method: "reminders.frobnicate" }), INPROC);
    assert((unknown as { error: { code: number } }).error.code === RPC_CODES.METHOD_NOT_FOUND, "method not found");
    const badParams = await d.handleRaw(JSON.stringify({ jsonrpc: "2.0", id: 3, method: "reminders.add", params: {} }), INPROC);
    assert((badParams as { error: { code: number } }).error.code === RPC_CODES.INVALID_PARAMS, "invalid params");
    return "-32700, -32600, -32601, -32602 разведены";
  });

  define("rpc", "уведомление (без id) не получает ответа", async () => {
    const d = new RpcDispatcher();
    d.register("system.ping", () => "pong");
    const res = await d.handleRaw(JSON.stringify({ jsonrpc: "2.0", method: "system.ping" }), INPROC);
    assertEqual(res, null, "ответ уведомления");
    return "null для notification";
  });

  define("rpc", "пакетные вызовы и отказ на вложенные массивы", async () => {
    const d = new RpcDispatcher();
    d.register("system.ping", () => "pong");
    const batch = await d.handleRaw(
      JSON.stringify([
        { jsonrpc: "2.0", id: 1, method: "system.ping" },
        { jsonrpc: "2.0", id: 2, method: "nope" },
      ]),
      INPROC,
    );
    assert(Array.isArray(batch) && batch.length === 2, "2 ответа");
    const nested = (await d.handleRaw(JSON.stringify([[1]]), INPROC)) as
      | Array<{ error?: { code: number } }>
      | null;
    assert(Array.isArray(nested) && nested.length === 1, "ответ на вложенный массив — batch из одного элемента");
    assert(
      nested?.[0]?.error?.code === RPC_CODES.INVALID_REQUEST,
      "вложенный массив отклонён как INVALID_REQUEST",
    );
    return "batch ok, nested rejected";
  });

  /* ---------- аудит и секреты ---------- */

  define("audit", "редактирование секретов в args и detail", async () => {
    const h = makeHarness();
    await h.store.migrate();
    const token = "123456789:AA-secret-token-value-abcdefghij";
    await h.audit.write({
      actor: "user",
      action: "rpc.reminders.add",
      result: "ok",
      args: { token, api_key: "kek", text: "обычный текст", nested: { password: "p", keep: 1 } },
      detail: `auth: Bearer ${"Z".repeat(40)}`,
    });
    const [row] = await h.store.listAudit({ limit: 1 });
    const json = JSON.stringify({ args: row.argsRedacted, detail: row.detail });
    assert(!json.includes("kek"), "api_key значение не утекло");
    assert(!json.includes(token), "токен не утекл");
    assert(!json.includes("Z".repeat(40)), "bearer не утёк");
    const args = row.argsRedacted as { nested: { keep: number } };
    assertEqual(args.nested.keep, 1, "не секрет сохранён");
    const longSecret = `${"x".repeat(500)} Bearer ${"Q".repeat(40)}`;
    assert(!redactText(longSecret).includes("Q".repeat(40)), "длинная строка тоже редактируется");
    return redactArgs({ token: "[redacted]" }) ? "секреты заменены, полезное сохранено" : "ok";
  });

  /* ---------- policy ---------- */

  define("policy", "extra=forbid и связанные проверки", () => {
    const unknown = validatePolicy({ desktop: { enabled: true, bogus: 1 } });
    assert(unknown.errors.some((e) => e.includes("bogus")), "неизвестное поле отклонено");
    const tg = validatePolicy({ telegram: { enabled: true, allowed_user_ids: [] } });
    assert(tg.errors.some((e) => e.includes("allowed_user_ids")), "telegram без allowlist");
    const cidr = validatePolicy({ network: { http: { enabled: true, allowed_cidrs: ["10.0.0.0/8x"] } } });
    assert(cidr.errors.some((e) => e.includes("allowed_cidrs")), "битый CIDR");
    const backoff = validatePolicy({ outbox: { backoff_start_seconds: 60, backoff_max_seconds: 10 } });
    assert(backoff.errors.length > 0, "backoff max < start");
    const ok = validatePolicy({ desktop: { enabled: false }, retention: { audit_days: 30 } });
    assert(ok.errors.length === 0, `валидный конфиг отклонён: ${ok.errors.join(", ")}`);
    assertEqual(ok.policy.desktop.enabled, false, "значения применены");
    assertEqual(ok.policy.retention.events_days, 30, "остальные поля по умолчанию");
    const wd = validatePolicy({ watchdog_interval_seconds: 30 });
    assertEqual(wd.errors.length, 0, `watchdog-конфиг отклонён: ${wd.errors.join(", ")}`);
    assertEqual(wd.policy.watchdog_interval_seconds, 30, "watchdog_interval_seconds из policy");
    return "4 негативных кейса + позитивный + watchdog";
  });

  define("policy", "CIDR-матчинг для HTTP API", () => {
    assert(ipInCidr("100.64.1.2", "100.64.0.0/10"), "tailnet");
    assert(!ipInCidr("8.8.8.8", "100.64.0.0/10"), "публичный адрес вне tailnet");
    assert(ipInCidr("127.0.0.1", "127.0.0.1/32"), "loopback");
    assert(ipInCidr("::1", "::1/128"), "ipv6 loopback");
    assert(isCidr("192.168.0.0/16"), "валиден");
    assert(!isCidr("192.168.0.0/33"), "префикс вне диапазона");
    return "IPv4/IPv6";
  });

  /* ---------- схема ---------- */

  define("store", "полная схема §6.2 доступна", async () => {
    const h = makeHarness();
    await h.store.migrate();
    const tables = await h.store.listTables();
    const missing = EXPECTED_TABLES.filter((t) => !tables.includes(t));
    assertEqual(missing.length, 0, `нет таблиц: ${missing.join(",")}`);
    assertEqual(await h.store.schemaVersion(), 2, "версия схемы");
    return `${tables.length} таблиц, v2`;
  });

  define("store", "lease гарантирует одного писателя", async () => {
    const h = makeHarness();
    await h.store.migrate();
    const t0 = h.clock.now().getTime();
    const first = await renewLeaseInStore(h.store, "worker-a", t0);
    assert(first.held, "первый воркер получил lease");
    const second = await renewLeaseInStore(h.store, "worker-b", t0 + 1_000);
    assert(!second.held, "второй воркер не пишет при живом lease");
    assertEqual(second.staleByMs, 14_000, "оставшийся TTL lease");
    const afterTtl = await renewLeaseInStore(h.store, "worker-b", t0 + 16_000);
    assert(afterTtl.held, "после истечения TTL lease переходит второму");
    const raw = await h.store.metaGet("worker_lease");
    const holder = JSON.parse(raw!) as { id: string; ts: number };
    assertEqual(holder.id, "worker-b", "lease переписан новому владельцу");
    return "один писатель, TTL 15с";
  });

  define("rpc", "reminders.list фильтры и лимит", async () => {
    const h = makeHarness();
    await h.store.migrate();
    for (const text of ["альфа", "бета", "гамма"]) await h.reminders.add({ text, in: "1h", actor: "user" });
    await h.store.insertReminder({
      text: "древнее",
      dueAt: formatUtc(new Date(h.clock.now().getTime() - 86_400_000)),
      createdAt: formatUtc(new Date(h.clock.now().getTime() - 86_400_000)),
      createdBy: "user",
    });
    const pending = await h.reminders.list({ status: "pending", limit: 2 });
    assertEqual(pending.length, 2, "limit");
    assertEqual(pending[0].text, "древнее", "сортировка по due_at");
    const search = await h.reminders.list({ search: "бета" });
    assertEqual(search.length, 1, "search");
    return "фильтр по статусу, поиск, сортировка";
  });

export async function runSelftests(): Promise<SelftestResult> {
  const started = new Date();
  const cases: SelftestCase[] = [];
  for (const def of SELFTEST_CASES) {
    const t0 = Date.now();
    try {
      const detail = await def.run();
      cases.push({ group: def.group, name: def.name, ok: true, detail: detail ?? "ok", ms: Date.now() - t0 });
    } catch (err) {
      cases.push({
        group: def.group,
        name: def.name,
        ok: false,
        detail: err instanceof Error ? err.message : String(err),
        ms: Date.now() - t0,
      });
    }
  }
  const durationMs = Date.now() - started.getTime();
  const passed = cases.filter((c) => c.ok).length;
  return {
    total: cases.length,
    passed,
    failed: cases.length - passed,
    duration_ms: durationMs,
    started_at: formatUtc(started),
    cases,
  };
}
