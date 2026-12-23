import { describe, expect, it } from "vitest";
import { RPC_CODES } from "@/lib/rpc";
import { makeHarness } from "./harness";

describe("snooze and the outbox", () => {
  it("drops the pending messages of the old generation and queues fresh ones for the new one", async () => {
    const h = makeHarness(); // политика по умолчанию: desktop включён, telegram выключен
    await h.store.migrate();
    const row = await h.reminders.add({ text: "созвон", in: "0s", actor: "user" });
    await h.reminders.reconcileDue(); // срабатывает сразу: уведомление встаёт в очередь
    const fired = await h.store.listOutbox({ status: "pending" });
    expect(fired.map((m) => [m.reminderId, m.generation, m.channel])).toEqual([[row.id, 0, "desktop"]]);

    const wakesBefore = h.wakes();
    const snoozed = await h.reminders.snooze(row.id, 10, "user");
    expect(h.wakes()).toBe(wakesBefore + 1); // будит отправителя сама отмена, а не что-то прежнее
    expect(snoozed).toMatchObject({ status: "pending", snoozeCount: 1, generation: 1, misfire: false, notifiedAt: null });
    expect(await h.store.listOutbox({ status: "pending" })).toEqual([]); // старая generation исчезает до отправки

    h.clock.advance(10 * 60_000);
    await h.reminders.reconcileDue();
    const fresh = await h.store.listOutbox({ status: "pending" });
    expect(fresh.map((m) => [m.reminderId, m.generation, m.channel])).toEqual([[row.id, 1, "desktop"]]);
    await h.outbox.processOnce();
    expect(h.desktop.sends).toHaveLength(1);
    expect(h.desktop.sends[0].payload.text).toBe("⏰ созвон");
  });

  it("keeps what was already sent as history", async () => {
    const h = makeHarness();
    await h.store.migrate();
    const row = await h.reminders.add({ text: "чай", in: "0s", actor: "user" });
    await h.reminders.reconcileDue();
    await h.outbox.processOnce(); // сообщение отправлено
    expect(await h.store.listOutbox({ status: "sent" })).toHaveLength(1);

    await h.reminders.snooze(row.id, 5, "user");
    expect(await h.store.listOutbox({ status: "sent" })).toHaveLength(1); // отправленные записи остаются
    expect(await h.store.outboxCounts()).toMatchObject({ pending: 0, sent: 1 });
  });

  it("after snooze the reminder fires again, and late it is a misfire of the new generation", async () => {
    const h = makeHarness();
    await h.store.migrate();
    const row = await h.reminders.add({ text: "позвонить", in: "0s", actor: "user" });
    await h.reminders.reconcileDue();
    await h.reminders.snooze(row.id, 5, "user");
    h.clock.advance(6 * 60_000 + 5_000); // больше 60 с запаса после момента, на который отложено
    const res = await h.reminders.reconcileDue();
    expect(res).toEqual({ fired: 1, misfired: 1 });
    const after = await h.store.getReminder(row.id);
    expect(after?.misfire).toBe(true);
    expect(after?.generation).toBe(1);
    await h.outbox.processOnce();
    expect(h.desktop.sends.at(-1)?.payload.text).toContain("⏰ Пропущено");
    expect(await h.store.listOutbox({ status: "pending" })).toEqual([]);
  });

  it("refuses a finished reminder and minutes out of range", async () => {
    const h = makeHarness();
    await h.store.migrate();
    const row = await h.reminders.add({ text: "чай", in: "5m", actor: "user" });
    await h.reminders.done(row.id, "user");
    await expect(h.reminders.snooze(row.id, 5, "user")).rejects.toMatchObject({ code: RPC_CODES.POLICY_DENIED });
    const second = await h.reminders.add({ text: "кофе", in: "5m", actor: "user" });
    await expect(h.reminders.snooze(second.id, 0, "user")).rejects.toMatchObject({ code: RPC_CODES.INVALID_PARAMS });
    await expect(h.reminders.snooze(second.id, 1441, "user")).rejects.toMatchObject({ code: RPC_CODES.INVALID_PARAMS });
    expect((await h.store.getReminder(second.id))?.generation).toBe(0);
  });
});
