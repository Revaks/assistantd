"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { createActionQueue, PanelRpcError, rpcCall, type Bootstrap, type StatusSnapshot } from "@/lib/panel";
import { formatUtc } from "@/lib/timeutil";
import type { AuditRow, EventRow, OutboxRow, Reminder } from "@/core/types";
import { Badge, Btn, Dot, type Tone } from "./ui";
import { RemindersView } from "./RemindersView";
import { OutboxView } from "./OutboxView";
import { AuditView } from "./AuditView";
import { SystemView } from "./SystemView";
import { ConfigView } from "./ConfigView";

type TabId = "reminders" | "outbox" | "audit" | "system" | "config";

const TABS: Array<{ id: TabId; label: string; hint: string }> = [
  { id: "reminders", label: "Напоминания", hint: "reminders.*" },
  { id: "outbox", label: "Исходящие", hint: "outbox + ретраи" },
  { id: "audit", label: "Журнал", hint: "audit_log" },
  { id: "system", label: "Система", hint: "status / doctor / selftest" },
  { id: "config", label: "Конфиг", hint: "policy + HTTP API" },
];

export interface Toast {
  id: number;
  text: string;
  tone: Tone;
  ts: string;
  source: string;
}

interface PanelContextValue {
  status: StatusSnapshot | null;
  reminders: Reminder[];
  outbox: OutboxRow[];
  audit: AuditRow[];
  events: EventRow[];
  now: number;
  queueSize: number;
  sseConnected: boolean;
  busy: Record<string, boolean>;
  lastError: { code: number; label: string; message: string } | null;
  toasts: Toast[];
  webToken: string | null;
  setWebToken: (value: string | null) => void;
  act: (key: string, method: string, params?: Record<string, unknown>) => Promise<unknown>;
  call: <T>(method: string, params?: Record<string, unknown>) => Promise<T>;
  refresh: () => void;
  pushToast: (text: string, tone?: Tone, source?: string) => void;
  dismissToast: (id: number) => void;
  notificationsEnabled: boolean;
  requestNotifications: () => Promise<void>;
}

const PanelContext = createContext<PanelContextValue | null>(null);

export function usePanel(): PanelContextValue {
  const ctx = useContext(PanelContext);
  if (!ctx) throw new Error("usePanel вне Panel");
  return ctx;
}

