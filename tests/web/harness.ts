import { EventBus } from "@/core/bus";
import { MemoryStore } from "@/core/memoryStore";
import { DEFAULT_POLICY, type PolicyConfig } from "@/core/policy";
import { AuditLogger, OutboxSender, ReminderService, type Clock } from "@/core/services";
import type { OutboxTransport } from "@/core/transports";
import type { ChannelName, OutboxRow } from "@/core/types";

/** A clock that moves only when a test says so (same idea as the selftest harness). */
export class FakeClock implements Clock {
  constructor(public t: number) {}

  now(): Date {
    return new Date(this.t);
  }

  advance(ms: number): void {
    this.t += ms;
  }
}

export class RecordingTransport implements OutboxTransport {
  readonly sends: OutboxRow[] = [];

  constructor(readonly name: ChannelName) {}

  async send(row: OutboxRow): Promise<void> {
    this.sends.push(row);
  }

  async check(): Promise<{ ok: boolean; detail: string }> {
    return { ok: true, detail: "scripted" };
  }
}

/** An isolated core on a memory store and a fixed clock: nothing here touches PostgreSQL or the network. */
export function makeHarness(policy: PolicyConfig = structuredClone(DEFAULT_POLICY)) {
  const store = new MemoryStore();
  const bus = new EventBus();
  const clock = new FakeClock(Date.UTC(2026, 11, 19, 9, 0, 0, 0));
  const audit = new AuditLogger(store, bus, clock);
  const desktop = new RecordingTransport("desktop");
  const telegram = new RecordingTransport("telegram");
  const transports = new Map<ChannelName, OutboxTransport>([
    ["desktop", desktop],
    ["telegram", telegram],
  ]);
  let wakes = 0;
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
    wakeOutbox: () => {
      wakes += 1;
    },
  });
  const outbox = new OutboxSender({ store, audit, bus, policy: () => policy, clock, transports });
  return { store, bus, clock, audit, desktop, telegram, outbox, reminders, policy, wakes: () => wakes };
}
