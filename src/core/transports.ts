import type { EventBus } from "./bus";
import type { ChannelName, OutboxRow } from "./types";

/** Транспортная ошибка: permanent → dead сразу, иначе retry с backoff (спека §10.4). */
export class TransportError extends Error {
  readonly permanent: boolean;
  readonly retryAfterMs: number | null;

  constructor(message: string, permanent = false, retryAfterMs: number | null = null) {
    super(message);
    this.name = "TransportError";
    this.permanent = permanent;
    this.retryAfterMs = retryAfterMs;
  }
}

export interface OutboxTransport {
  readonly name: ChannelName;
  send(row: OutboxRow): Promise<void>;
  check(): Promise<{ ok: boolean; detail: string }>;
}

export interface DesktopSettings {
  enabled: () => boolean;
  fault: () => boolean;
  bus: EventBus;
}

/**
 * Desktop-канал. В Python-демоне это `notify-send` (одна попытка).
 * В веб-стенде доставка идёт в открытые вкладки через SSE; если вкладка
 * закрыта, уведомление остаётся в кольцевом буфере и показывается при
 * следующем подключении — доставка не считается потерянной.
 */
export class DesktopChannel implements OutboxTransport {
  readonly name = "desktop" as const;

  constructor(private readonly settings: DesktopSettings) {}

  async send(row: OutboxRow): Promise<void> {
    if (!this.settings.enabled()) throw new TransportError("канал desktop выключен в policy", true);
    if (this.settings.fault()) {
      throw new TransportError("notify-send недоступен (инъекция сбоя)", false);
    }
    const ts = new Date().toISOString();
    this.settings.bus.pushNotification(row, ts);
    this.settings.bus.publish({
      kind: "notification",
      ts,
      payload: { text: row.payload.text, severity: row.payload.severity, reminderId: row.reminderId },
    });
  }

  async check(): Promise<{ ok: boolean; detail: string }> {
    if (!this.settings.enabled()) return { ok: true, detail: "disabled" };
    return {
      ok: true,
      detail: `подписчиков SSE: ${this.settings.bus.subscriberCount}, в буфере: ${this.settings.bus.notifications.length}`,
    };
  }
}

export interface TelegramSettings {
  /** Токен живёт только на сервере (env), в БД/аудит/логи не попадает. */
  token: () => string | null;
  allowedUserIds: () => number[];
  enabled: () => boolean;
  fault: () => boolean;
  fetchImpl?: typeof fetch;
}

const TELEGRAM_API_TIMEOUT_MS = 8_000;

export class TelegramChannel implements OutboxTransport {
  readonly name = "telegram" as const;

  constructor(private readonly settings: TelegramSettings) {}

  private get chatId(): number | null {
    const ids = this.settings.allowedUserIds();
    return ids.length ? ids[0] : null;
  }

  async send(row: OutboxRow): Promise<void> {
    if (!this.settings.enabled()) throw new TransportError("канал telegram выключен в policy", true);
    const token = this.settings.token();
    if (!token) {
      throw new TransportError("sekret TELEGRAM_BOT_TOKEN не задан — канал недоступен", true);
    }
    const chatId = this.chatId;
    if (chatId === null) throw new TransportError("telegram.allowed_user_ids пуст", true);
    if (this.settings.fault()) throw new TransportError("Telegram API недоступен (инъекция сбоя)", false);

    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), TELEGRAM_API_TIMEOUT_MS);
    const doFetch = this.settings.fetchImpl ?? fetch;
    let response: Response;
    try {
      response = await doFetch(`https://api.telegram.org/bot${token}/sendMessage`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ chat_id: chatId, text: row.payload.text, disable_web_page_preview: true }),
        signal: controller.signal,
      });
    } catch (err) {
      throw new TransportError(
        `telegram: сетевая ошибка (${err instanceof Error ? err.name : "unknown"})`,
        false,
      );
    } finally {
      clearTimeout(timer);
    }

    if (response.ok) return;

    const body = await response.text().catch(() => "");
    let description = "";
    let retryAfter: number | null = null;
    try {
      const parsed = JSON.parse(body) as {
        description?: string;
        parameters?: { retry_after?: number };
      };
      description = parsed.description ?? "";
      retryAfter = parsed.parameters?.retry_after ?? null;
    } catch {
      description = body.slice(0, 160);
    }

    if (response.status === 429) {
      throw new TransportError(
        "telegram: 429 слишком много запросов",
        false,
        retryAfter !== null ? Math.max(1, retryAfter) * 1000 : null,
      );
    }
    if (response.status >= 500) {
      throw new TransportError(`telegram: 5xx (${response.status}) ${description}`.trim(), false);
    }
    if (response.status === 400 || response.status === 401 || response.status === 403) {
      throw new TransportError(
        `telegram: отказ ${response.status} ${description || "без описания"}`.trim(),
        true,
      );
    }
    throw new TransportError(`telegram: HTTP ${response.status}`, false);
  }

  async check(): Promise<{ ok: boolean; detail: string }> {
    if (!this.settings.enabled()) return { ok: true, detail: "disabled" };
    const token = this.settings.token();
      if (!token) return { ok: false, detail: "нет токена: файл secrets/telegram_token или TELEGRAM_BOT_TOKEN" };
    const doFetch = this.settings.fetchImpl ?? fetch;
    try {
      const res = await doFetch(`https://api.telegram.org/bot${token}/getMe`, { method: "GET" });
      const data = (await res.json().catch(() => null)) as
        | { ok?: boolean; result?: { username?: string } }
        | null;
      if (res.ok && data?.ok) return { ok: true, detail: `@${data.result?.username ?? "?"}` };
      return { ok: false, detail: `getMe: HTTP ${res.status}` };
    } catch (err) {
      return { ok: false, detail: `getMe: ${err instanceof Error ? err.name : "network error"}` };
    }
  }
}
