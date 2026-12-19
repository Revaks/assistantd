import type { OutboxRow, Severity } from "./types";

export interface EngineEvent {
  kind:
    | "reminder.added"
    | "reminder.fired"
    | "reminder.done"
    | "reminder.cancelled"
    | "reminder.snoozed"
    | "outbox.sent"
    | "outbox.retry"
    | "outbox.dead"
    | "notification"
    | "config.reloaded"
    | "config.error"
    | "housekeeping"
    | "tick"
    | "log";
  ts: string;
  payload: unknown;
}

export type Listener = (event: EngineEvent) => void;

/** Внутренняя шина событий + буфер последних уведомлений для подписчиков. */
export class EventBus {
  private listeners = new Map<number, Listener>();
  private nextKey = 1;
  readonly notifications: Array<{
    id: number;
    ts: string;
    text: string;
    severity: Severity;
    reminderId: number | null;
  }> = [];
  private notificationId = 0;

  subscribe(listener: Listener): () => void {
    const key = this.nextKey++;
    this.listeners.set(key, listener);
    return () => this.listeners.delete(key);
  }

  get subscriberCount(): number {
    return this.listeners.size;
  }

  publish(event: EngineEvent): void {
    for (const listener of this.listeners.values()) {
      try {
        listener(event);
      } catch {
        /* подписчик не должен ронять ядро */
      }
    }
  }

  pushNotification(row: OutboxRow, ts: string): void {
    this.notificationId += 1;
    this.notifications.push({
      id: this.notificationId,
      ts,
      text: row.payload.text,
      severity: row.payload.severity,
      reminderId: row.reminderId,
    });
    if (this.notifications.length > 50) this.notifications.splice(0, this.notifications.length - 50);
  }

  takeNotificationsAfter(id: number): typeof this.notifications {
    return this.notifications.filter((n) => n.id > id);
  }
}
