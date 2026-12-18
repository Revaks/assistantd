"use server";
import { cookies } from "next/headers";
import { createConnection } from "node:net";
import { randomUUID, timingSafeEqual } from "node:crypto";
import { eq } from "drizzle-orm";
import { db } from "@/db";
import { previews, type Workspace, type Reminder } from "@/db/schema";

type Task = {
  method: "list" | "add" | "done" | "cancel" | "snooze";
  id?: number;
  text?: string;
  at?: string;
  minutes?: number;
};
function rpc<T>(path: string, method: string, params: object = {}): Promise<T> {
  return new Promise((resolve, reject) => {
    const socket = createConnection(path, () =>
      socket.write(
        JSON.stringify({ jsonrpc: "2.0", id: 1, method, params }) + "\n",
      ),
    );
    let data = "";
    socket
      .setEncoding("utf8")
      .setTimeout(5000, () => socket.destroy(new Error("Timeout")));
    socket
      .on("error", reject)
      .on("close", () => reject(new Error("Closed")))
      .on("data", (chunk) => {
        data += chunk;
        if (!data.includes("\n")) return;
        socket.destroy();
        try {
          const response = JSON.parse(data);
          if (response.error) reject(new Error("RPC"));
          else resolve(response.result);
        } catch (e) {
          reject(e);
        }
      });
  });
}
function examples(): Workspace {
  const items: Reminder[] = [
    "Сделать перерыв на кофе",
    "Созвон с командой",
    "Забрать заказ",
    "Тренировка в зале",
    "Почитать книгу",
  ].map((text, i) => ({
    id: i + 1,
    text,
    status: "pending",
    due: new Date(
      Math.ceil(Date.now() / 60000) * 60000 +
        [15, 60, 155, 245, 1440][i] * 60000,
    ).toISOString(),
    snooze_count: 0,
  }));
  return {
    items,
    events: items
      .map((item) => ({
        event: "add",
        reminder: item.id,
        occurred: new Date().toISOString(),
      }))
      .reverse(),
  };
}
export async function sync(
  task: Task,
  token: string,
): Promise<{ data?: Workspace; error?: string; local: boolean }> {
  const path = process.env.ASSISTANTD_SOCKET;
  const local = !!path;
  try {
    const { method, id, minutes, at } = task;
    const text = task.text?.trim();
    if (!["list", "add", "done", "snooze", "cancel"].includes(method))
      throw Error();
    if (
      method === "add" &&
      (!text ||
        text.length > 500 ||
        text.includes("\0") ||
        !at ||
        !(Date.parse(at) > Date.now()))
    )
      return { error: "Укажите текст и время в будущем", local };
    if (method === "snooze" && ![5, 10, 15, 30, 60, 1440].includes(minutes!))
      throw Error();
    if (!["list", "add"].includes(method) && !Number.isSafeInteger(id))
      throw Error();
    if (path) {
      const secret = process.env.ASSISTANTD_WEB_TOKEN;
      if (
        !secret ||
        secret.length < 32 ||
        Buffer.byteLength(secret) !== Buffer.byteLength(token) ||
        !timingSafeEqual(Buffer.from(secret), Buffer.from(token))
      )
        return { local, error: "Введите токен доступа" };
      if (method !== "list")
        await rpc(
          path,
          method,
          method === "add"
            ? { text, at }
            : { id, after: minutes ? `${minutes}m` : undefined },
        );
      return {
        local,
        data: {
          items: await rpc(path, "list"),
          events: await rpc(path, "audit"),
        },
      };
    }
    const jar = await cookies();
    const session = jar.get("assistant-preview")?.value || randomUUID();
    if (!jar.has("assistant-preview"))
      jar.set("assistant-preview", session, {
        httpOnly: true,
        sameSite: "lax",
        maxAge: 31536000,
      });
    const data = await db.transaction(async (tx) => {
      const condition = eq(previews.session, session);
      let [row] = await tx
        .select()
        .from(previews)
        .where(condition)
        .for("update");
      if (!row) {
        [row] = await tx
          .insert(previews)
          .values({ session, data: examples() })
          .returning();
      }
      const { items, events } = row.data;
      const record = (event: string, reminder: number) =>
        events.unshift({ event, reminder, occurred: new Date().toISOString() });
      const count = events.length;
      for (const item of items)
        if (item.status === "pending" && Date.parse(item.due) <= Date.now()) {
          item.status = "notified";
          record("notified", item.id);
        }
      if (method === "add") {
        const next = (items.at(-1)?.id ?? 0) + 1;
        items.push({
          text: text!,
          id: next,
          due: new Date(at!).toISOString(),
          status: "pending",
          snooze_count: 0,
        });
        record(method, next);
      } else if (method !== "list") {
        const item = items.find((i) => i.id === id);
        if (!item || !["pending", "notified"].includes(item.status))
          throw Error();
        if (method === "snooze") {
          item.status = "pending";
          item.due = new Date(Date.now() + minutes! * 60000).toISOString();
          item.snooze_count++;
        } else item.status = method === "done" ? "done" : "cancelled";
        record(method, item.id);
      }
      if (events.length !== count) {
        events.splice(100);
        await tx.update(previews).set({ data: row.data }).where(condition);
      }
      return row.data;
    });
    return { local, data };
  } catch {
    return {
      local,
      error:
        "Не удалось обновить данные. Проверьте подключение и повторите попытку.",
    };
  }
}
