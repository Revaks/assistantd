"use client";

import type { ButtonHTMLAttributes, ReactNode } from "react";

export type Tone = "ok" | "warn" | "bad" | "info" | "muted";

const TONE_CLASS: Record<Tone, string> = {
  ok: "border-signal-500/40 bg-signal-500/12 text-signal-400",
  warn: "border-warn-400/40 bg-warn-400/12 text-warn-400",
  bad: "border-bad-400/40 bg-bad-400/12 text-bad-400",
  info: "border-flux-500/40 bg-flux-500/12 text-flux-400",
  muted: "border-ink-600 bg-ink-800 text-mist-400",
};

export function Card({
  title,
  subtitle,
  actions,
  children,
  className = "",
}: {
  title?: ReactNode;
  subtitle?: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <section
      className={`rounded-xl border border-ink-700 bg-ink-900/80 shadow-[0_18px_40px_-28px_rgba(0,0,0,0.9)] ${className}`}
    >
      {(title || actions) && (
        <header className="flex flex-wrap items-center justify-between gap-3 border-b border-ink-700 px-4 py-3">
          <div>
            {title && (
              <h2 className="text-[13px] font-semibold uppercase tracking-[0.14em] text-mist-300">{title}</h2>
            )}
            {subtitle && <p className="mt-1 text-xs text-mist-500">{subtitle}</p>}
          </div>
          {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
        </header>
      )}
      <div className="p-4">{children}</div>
    </section>
  );
}

export function Badge({
  tone = "muted",
  children,
  mono = true,
  title,
}: {
  tone?: Tone;
  children: ReactNode;
  mono?: boolean;
  title?: string;
}) {
  return (
    <span
      title={title}
      className={`inline-flex items-center gap-1 whitespace-nowrap rounded-md border px-2 py-[3px] text-[11px] leading-none ${
        mono ? "font-mono" : ""
      } ${TONE_CLASS[tone]}`}
    >
      {children}
    </span>
  );
}

export function Dot({ tone = "muted", pulse = false }: { tone?: Tone; pulse?: boolean }) {
  const color =
    tone === "ok"
      ? "bg-signal-400"
      : tone === "warn"
        ? "bg-warn-400"
        : tone === "bad"
          ? "bg-bad-400"
          : tone === "info"
            ? "bg-flux-400"
            : "bg-mist-500";
  return (
    <span className="relative inline-flex h-2 w-2">
      <span className={`h-2 w-2 rounded-full ${color} ${pulse ? "animate-pulse-dot" : ""}`} />
    </span>
  );
}

type BtnProps = ButtonHTMLAttributes<HTMLButtonElement> & {
  variant?: "primary" | "ghost" | "danger" | "quiet";
  loading?: boolean;
  size?: "sm" | "md";
};

export function Btn({
  variant = "ghost",
  size = "md",
  loading = false,
  className = "",
  children,
  disabled,
  ...rest
}: BtnProps) {
  const base =
    "inline-flex items-center justify-center gap-2 rounded-lg border font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-45";
  const sizes = size === "sm" ? "px-2.5 py-1 text-[12px]" : "px-3.5 py-2 text-sm";
  const variants: Record<string, string> = {
    primary: "border-flux-500/50 bg-flux-500/15 text-flux-400 hover:bg-flux-500/25",
    ghost: "border-ink-600 bg-ink-800 text-mist-200 hover:border-mist-500 hover:bg-ink-700",
    danger: "border-bad-400/40 bg-bad-400/10 text-bad-400 hover:bg-bad-400/20",
    quiet: "border-transparent bg-transparent text-mist-400 hover:bg-ink-800 hover:text-mist-200",
  };
  return (
    <button
      {...rest}
      disabled={disabled || loading}
      className={`${base} ${sizes} ${variants[variant]} ${className}`}
    >
      {loading && (
        <span className="h-3 w-3 animate-spin rounded-full border border-current border-t-transparent" />
      )}
      {children}
    </button>
  );
}

export function Stat({
  label,
  value,
  hint,
  tone = "muted",
}: {
  label: string;
  value: ReactNode;
  hint?: ReactNode;
  tone?: Tone;
}) {
  const valueColor =
    tone === "ok"
      ? "text-signal-400"
      : tone === "warn"
        ? "text-warn-400"
        : tone === "bad"
          ? "text-bad-400"
          : tone === "info"
            ? "text-flux-400"
            : "text-mist-200";
  return (
    <div className="rounded-lg border border-ink-700 bg-ink-850/70 px-3 py-2.5">
      <div className="text-[10px] font-medium uppercase tracking-[0.16em] text-mist-500">{label}</div>
      <div className={`mt-1 font-mono text-lg leading-tight ${valueColor}`}>{value}</div>
      {hint && <div className="mt-0.5 text-[11px] text-mist-500">{hint}</div>}
    </div>
  );
}

export function Field({
  label,
  hint,
  children,
  right,
}: {
  label: string;
  hint?: ReactNode;
  children: ReactNode;
  right?: ReactNode;
}) {
  return (
    <label className="block">
      <div className="mb-1 flex items-center justify-between gap-2">
        <span className="text-[11px] font-medium uppercase tracking-[0.14em] text-mist-400">{label}</span>
        {right}
      </div>
      {children}
      {hint && <div className="mt-1 text-[11px] text-mist-500">{hint}</div>}
    </label>
  );
}

export const inputClass =
  "w-full rounded-lg border border-ink-600 bg-ink-850 px-3 py-2 text-sm text-mist-200 outline-none placeholder:text-mist-500 focus:border-flux-500/70 focus:ring-1 focus:ring-flux-500/30";

export function Progress({ value, tone = "info" }: { value: number; tone?: Tone }) {
  const bar =
    tone === "bad" ? "bg-bad-400" : tone === "warn" ? "bg-warn-400" : tone === "ok" ? "bg-signal-400" : "bg-flux-500";
  return (
    <div className="h-1.5 w-full overflow-hidden rounded-full bg-ink-700">
      <div
        className={`h-full rounded-full transition-all duration-300 ${bar}`}
        style={{ width: `${Math.min(100, Math.max(2, value * 100))}%` }}
      />
    </div>
  );
}

export function EmptyState({ title, hint }: { title: string; hint?: string }) {
  return (
    <div className="rounded-lg border border-dashed border-ink-600 px-4 py-8 text-center">
      <p className="text-sm text-mist-300">{title}</p>
      {hint && <p className="mt-1 text-xs text-mist-500">{hint}</p>}
    </div>
  );
}

export function Mono({ children, className = "" }: { children: ReactNode; className?: string }) {
  return <span className={`font-mono text-[12px] ${className}`}>{children}</span>;
}
