"use client";

import { useEffect, useState } from "react";
import { usePanel } from "./Panel";
import { Badge, Btn, Card, EmptyState, Field, Mono, Stat, inputClass } from "./ui";
import type { PolicyConfig } from "@/core/policy";

export function ConfigView() {
  const { status, act, busy, call, webToken, setWebToken, pushToast } = usePanel();
  const [policy, setPolicy] = useState<PolicyConfig | null>(null);
  const [defaults, setDefaults] = useState<PolicyConfig | null>(null);
  const [draft, setDraft] = useState("");
  const [draftError, setDraftError] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);
  const daemon = status?.mode === "daemon";
  const daemonHttp = daemon && status?.daemon_transport === "http";
  const locked = daemon && status?.worker === "locked";
  const rpcReachable = status?.rpc?.reachable ?? null;

  useEffect(() => {
    if (loaded || daemon) return;
    void (async () => {
      const res = await call<{ policy: PolicyConfig; defaults: PolicyConfig; error: string | null }>(
        "config.get",
      ).catch(() => null);
      if (res) {
        setPolicy(res.policy);
        setDefaults(res.defaults);
        setDraft(JSON.stringify(res.policy, null, 2));
        setLoaded(true);
      }
    })();
  }, [call, daemon, loaded]);

  const apply = async (): Promise<void> => {
    let doc: unknown;
    try {
      doc = JSON.parse(draft);
    } catch (err) {
      setDraftError(`JSON не разобран: ${(err as Error).message}`);
      return;
    }
    setDraftError(null);
    const res = await act("config:apply", "config.apply", { policy: doc });
    if (res) {
      pushToast("конфигурация принята, hash обновлён", "ok", "policy");
      const fresh = await call<{ policy: PolicyConfig }>("config.get").catch(() => null);
      if (fresh) setPolicy(fresh.policy);
    }
  };

  const reload = async (): Promise<void> => {
    const res = await act("config:reload", "config.reload", {});
    if (res) {
      pushToast(
        daemon ? "policy.yaml демона перезагружен" : "перезагружено из сохранённого документа",
        "ok",
        "policy",
      );
    }
  };

  const resetDefaults = async (): Promise<void> => {
    if (!defaults) return;
    setDraft(JSON.stringify(defaults, null, 2));
    const res = await act("config:reset", "config.apply", { policy: defaults });
    if (res) {
      setPolicy(defaults);
      pushToast("Откат к значениям по умолчанию", "warn", "policy");
    }
  };

  return (
    <>
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <Stat label="hash" value={<Mono>{locked ? "—" : status?.config.hash || "—"}</Mono>} hint="sha256(policy) первых 16" tone="info" />
        {locked ? (
          <Stat label="состояние" value="закрыто" tone="warn" hint="введите ASSISTANTD_WEB_TOKEN в карточке «Режим демона»" />
        ) : (
          <Stat label="состояние" value={status?.config.error ? "ошибка" : "ок"} tone={status?.config.error ? "bad" : "ok"} hint={status?.config.error ?? "last-known-good активен"} />
        )}
        <Stat label="каналы" value={locked ? "—" : (status?.channels.enabled ?? []).join(" + ") || "нет"} hint="desktop / telegram" tone={locked ? "muted" : (status?.channels.enabled.length ?? 0) > 0 ? "ok" : "warn"} />
        <Stat label="лимит текста" value={locked ? "—" : (status?.channels.effective_text_limit ?? 4096)} hint="политика reminders.text_limit" />
      </div>

      {daemon ? (
        <Card
          title="policy.yaml демона"
          subtitle="в режиме демона панель не редактирует policy: config.get/config.apply недоступны, доступен config.reload"
          actions={
            <Btn size="sm" variant="primary" loading={Boolean(busy["config:reload"])} onClick={() => void reload()}>
              Перезагрузить policy.yaml
            </Btn>
          }
        >
          <div className="space-y-2 text-[13px] text-mist-300">
            {locked && (
              <p className="rounded-lg border border-warn-400/30 bg-warn-400/10 px-3 py-2 text-[12px] text-warn-400">
                Состояние демона закрыто: введите ASSISTANTD_WEB_TOKEN (не короче 32 символов) в карточке «Режим демона».
              </p>
            )}
            <p>
              hash: <Mono>{status?.config.hash || "—"}</Mono>
            </p>
            <p className="text-mist-500">
              Правьте policy.yaml в каталоге конфигурации Python-демона и нажимайте «Перезагрузить»: при ошибке
              демон оставит last-known-good конфиг и пришлёт критический алерт.
            </p>
          </div>
        </Card>
      ) : (
      <Card
        title="policy (YAML-модель в JSON)"
        subtitle="валидация whole-document с extra=forbid; при ошибке остаётся предыдущий конфиг и уходит critical-алерт с дедупликацией по хэшу ошибки"
        actions={
          <div className="flex flex-wrap gap-2">
            <Btn size="sm" variant="primary" loading={Boolean(busy["config:apply"])} onClick={() => void apply()}>
              Применить
            </Btn>
            <Btn size="sm" loading={Boolean(busy["config:reload"])} onClick={() => void reload()}>
              Reload
            </Btn>
            <Btn size="sm" variant="quiet" loading={Boolean(busy["config:reset"])} onClick={() => void resetDefaults()}>
              По умолчанию
            </Btn>
          </div>
        }
      >
        <div className="space-y-3">
          <textarea
            className={`${inputClass} min-h-[320px] font-mono text-[12px] leading-[1.5]`}
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            spellCheck={false}
          />
          {draftError && <p className="text-[12px] text-bad-400">{draftError}</p>}
          {status?.config.error && (
            <p className="rounded-lg border border-bad-400/40 bg-bad-400/10 px-3 py-2 text-[12px] text-bad-400">
              последняя ошибка валидации: {status.config.error}
            </p>
          )}
          <p className="text-[11px] text-mist-500">
            Поля: telegram (allowlist user_id), desktop, network.http (bearer + allowed_cidrs + лимит неудачных
            попыток), outbox (max_attempts, backoff), reminders (text_limit, misfire_grace_seconds), retention
            (events/runs/audit/outbox_sent/processed_messages), dry_run.
          </p>
        </div>
      </Card>
      )}

      <Card
        title="Режим демона"
        subtitle="ASSISTANTD_RPC_URL — HTTP JSON-RPC Python-демона; ASSISTANTD_SOCKET — legacy fallback через Unix-сокет"
      >
        <div className="space-y-3">
          <Field
            label="ASSISTANTD_WEB_TOKEN (только в памяти вкладки)"
            hint="не менее 32 символов; сравнение timingSafeEqual на сервере; не сохраняется в cookie и localStorage"
          >
            <input
              type="password"
              className={inputClass}
              value={webToken ?? ""}
              onChange={(e) => setWebToken(e.target.value || null)}
              placeholder="введите токен веб-панели"
              autoComplete="off"
            />
          </Field>
          <div className="flex flex-wrap items-center gap-2">
            <Badge tone={daemon ? "warn" : "info"}>
              режим: {daemon ? (daemonHttp ? "демон (HTTP JSON-RPC)" : "демон (unix socket)") : "встроенное ядро"}
            </Badge>
            {daemonHttp ? (
              <Badge tone={rpcReachable ? "ok" : "bad"}>
                HTTP JSON-RPC:{" "}
                {rpcReachable === null ? "не проверялся" : rpcReachable ? "доступен" : "недоступен"}
              </Badge>
            ) : (
              <Badge tone={status?.socket.reachable ? "ok" : daemon ? "bad" : "muted"}>
                сокет:{" "}
                {status?.socket.reachable === null
                  ? "не проверялся"
                  : status?.socket.reachable
                    ? "доступен"
                    : "недоступен"}
              </Badge>
            )}
            <Mono className="text-mist-500">{daemonHttp ? (status?.rpc?.url ?? "—") : (status?.socket.path ?? "—")}</Mono>
          </div>
          {status?.rpc?.error && <p className="text-[12px] text-warn-400">{status.rpc.error}</p>}
        </div>
      </Card>

      <Card title="Сессия и буфер уведомлений" subtitle="cookie assistant-preview валидируется как UUID (фикс P1-12)">
        {!policy ? (
          daemon ? (
            <EmptyState
              title="Редактор policy в режиме демона недоступен"
              hint="Python-демон отдаёт только config.reload; policy демона лежит в его policy.yaml и применяется перезагрузкой"
            />
          ) : (
            <EmptyState title="Загрузка конфигурации…" />
          )
        ) : (
          <div className="space-y-2 text-[13px] text-mist-300">
            <p>
              id сессии: <Mono>{status?.session_id ?? "—"}</Mono>
            </p>
            <p className="text-mist-500">
              {daemonHttp
                ? "Данные берутся из HTTP JSON-RPC Python-демона (POST /rpc, bearer-токен сервера ASSISTANTD_RPC_TOKEN); PostgreSQL панели не используется."
                : "Режим боевого демона не хранит состояние в PostgreSQL панели: данные берутся из сокета. В стенде состояние одно на процесс — как у демона, единственный писатель выбирается по lease."}
            </p>
          </div>
        )}
      </Card>
    </>
  );
}
