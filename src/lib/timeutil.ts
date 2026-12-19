/**
 * timeutil — единые правила работы со временем (спека §3.7, план «Global Constraints»).
 *
 * Внутри всё хранится в UTC как ISO 8601 с миллисекундами и трейл-«Z»
 * (2026-12-19T09:30:00.123Z). Локальная таймзона используется только при
 * разборе ввода без offset и при отображении.
 */

const DURATION_RE = /^(\d+)([smhd])$/;
const UNIT_MS: Record<"s" | "m" | "h" | "d", number> = {
  s: 1_000,
  m: 60_000,
  h: 3_600_000,
  d: 86_400_000,
};

/** ISO 8601:YYYY-MM-DDTHH:MM:SS(.mmm)? с обязательным/опциональным offset. */
const TS_RE =
  /^(\d{4})-(\d{2})-(\d{2})[Tt ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,6}))?)?(Z|z|[+-]\d{2}:?\d{2})?$/;

export class TimeError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "TimeError";
  }
}

export function utcNow(): Date {
  return new Date();
}

/** Формат хранения: ISO UTC с миллисекундами и «Z». */
export function formatUtc(value: Date): string {
  const ms = value.getMilliseconds();
  return `${value.getUTCFullYear()}-${pad(value.getUTCMonth() + 1)}-${pad(
    value.getUTCDate(),
  )}T${pad(value.getUTCHours())}:${pad(value.getUTCMinutes())}:${pad(
    value.getUTCSeconds(),
  )}.${String(ms).padStart(3, "0")}Z`;
}

function pad(n: number): string {
  return String(n).padStart(2, "0");
}

/**
 * Разбор временной метки. Offset обязателен, иначе значение считается
 * локальным (таймзона системы) — как в `parse_reminder_due` из плана.
 */
export function parseUtc(value: string): Date {
  const m = TS_RE.exec(String(value ?? "").trim());
  if (!m) {
    throw new TimeError(
      `некорректная временная метка «${value}»: ожидается ISO 8601, например 2026-12-19T09:30:00+03:00`,
    );
  }
  const [, y, mo, d, hh, mm, ss, frac, offset] = m;
  const ms = frac ? Number(frac.slice(0, 3).padEnd(3, "0")) : 0;
  const base = Date.UTC(+y, +mo - 1, +d, +hh, +mm, ss ? +ss : 0, ms);
  if (Number.isNaN(base)) throw new TimeError(`несуществующая дата «${value}»`);
  if (!offset) {
    // Наивное время: трактуем как локальное (системная таймзона).
    return new Date(new Date(+y, +mo - 1, +d, +hh, +mm, ss ? +ss : 0, ms).getTime());
  }
  if (offset === "Z" || offset === "z") return new Date(base);
  const sign = offset[0] === "-" ? -1 : 1;
  const digits = offset.slice(1).replace(":", "");
  const offMinutes = sign * (Number(digits.slice(0, 2)) * 60 + Number(digits.slice(2, 4)));
  return new Date(base - offMinutes * 60_000);
}

/** Длительность `<целое><s|m|h|d>`. 0s допустимо, отрицательные и дробные — нет. */
export function parseDuration(value: string): number {
  const raw = String(value ?? "").trim();
  const m = DURATION_RE.exec(raw);
  if (!m) {
    throw new TimeError(
      `некорректная длительность «${value}»: формат <число><s|m|h|d>, например 45m, 2h, 0s`,
    );
  }
  const amount = Number(m[1]);
  const unit = m[2] as keyof typeof UNIT_MS;
  if (!Number.isFinite(amount)) throw new TimeError(`некорректная длительность «${value}»`);
  return amount * UNIT_MS[unit];
}

export function formatDuration(ms: number): string {
  const abs = Math.abs(ms);
  if (abs < 1_000) return "0s";
  const units: Array<[string, number]> = [
    ["d", UNIT_MS.d],
    ["h", UNIT_MS.h],
    ["m", UNIT_MS.m],
    ["s", UNIT_MS.s],
  ];
  const out: string[] = [];
  let rest = Math.round(abs / 1_000) * 1_000;
  for (const [name, size] of units) {
    const n = Math.floor(rest / size);
    if (n > 0) {
      out.push(`${n}${name}`);
      rest -= n * size;
    }
    if (out.length === 2) break;
  }
  return out.join(" ") || "0s";
}

export type ReminderDueInput = {
  at?: string | null;
  in?: string | null;
  now: Date;
};

/**
 * Ровно одно из полей `at` / `in`. Правило валидации одно на оба поля
 * (фикс замечания P1-10): `due_at >= now`. Поэтому `in: "0s"` разрешён
 * (срабатывает немедленно), а прошедший `at` отклоняется.
 */
export function parseReminderDue(input: ReminderDueInput): Date {
  const hasAt = input.at !== undefined && input.at !== null && String(input.at).length > 0;
  const hasIn = input.in !== undefined && input.in !== null && String(input.in).length > 0;
  if (hasAt === hasIn) {
    throw new TimeError(
      hasAt
        ? "укажите ровно одно из полей: at (ISO 8601) либо in (длительность)"
        : "требуется at (абсолютное время) либо in (длительность через запятую не принимается)",
    );
  }
  const due = hasIn
    ? new Date(input.now.getTime() + parseDuration(String(input.in)))
    : parseUtc(String(input.at));
  if (due.getTime() < input.now.getTime()) {
    throw new TimeError(
      `время срабатывания в прошлом (${formatUtc(due)}); at должен быть не раньше текущего момента`,
    );
  }
  return due;
}

/** Промежуток, в пределах которого напоминание считается «сработавшим вовремя». */
export const MISFIRE_GRACE_MS = 60_000;

export function isMisfire(dueAt: Date, now: Date): boolean {
  return now.getTime() - dueAt.getTime() > MISFIRE_GRACE_MS;
}

export function formatLocal(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, {
    day: "2-digit",
    month: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}