export function Panel({ bootstrap }: { bootstrap: Bootstrap }) {
  const [status, setStatus] = useState<StatusSnapshot | null>(bootstrap.status);
  const [reminders, setReminders] = useState<Reminder[]>(bootstrap.reminders);
  const [outbox, setOutbox] = useState<OutboxRow[]>(bootstrap.outbox);
  const [audit, setAudit] = useState<AuditRow[]>(bootstrap.audit);
  const [events, setEvents] = useState<EventRow[]>([]);
  const [now, setNow] = useState(() => Date.now());
  const [queueSize, setQueueSize] = useState(0);
  const [busy, setBusy] = useState<Record<string, boolean>>({});
  const [lastError, setLastError] = useState<PanelContextValue["lastError"]>(null);
  const [toasts, setToasts] = useState<Toast[]>([]);
  const [tab, setTab] = useState<TabId>("reminders");
  const [webToken, setWebToken] = useState<string | null>(null);
  const [sseConnected, setSseConnected] = useState(false);
  const [notificationsEnabled, setNotificationsEnabled] = useState(false);

  const webTokenRef = useRef<string | null>(null);
  const daemonRef = useRef(false);
  const tokenGeneration = useRef(0);
  const refreshInFlight = useRef(false);
  const refreshQueued = useRef(false);
  const toastId = useRef(0);
  const queue = useRef(createActionQueue());

  useEffect(() => {
    webTokenRef.current = webToken;
  }, [webToken]);

  useEffect(() => {
    daemonRef.current = status?.mode === "daemon";
  }, [status?.mode]);

  useEffect(() => queue.current.onDepthChange(setQueueSize), []);

  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, []);

  const pushToast = useCallback((text: string, tone: Tone = "info", source = "ядро") => {
    toastId.current += 1;
    const toast: Toast = { id: toastId.current, text, tone, ts: formatUtc(new Date()), source };
    setToasts((prev) => [...prev.slice(-4), toast]);
    setTimeout(() => setToasts((prev) => prev.filter((t) => t.id !== toast.id)), 7000);
  }, []);

  const dismissToast = useCallback((id: number) => {
    setToasts((prev) => prev.filter((t) => t.id !== id));
  }, []);

  const loadSnapshotRef = useRef<() => Promise<void>>(async () => undefined);

  /** Фоновое обновление: собственный слот, коалесинг, не участвует в очереди действий. */
  const loadSnapshot = useCallback(async () => {
    if (refreshInFlight.current) {
      refreshQueued.current = true;
      return;
    }
    refreshInFlight.current = true;
    try {
      const token = webTokenRef.current;
      const daemon = daemonRef.current;
      const generation = tokenGeneration.current;
      // статус в daemon-режиме отдаётся только с проверенным web-токеном (GET проверяет его так же)
      const headers: Record<string, string> = token ? { "x-assistantd-token": token } : {};
      // короткий токен заведомо не примет verifyWebToken — не шлём RPC
      const authed = !daemon || (token !== null && token.length >= 32);
      const [statusData, rem, out, aud] = await Promise.all([
        fetch("/api/control", { credentials: "same-origin", headers })
          .then((r) => (r.ok ? (r.json() as Promise<StatusSnapshot>) : null))
          .catch(() => null),
        authed
          ? rpcCall<Reminder[]>("reminders.list", { status: "all", limit: 60 }, token).catch(() => null)
          : Promise.resolve(null),
        // outbox.list/audit.list Python-демон не отдаёт — не шлём заведомо -32601 каждые 5 с
        authed && !daemon
          ? rpcCall<OutboxRow[]>("outbox.list", { status: "all", limit: 60 }, token).catch(() => null)
          : Promise.resolve(null),
        authed && !daemon
          ? rpcCall<AuditRow[]>("audit.list", { limit: 80 }, token).catch(() => null)
          : Promise.resolve(null),
      ]);
      // пока шли запросы, токен мог смениться/очиститься — поздний ответ не должен вернуть старые данные
      if (tokenGeneration.current !== generation) return;
      if (statusData) {
        setStatus(statusData);
        if (statusData.worker === "locked") {
          setReminders([]);
          setOutbox([]);
          setAudit([]);
        }
      }
      if (rem) setReminders(rem);
      if (out) setOutbox(out);
      if (aud) setAudit(aud);
    } finally {
      refreshInFlight.current = false;
      if (refreshQueued.current) {
        refreshQueued.current = false;
        void loadSnapshotRef.current();
      }
    }
  }, []);

  useEffect(() => {
    loadSnapshotRef.current = loadSnapshot;
  }, [loadSnapshot]);

  // В режиме демона вызовы панели требуют ASSISTANTD_WEB_TOKEN: как только его ввели
  // (целиком, а не по символам при наборе — debounce), подтягиваем данные. Любая смена
  // токена (новый, короткий, очистка) стирает прежние списки, чтобы чужие данные не висели.
  useEffect(() => {
    tokenGeneration.current += 1;
    if (daemonRef.current) {
      setReminders([]);
      setOutbox([]);
      setAudit([]);
    }
    if (!webToken || webToken.length < 32) return;
    const t = setTimeout(() => void loadSnapshotRef.current(), 400);
    return () => clearTimeout(t);
  }, [webToken]);

  const refresh = useCallback(() => {
    void loadSnapshot();
  }, [loadSnapshot]);

  const call = useCallback(async <T,>(method: string, params: Record<string, unknown> = {}): Promise<T> => {
    return rpcCall<T>(method, params, webTokenRef.current);
  }, []);

  /** Действие пользователя: всегда уходит в очередь, никогда не отбрасывается. */
  const act = useCallback<PanelContextValue["act"]>(
    async (key, method, params = {}) => {
      setBusy((prev) => ({ ...prev, [key]: true }));
      setLastError(null);
      try {
        const result = await queue.current.push(() => rpcCall(method, params, webTokenRef.current));
        await queue.current.push(() => loadSnapshot());
        return result;
      } catch (err) {
        const info =
          err instanceof PanelRpcError
            ? { code: err.code, label: err.label, message: err.message }
            : { code: 0, label: "NETWORK", message: err instanceof Error ? err.message : String(err) };
        setLastError(info);
        pushToast(`${info.label}: ${info.message}`, "bad", method);
        return null;
      } finally {
        setBusy((prev) => {
          const next = { ...prev };
          delete next[key];
          return next;
        });
      }
    },
    [loadSnapshot, pushToast],
  );

  // SSE вместо поллинга
  useEffect(() => {
    const source = new EventSource("/api/events", { withCredentials: true });
    const kinds = [
      "reminder.added",
      "reminder.fired",
      "reminder.done",
      "reminder.cancelled",
      "reminder.snoozed",
      "outbox.sent",
      "outbox.retry",
      "outbox.dead",
      "notification",
      "config.reloaded",
      "config.error",
      "housekeeping",
    ];
    const handlers: Array<[string, (ev: MessageEvent) => void]> = [];
    for (const kind of kinds) {
      const handler = (ev: MessageEvent) => {
        let payload: { payload?: Record<string, unknown>; ts?: string } = {};
        try {
          payload = JSON.parse(ev.data);
        } catch {
          return;
        }
        const p = (payload.payload ?? {}) as Record<string, unknown>;
        if (kind === "notification") {
          const text = String(p.text ?? "");
          pushToast(text || "уведомление", "ok", "desktop");
          if (typeof window !== "undefined" && "Notification" in window && Notification.permission === "granted") {
            new Notification("assistantd", { body: text, tag: String(p.reminderId ?? Date.now()) });
          }
        } else if (kind === "outbox.dead") {
          pushToast(`доставка умерла: ${String(p.reason ?? "")}`, "bad", "outbox");
        } else if (kind === "reminder.fired") {
          pushToast(`сработало #${String(p.id)}${p.misfire ? " (пропуск)" : ""}`, "warn", "scheduler");
        } else if (kind === "config.error") {
          pushToast("конфиг отклонён — сохранён last-known-good", "bad", "config");
        }
        refresh();
      };
      source.addEventListener(kind, handler as EventListener);
      handlers.push([kind, handler]);
    }
    source.onopen = () => setSseConnected(true);
    source.onerror = () => setSseConnected(false);
    return () => {
      for (const [kind, handler] of handlers) source.removeEventListener(kind, handler as EventListener);
      source.close();
    };
  }, [pushToast, refresh]);

  // резервный интервал, если SSE не поднялся; в режиме демона SSE-событий от Python нет — опрос всегда
  useEffect(() => {
    const t = setInterval(() => {
      if (!sseConnected || status?.mode === "daemon") refresh();
    }, 5000);
    return () => clearInterval(t);
  }, [refresh, sseConnected, status?.mode]);

  const requestNotifications = useCallback(async () => {
    if (typeof window === "undefined" || !("Notification" in window)) {
      pushToast("браузер не поддерживает уведомления", "warn");
      return;
    }
    const permission = await Notification.requestPermission();
    setNotificationsEnabled(permission === "granted");
    pushToast(
      permission === "granted" ? "браузерные уведомления включены" : "разрешение не выдано",
      permission === "granted" ? "ok" : "warn",
    );
  }, [pushToast]);

  const value = useMemo<PanelContextValue>(
    () => ({
      status,
      reminders,
      outbox,
      audit,
      events,
      now,
      queueSize,
      sseConnected,
      busy,
      lastError,
      toasts,
      webToken,
      setWebToken,
      act,
      call,
      refresh,
      pushToast,
      dismissToast,
      notificationsEnabled,
      requestNotifications,
    }),
    [
      status,
      reminders,
      outbox,
      audit,
      events,
      now,
      queueSize,
      sseConnected,
      busy,
      lastError,
      toasts,
      webToken,
      act,
      call,
      refresh,
      pushToast,
      dismissToast,
      notificationsEnabled,
      requestNotifications,
    ],
  );

  const pendingCount = status?.counts.reminders.pending ?? 0;
  const deadCount = status?.counts.outbox.dead ?? 0;

  return (
    <PanelContext.Provider value={value}>
      <div className="min-h-screen">
        <Header tab={tab} setTab={setTab} />
        <main className="mx-auto w-full max-w-[1500px] px-4 pb-24 pt-5 sm:px-6">
          <div className="grid gap-4 lg:grid-cols-[150px_minmax(0,1fr)]">
            <nav className="flex gap-1 overflow-x-auto lg:flex-col lg:overflow-visible">
              {TABS.map((item) => {
                const active = tab === item.id;
                const badge =
                  item.id === "reminders" && pendingCount > 0
                    ? pendingCount
                    : item.id === "outbox" && deadCount > 0
                      ? deadCount
                      : null;
                return (
                  <button
                    key={item.id}
                    onClick={() => setTab(item.id)}
                    className={`min-w-[130px] rounded-lg border px-3 py-2 text-left transition-colors ${
                      active
                        ? "border-flux-500/50 bg-flux-500/10 text-mist-200"
                        : "border-transparent text-mist-400 hover:border-ink-700 hover:bg-ink-900"
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2 text-sm font-medium">
                      {item.label}
                      {badge !== null && (
                        <Badge tone={item.id === "outbox" ? "bad" : "info"}>
                          {badge}
                        </Badge>
                      )}
                    </div>
                    <div className="mt-0.5 font-mono text-[10px] text-mist-500">{item.hint}</div>
                  </button>
                );
              })}
            </nav>

            <div className="min-w-0 space-y-4">
              {tab === "reminders" && <RemindersView />}
              {tab === "outbox" &&
                (status?.mode === "daemon" ? (
                  <DaemonSectionNotice title="Исходящие" methods="outbox.list, outbox.retry" />
                ) : (
                  <OutboxView />
                ))}
              {tab === "audit" &&
                (status?.mode === "daemon" ? (
                  <DaemonSectionNotice title="Журнал" methods="audit.list" />
                ) : (
                  <AuditView />
                ))}
              {tab === "system" && <SystemView />}
              {tab === "config" && <ConfigView />}
            </div>
          </div>
        </main>
        <Toasts />
      </div>
    </PanelContext.Provider>
  );
}

function DaemonSectionNotice({ title, methods }: { title: string; methods: string }) {
  return (
    <div className="rounded-lg border border-dashed border-ink-600 px-4 py-10 text-center">
      <p className="text-sm text-mist-300">Раздел «{title}» в режиме демона недоступен</p>
      <p className="mt-1 text-xs text-mist-500">
        Python-демон пока не отдаёт {methods}; доступны reminders.*, system.status, doctor, config.reload — см.
        docs/STAGE1-WEB-STATUS.md.
      </p>
    </div>
  );
}

function Header({ tab, setTab }: { tab: TabId; setTab: (t: TabId) => void }) {
  const { status, queueSize, sseConnected, now, notificationsEnabled, requestNotifications } = usePanel();
  const tickAge = status?.scheduler.tick_age_seconds ?? null;
  const daemon = status?.mode === "daemon";
  const daemonHttp = daemon && status?.daemon_transport === "http";
  const daemonReachable = daemonHttp ? Boolean(status?.rpc?.reachable) : Boolean(status?.socket.reachable);
  const alive = daemon ? daemonReachable : tickAge !== null && tickAge <= 5;
  return (
    <header className="sticky top-0 z-30 border-b border-ink-700 bg-ink-950/85 backdrop-blur">
      <div className="mx-auto flex w-full max-w-[1500px] flex-wrap items-center gap-3 px-4 py-3 sm:px-6">
        <div className="flex items-center gap-3">
          <div className="grid h-9 w-9 place-items-center rounded-lg border border-flux-500/40 bg-flux-500/12 font-mono text-sm text-flux-400">
            a:
          </div>
          <div>
            <div className="font-mono text-[15px] font-semibold leading-tight text-mist-200">assistantd</div>
            <div className="text-[11px] leading-tight text-mist-500">
              Stage 1 · web стенд · v{status?.version ?? "0.1.0"}
            </div>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Badge tone={daemon ? "warn" : "info"} title="источник состояния">
            {daemon ? (daemonHttp ? "демон (HTTP JSON-RPC)" : "демон (unix socket)") : "встроенное ядро"}
          </Badge>
          <Badge tone={status?.storage.kind === "postgres" ? "ok" : "muted"}>
            {daemon ? "sqlite демона" : status?.storage.kind === "postgres" ? "postgresql" : "память"}
          </Badge>
          <Badge tone={alive ? "ok" : "bad"}>
            <Dot tone={alive ? "ok" : "bad"} pulse={alive} />
            {daemon ? `демон ${alive ? "ok" : "offline"}` : `tick ${tickAge === null ? "—" : `${tickAge}с`}`}
          </Badge>
          <Badge tone={daemon ? "warn" : sseConnected ? "ok" : "warn"}>
            {daemon ? "poll 5с" : sseConnected ? "SSE" : "poll"}
          </Badge>
          {queueSize > 0 && <Badge tone="info">очередь: {queueSize}</Badge>}
          {!notificationsEnabled && (
            <Btn size="sm" variant="quiet" onClick={() => void requestNotifications()}>
              уведомления браузера
            </Btn>
          )}
        </div>

        <div className="ml-auto flex items-center gap-3">
          <div className="hidden text-right sm:block">
            <div className="font-mono text-[11px] text-mist-400">
              {new Date(now).toLocaleTimeString()} · {new Date(now).toISOString().slice(11, 19)}Z
            </div>
            <div className="text-[10px] uppercase tracking-[0.14em] text-mist-500">{tab}</div>
          </div>
        </div>
      </div>
    </header>
  );
}

function Toasts() {
  const { toasts, dismissToast } = usePanel();
  return (
    <div className="pointer-events-none fixed bottom-4 right-4 z-50 flex w-[min(420px,calc(100vw-2rem))] flex-col gap-2">
      {toasts.map((toast) => (
        <div
          key={toast.id}
          className="animate-slide-in pointer-events-auto rounded-xl border border-ink-600 bg-ink-900/95 p-3 shadow-[0_20px_40px_-20px_rgba(0,0,0,0.9)]"
        >
          <div className="flex items-start gap-2">
            <Dot tone={toast.tone} />
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-2 text-[10px] uppercase tracking-[0.14em] text-mist-500">
                <span>{toast.source}</span>
                <span className="font-mono normal-case tracking-normal">{toast.ts.slice(11, 19)}</span>
              </div>
              <p className="mt-1 whitespace-pre-wrap break-words text-sm text-mist-200">{toast.text}</p>
            </div>
            <button
              onClick={() => dismissToast(toast.id)}
              className="text-mist-500 transition-colors hover:text-mist-200"
              aria-label="закрыть"
            >
              ×
            </button>
          </div>
        </div>
      ))}
    </div>
  );
}
