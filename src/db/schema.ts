import { pgTable, uuid, jsonb } from "drizzle-orm/pg-core";
export type Reminder = {
  id: number;
  text: string;
  due: string;
  status: "pending" | "notified" | "done" | "cancelled";
  snooze_count: number;
};
export type Entry = { event: string; reminder: number; occurred: string };
export type Workspace = { items: Reminder[]; events: Entry[] };
export const previews = pgTable("assistant_previews", {
  session: uuid().primaryKey(),
  data: jsonb().$type<Workspace>().notNull(),
});
