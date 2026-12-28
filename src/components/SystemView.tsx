"use client";

import { useEffect, useState } from "react";
import { usePanel } from "./Panel";
import { Badge, Btn, Card, Dot, EmptyState, Mono, Stat, inputClass } from "./ui";
import { formatDuration } from "@/lib/timeutil";

interface DoctorCheck {
  name: string;
  ok: boolean;
  detail: string;
}

interface SelftestCase {
  name: string;
  group: string;
  ok: boolean;
  detail: string;
  ms: number;
}

interface SelftestResult {
  total: number;
  passed: number;
  failed: number;
  duration_ms: number;
  started_at: string;
  cases: SelftestCase[];
}

export function SystemView() {
  const { status, act, busy, call, pushToast, webToken } = usePanel();
  const [doctor, setDoctor] = useState<DoctorCheck[] | null>(null);
  const [selftest, setSelftest] = useState<SelftestResult | null>(null);
  const [apiToken, setApiToken] = useState<string | null>(null);
  const [probePath, setProbePath] = useState(process.env.NEXT_PUBLIC_ASSISTANTD_SOCKET ?? "");
  const [probeResult, setProbeResult] = useState<string | null>(null);
  const daemon = status?.mode === "daemon";
  const daemonHttp = daemon && status?.daemon_transport === "http";
  const daemonReachable = daemonHttp ? Boolean(status?.rpc?.reachable) : Boolean(status?.socket.reachable);

  // doctor — один раз при открытии/смене режима или токена, а не на каждый 5-секундный опрос статуса
  // (у Python-демона doctor с включённым Telegram делает сетевой getMe).
  const mode = status?.mode ?? null;
  useEffect(() => {
    if (!mode) return;
    void (async () => {
      const checks = await call<DoctorCheck[]>("doctor").catch(() => null);
      if (checks) setDoctor(checks);
    })();
  }, [call, mode, webToken]);

  const runSelftest = async (): Promise<void> => {
    const res = await call<SelftestResult>("system.selftest").catch((err) => {
      pushToast(String(err), "bad", "selftest");
      return null;
    });
    if (res) {
      setSelftest(res);
      pushToast(`самопроверка: ${res.passed}/${res.total} пройдено`, res.failed === 0 ? "ok" : "bad", "selftest");
    }
  };

  const revealToken = async (): Promise<void> => {
    const res = await call<{ token: string; note: string }>("system.api_token").catch(() => null);
    if (res) {
      setApiToken(res.token);
      pushToast(res.note, "warn", "секреты");
    }
  };

  const probe = async (): Promise<void> => {
    setProbeResult("подключение…");
    const res = await call<{
      available: boolean;
      version: string | null;
      error: string | null;
      path: string;
      detail?: string;
    }>("system.probe", { path: probePath }).catch(() => null);
    if (!res) {
      setProbeResult("запрос не выполнен");
      return;
    }
    setProbeResult(
      res.available
        ? `сокет ${res.path} доступен${res.version ? `, демон отвечает (version ${res.version})` : ""}${res.error ? `, но ошибка: ${res.error}` : ""}`
        : `сокет ${res.path}: недоступен${res.detail ? ` — ${res.detail}` : ""}`,
    );
  };

  const uptime = status ? formatDuration(status.uptime_seconds * 1000) : "—";
  const alive = daemon
    ? daemonReachable
    : status?.scheduler.tick_age_seconds !== undefined && (status?.scheduler.tick_age_seconds ?? 99) <= 5;

  return (
    <>
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <Stat label="аптайм" value={uptime} hint={status?.started_at.slice(0, 19) ?? ""} tone="info" />
        {daemon ? (
          <Stat
            label="демон"
            value={daemonHttp ? "HTTP JSON-RPC" : "unix socket"}
            hint={daemonHttp ? (status?.rpc?.url ?? status?.rpc?.error ?? "—") : (status?.socket.path ?? "")}
            tone={alive ? "ok" : "bad"}
          />
        ) : (
          <Stat label="тики ядра" value={status?.scheduler.ticks ?? 0} hint={`последний ${status?.scheduler.tick_age_seconds ?? "—"} с назад`} tone={alive ? "ok" : "bad"} />
        )}
        <Stat
          label="worker / lease"
          value={<Mono>{status?.worker ?? "—"}</Mono>}
          hint={
            daemon
              ? "состоянием владеет Python-демон"
              : status?.lease_held
                ? "lease у этого процесса"
                : "lease занят другим процессом"
          }
          tone={daemon ? "ok" : status?.lease_held ? "ok" : "warn"}
        />
        <Stat
          label="хранилище"
          value={status?.storage.kind ?? "—"}
          hint={
            daemon
              ? "состояние Python-демона (SQLite)"
              : `схема v${status?.storage.schema_version ?? 0}, таблиц ${status?.storage.tables ?? 0}/${status?.storage.expected_tables ?? 12}`
          }
          tone={status?.storage.kind === "postgres" ? "ok" : "muted"}
        />
      </div>

      {status?.storage.note && (
        <div className="rounded-lg border border-warn-400/30 bg-warn-400/10 px-3 py-2 text-[12px] text-warn-400">
          {status.storage.note}
        </div>
      )}

      <Card
        title="doctor"
        subtitle="диагностика: конфиг, схема, каналы, outbox, scheduler, HTTP API, сокет, paths, retention"
        actions={
          <Btn
            size="sm"
            loading={Boolean(busy["doctor"])}
            onClick={() =>
              void (async () => {
                const checks = await call<DoctorCheck[]>("doctor").catch(() => null);
                if (checks) setDoctor(checks);
                if (!daemon) void act("doctor", "audit.list", { limit: 1 });
              })()
            }
          >
            Проверить
          </Btn>
        }
      >
        {!doctor ? (
          <EmptyState title="Проверка ещё не выполнялась" />
        ) : (
          <ul className="space-y-1.5">
            {doctor.map((check) => (
              <li key={check.name} className="flex items-start gap-2 rounded-md border border-ink-800 bg-ink-850/50 px-2.5 py-1.5">
                <span className="mt-1">
                  <Dot tone={check.ok ? "ok" : "bad"} />
                </span>
                <div className="min-w-0">
                  <Mono className="text-mist-200">{check.name}</Mono>
                  <p className="mt-0.5 break-words text-[12px] text-mist-400">{check.detail}</p>
                </div>
              </li>
            ))}
          </ul>
        )}
      </Card>

      <Card
        title="Самопроверка ядра"
        subtitle="тесты timeutil / напоминаний / outbox / JSON-RPC / аудита / policy — прямо в панели"
        actions={
          <Btn size="sm" variant="primary" loading={Boolean(busy["selftest"])} onClick={() => void (daemon ? runSelftest() : act("selftest", "audit.list", { limit: 1 }).then(runSelftest))}>
            Прогнать
          </Btn>
        }
      >
        {!selftest ? (
          <EmptyState title="Результатов нет" hint="проверка создаёт изолированные harness'ы на фиксированных часах и не трогает живое состояние" />
        ) : (
          <div className="space-y-3">
            <div className="flex flex-wrap items-center gap-2">
              <Badge tone={selftest.failed === 0 ? "ok" : "bad"}>
                {selftest.passed}/{selftest.total} пройдено
              </Badge>
              <Badge tone="muted">{selftest.duration_ms} мс</Badge>
              <Badge tone="muted">{selftest.started_at}</Badge>
            </div>
            <div className="grid gap-1.5 sm:grid-cols-2">
              {selftest.cases.map((testCase) => (
                <div
                  key={`${testCase.group}:${testCase.name}`}
                  className={`rounded-md border px-2.5 py-1.5 ${
                    testCase.ok ? "border-ink-800 bg-ink-850/50" : "border-bad-400/40 bg-bad-400/10"
                  }`}
                >
                  <div className="flex items-center gap-2">
                    <Dot tone={testCase.ok ? "ok" : "bad"} />
                    <Mono className="text-mist-500">{testCase.group}</Mono>
                    <span className="ml-auto font-mono text-[10px] text-mist-500">{testCase.ms}мс</span>
                  </div>
                  <p className="mt-0.5 text-[12px] text-mist-200">{testCase.name}</p>
                  <p className={`text-[11px] ${testCase.ok ? "text-mist-500" : "text-bad-400"}`}>{testCase.detail}</p>
                </div>
              ))}
            </div>
          </div>
        )}
      </Card>

      {!daemon && (
      <Card title="Сценарии" subtitle="проверка misfire, clock jump и алертов без ожидания реального времени">
        <div className="flex flex-wrap gap-2">
          <Btn size="sm" loading={Boolean(busy["sim:missed"])} onClick={() => void act("sim:missed", "system.simulate", { kind: "missed_reminders", count: 2 })}>
            Симулировать просроченные
          </Btn>
          <Btn size="sm" loading={Boolean(busy["sim:jump"])} onClick={() => void act("sim:jump", "system.simulate", { kind: "clock_jump", seconds: 660 })}>
            Прыжок часов +11 мин
          </Btn>
          <Btn size="sm" loading={Boolean(busy["sim:alert"])} onClick={() => void act("sim:alert", "system.alert", { text: "assistantd: тестовый критический алерт", severity: "warning" })}>
            Тестовый алерт
          </Btn>
          <Btn size="sm" variant="danger" loading={Boolean(busy["shutdown"])} onClick={() => void act("shutdown", "system.shutdown", {})}>
            Корректная остановка ядра
          </Btn>
        </div>
        <p className="mt-2 text-[11px] text-mist-500">
          «Прыжок часов» двигает pending-напоминания в прошлое: ядро обязано доставить их promptly с пометкой misfire, а не ждать прежнего сна.
          Остановка выполняется в правильном порядке: тик-цикл → ожидание текущей итерации → аудит → закрытие хранилища.
        </p>
      </Card>
      )}

      {daemonHttp ? (
        <Card title="Сетевой HTTP JSON-RPC (§10.5)" subtitle="в режиме демона сетевой API даёт сам Python-демон">
          <div className="space-y-2 text-[13px] text-mist-300">
            <p>
              Панель проксирует вызовы в Python-демон: <Mono>{status?.rpc?.url ?? "—"}</Mono> (
              {status?.rpc?.reachable ? "доступен" : "недоступен"}).
            </p>
            {status?.rpc?.error && <p className="text-[12px] text-warn-400">{status.rpc.error}</p>}
            <p className="text-mist-500">
              Bearer-токен демона задаётся на сервере панели переменной ASSISTANTD_RPC_TOKEN и в браузер не попадает;
              allowlist CIDR, лимит неудачных попыток и аудит — на стороне демона (network.http в его policy.yaml).
            </p>
          </div>
        </Card>
      ) : daemon ? (
        <Card title="Режим демона (legacy Unix-сокет)" subtitle="ASSISTANTD_SOCKET: панель проксирует вызовы в сокет Python-демона">
          <div className="space-y-2 text-[13px] text-mist-300">
            <p>
              Сокет: <Mono>{status?.socket.path ?? "—"}</Mono> ({status?.socket.reachable ? "доступен" : "недоступен"}).
            </p>
            <p className="text-mist-500">
              Это fallback: основной транспорт — HTTP JSON-RPC (ASSISTANTD_RPC_URL). Через тот же JSON-RPC
              доступны reminders.*, monitors.*, rules.*, runs.*, jobs.*, outbox.*, audit.*, config.* и
              служебные system.*/llm.* методы демона; стендовые events.list/system.probe/system.shutdown — нет.
            </p>
          </div>
        </Card>
      ) : (
      <Card title="Сетевой HTTP JSON-RPC (§10.5)" subtitle="bearer-токен, allowlist CIDR, лимит неудачных попыток, аудит вызовов">
        <div className="space-y-3">
          <div className="flex flex-wrap items-center gap-2">
            {apiToken ? (
              <code className="block w-full overflow-x-auto rounded-lg border border-ink-700 bg-ink-950 px-3 py-2 font-mono text-[11px] text-mist-300">
                {`curl -s -X POST "$ORIGIN/api/rpc" \\\n  -H 'authorization: Bearer ${apiToken}' \\\n  -H 'content-type: application/json' \\\n  -d '{"jsonrpc":"2.0","id":1,"method":"reminders.add","params":{"text":"перерыв","in":"10m"}}'`}
              </code>
            ) : (
              <p className="text-[13px] text-mist-400">
                Токен не показан в интерфейсе по умолчанию: он отдаётся отдельным методом и пишется в аудит как действие.
              </p>
            )}
            <Btn size="sm" variant={apiToken ? "ghost" : "primary"} loading={Boolean(busy["token"])} onClick={() => void act("token", "audit.list", { limit: 1 }).then(revealToken)}>
              {apiToken ? "Скрыть токен" : "Показать токен API"}
            </Btn>
            {apiToken && (
              <Btn size="sm" variant="quiet" onClick={() => setApiToken(null)}>
                Забыть
              </Btn>
            )}
          </div>
          <div className="grid gap-2 sm:grid-cols-3">
            <Stat
              label="CIDR allowlist"
              value={<Mono>{status?.http.enabled ? "включён" : "выключен"}</Mono>}
              hint={(status?.http.allowed_cidrs ?? []).join(", ") || "—"}
            />
            <Stat
              label="лимит неудачных"
              value={String(status?.http.max_failed_auth ?? 10)}
              hint={`окно ${status?.http.auth_window_seconds ?? 300}с → 429`}
            />
            <Stat label="режим" value={status?.mode ?? "—"} hint={status?.socket.path ?? "ASSISTANTD_SOCKET не задан"} tone={status?.mode === "daemon" ? "warn" : "info"} />
          </div>
          <div className="flex flex-wrap items-end gap-2">
            <div className="min-w-[260px] flex-1">
              <label className="mb-1 block text-[11px] uppercase tracking-[0.14em] text-mist-400">проверка Unix-сокета демона</label>
              <input className={inputClass} placeholder="/run/user/1000/assistantd/control.sock" value={probePath} onChange={(e) => setProbePath(e.target.value)} />
            </div>
            <Btn size="sm" loading={Boolean(busy["probe"])} onClick={() => void act("probe", "system.status", {}).then(probe)}>
              Пробовать
            </Btn>
          </div>
          {probeResult && <p className="text-[12px] text-mist-400">{probeResult}</p>}
          {status?.socket.reachable === false && (
            <p className="text-[12px] text-warn-400">
              ASSISTANTD_SOCKET указан, но демон не отвечает — панель остаётся на встроенном ядре, doctor фиксирует ошибку.
            </p>
          )}
        </div>
      </Card>
      )}
      {!daemon && <PathsCard />}
    </>
  );
}

function PathsCard(): React.JSX.Element {
  const { call } = usePanel();
  const [paths, setPaths] = useState<Record<string, string> | null>(null);
  useEffect(() => {
    void (async () => {
      const res = await call<Record<string, string>>("system.paths").catch(() => null);
      if (res) setPaths(res);
    })();
  }, [call]);
  return (
    <Card title="Пути и время" subtitle="XDG-схема из плана Task 1; всё время внутри хранится в UTC">
      {!paths ? (
        <EmptyState title="Данные не загружены" />
      ) : (
        <ul className="grid gap-1.5 sm:grid-cols-2">
          {Object.entries(paths).map(([key, value]) => (
            <li key={key} className="rounded-md border border-ink-800 bg-ink-850/50 px-2.5 py-1.5">
              <Mono className="text-mist-500">{key}</Mono>
              <div className="break-all font-mono text-[12px] text-mist-300">{value}</div>
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}


