"use client";
import { useEffect, useState, useRef } from "react";
import {
  AlarmClock,
  Bell,
  BookOpen,
  CalendarDays,
  Check,
  CheckCircle2,
  Clock3,
  Coffee,
  Dumbbell,
  Ellipsis,
  History,
  Plus,
  Settings,
  ShoppingBag,
  Timer,
  Video,
  X,
  CircleSlash,
  Activity,
  AlertCircle,
} from "lucide-react";
import { sync } from "./actions";
import type { Workspace, Reminder } from "@/db/schema";

const labels: Record<string, string> = {
  add: "Создано",
  done: "Завершено",
  cancel: "Отменено",
  snooze: "Отложено",
  notified: "Наступило время",
  sent: "Отправлено",
  dead: "Ошибка доставки",
};
const tabs = ["Активные", "Завершённые", "Журнал"];
const pad = (n: number) => String(n).padStart(2, "0");
const time = (d: Date) => `${pad(d.getHours())}:${pad(d.getMinutes())}`;
const inputDate = (ms: number) => {
  const d = new Date(ms);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${time(d)}`;
};
function dateLabel(d: Date, now: Date) {
  const tomorrow = new Date(now);
  tomorrow.setDate(now.getDate() + 1);
  return d.toDateString() === now.toDateString()
    ? "Сегодня"
    : d.toDateString() === tomorrow.toDateString()
      ? "Завтра"
      : d.toLocaleDateString("ru", {
          day: "numeric",
          month: "long",
          year: d.getFullYear() !== now.getFullYear() ? "numeric" : undefined,
        });
}
function relative(ms: number) {
  const mins = Math.ceil(ms / 60000);
  if (mins <= 0) return "Пора";
  if (mins >= 1440) return `через ${Math.floor(mins / 1440)} д.`;
  return (
    "через " +
    [
      mins >= 60 ? `${Math.floor(mins / 60)} ч` : "",
      mins % 60 ? `${mins % 60} мин` : "",
    ]
      .filter(Boolean)
      .join(" ")
  );
}
function symbol(text: string) {
  const [Icon, color] = /кофе|чай|перерыв|обед/i.test(text)
    ? ([Coffee, "orange"] as const)
    : /звон|встреч|команд/i.test(text)
      ? ([Video, "blue"] as const)
      : /магаз|заказ|купить|покуп/i.test(text)
        ? ([ShoppingBag, "pink"] as const)
        : /зал|тренир|спорт|бег/i.test(text)
          ? ([Dumbbell, "mint"] as const)
          : /книг|чита/i.test(text)
            ? ([BookOpen, "yellow"] as const)
            : ([Bell, "purple"] as const);
  return (
    <span className={"symbol " + color}>
      <Icon size={22} />
    </span>
  );
}
function Logo() {
  return (
    <svg width="39" height="36" viewBox="0 0 26 24" fill="none" aria-hidden>
      <path
        fill="#7655ec"
        d="M12 2h2v5h-2zM10 0h6v3h-6zM5 5h16v2h2v3h3v8h-3v2h-2v2H5v-2H3v-2H0v-8h3V7h2z"
      />
      <path fill="#352365" d="M7 9h12v2h1v6h-2v1H8v-1H6v-6h1z" />
      <path fill="#fff" d="M9 12h2v3H9zm6 0h2v3h-2z" />
      <path fill="#bcaeff" d="M5 7h5v1H5zM1 11h1v4H1z" />
    </svg>
  );
}
export default function Home() {
  const [now, setNow] = useState<Date>();
  const [workspace, setWorkspace] = useState<Workspace>();
  const [local, setLocal] = useState(false);
  const [tab, setTab] = useState(0);
  const [modal, setModal] = useState("");
  const [selected, setSelected] = useState<Reminder>();
  const [menu, setMenu] = useState(0);
  const [date, setDate] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [notify, setNotify] = useState(false);
  const [seconds, setSeconds] = useState(true);
  const token = useRef("");
  const running = useRef(false);
  const seen = useRef(new Set<string>());
  async function run(task: Parameters<typeof sync>[0], silent = false) {
    if (running.current) return;
    running.current = true;
    if (!silent) setBusy(true);
    try {
      const result = await sync(task, token.current);
      setLocal(result.local);
      if (!result.data) {
        setError(result.error || "Ошибка");
        if (result.error === "Введите токен доступа") setModal("login");
        return;
      }
      setWorkspace(result.data);
      setError("");
      if (!silent) {
        setModal("");
        setMenu(0);
        if (task.method === "add") setTab(0);
      }
    } catch {
      setError("Нет соединения с сервером");
    } finally {
      running.current = false;
      setBusy(false);
    }
  }
  useEffect(() => {
    setNow(new Date());
    setSeconds(localStorage.seconds !== "off");
    setNotify(
      localStorage.alerts === "on" &&
        "Notification" in window &&
        Notification.permission === "granted",
    );
    run({ method: "list" });
    const clock = setInterval(() => setNow(new Date()), 1000);
    const poll = setInterval(() => {
      if (
        document.visibilityState === "visible" &&
        document.querySelector("dialog") === null
      )
        run({ method: "list" }, true);
    }, 10000);
    const close = () => setMenu(0);
    const key = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        close();
        setModal("");
      }
    };
    document.addEventListener("click", close);
    document.addEventListener("keydown", key);
    return () => {
      clearInterval(clock);
      clearInterval(poll);
      document.removeEventListener("click", close);
      document.removeEventListener("keydown", key);
    };
  }, []);
  const active = (workspace?.items ?? [])
    .filter((i) => ["pending", "notified"].includes(i.status))
    .sort((a, b) => Date.parse(a.due) - Date.parse(b.due));
  useEffect(() => {
    if (!now || !notify) return;
    for (const i of active) {
      const key = i.id + i.due;
      if (Date.parse(i.due) <= +now && !seen.current.has(key)) {
        seen.current.add(key);
        try {
          new Notification("assistantd", { body: i.text, tag: key });
        } catch {
          setNotify(false);
        }
      }
    }
  }, [now, notify, active]);
  const done =
    workspace?.items.filter((i) => i.status === "done").reverse() ?? [];
  function open(type: string, item?: Reminder) {
    setSelected(item);
    setMenu(0);
    setError("");
    setDate(inputDate(Date.now() + 3600000));
    setModal(type);
  }
  const warn = error && (
    <div className="warning">
      <AlertCircle size={18} />
      {error}
    </div>
  );
  return (
    <>
      <header>
        <div className="wrap bar">
          <div className="brand">
            <Logo />
            assistantd
          </div>
          <div className="tools">
            <span
              className={"status " + (!workspace ? "offline" : "")}
              title={local ? "Unix-сокет" : "Демонстрационный режим"}
            >
              <i />
              {workspace
                ? local
                  ? "Демон активен"
                  : "Система активна"
                : "Подключение"}
            </span>
            <button
              className="icon"
              aria-label="Настройки"
              onClick={() => open("settings")}
            >
              <Settings size={22} />
            </button>
          </div>
        </div>
      </header>
      <main className="wrap">
        <section className="hero">
          <div className="clock">
            {now ? time(now) : "--:--"}
            {seconds && <small>{now ? pad(now.getSeconds()) : "--"}</small>}
          </div>
          <div className="date">
            {now?.toLocaleDateString("ru", {
              weekday: "long",
              day: "numeric",
              month: "long",
            })}
          </div>
        </section>
        <div className="heading">
          <h1>Напоминания</h1>
          <button className="primary" onClick={() => open("add")}>
            <Plus size={20} />
            Добавить
          </button>
        </div>
        <nav>
          {tabs.map((t, n) => {
            const Icon = [Bell, CheckCircle2, History][n];
            return (
              <button
                key={t}
                className={tab === n ? "current" : ""}
                onClick={() => setTab(n)}
              >
                <Icon size={18} />
                {t}
                {!n && <b>{active.length}</b>}
              </button>
            );
          })}
        </nav>
        {!modal && warn}
        <section className="list">
          {!workspace || !now ? (
            <div className="empty">
              {error ? (
                <button onClick={() => run({ method: "list" })}>
                  Повторить подключение
                </button>
              ) : (
                "Подключение…"
              )}
            </div>
          ) : tab === 2 ? (
            workspace.events.length ? (
              workspace.events.map((ev, n) => (
                <article key={n}>
                  <span className="symbol purple">
                    <Activity />
                  </span>
                  <div className="info">
                    <strong>
                      {labels[ev.event]} · №{ev.reminder}
                    </strong>
                    <span>
                      {workspace.items.find((i) => i.id === ev.reminder)?.text}
                    </span>
                  </div>
                  <span className="when">
                    {new Date(ev.occurred).toLocaleString("ru")}
                  </span>
                </article>
              ))
            ) : (
              <div className="empty">Журнал пока пуст</div>
            )
          ) : (tab ? done : active).length ? (
            (tab ? done : active).map((i) => {
              const due = new Date(i.due);
              const diff = +due - +now;
              return (
                <article key={i.id} className={menu === i.id ? "raised" : ""}>
                  {symbol(i.text)}
                  <div className="info">
                    <strong>{i.text}</strong>
                    <span>
                      <Clock3 size={15} />
                      {dateLabel(due, now)}, {time(due)}
                      {i.snooze_count > 0 && (
                        <Timer size={15} aria-label="Отложено" />
                      )}
                    </span>
                  </div>
                  {tab ? (
                    <span className="complete">
                      <CheckCircle2 size={18} />
                      Готово
                    </span>
                  ) : (
                    <>
                      <span className={"when " + (diff <= 0 ? "due" : "")}>
                        {relative(diff)}
                      </span>
                      <div className="actions">
                        <button
                          className="check"
                          aria-label={"Завершить: " + i.text}
                          title="Завершить"
                          disabled={busy}
                          onClick={() => run({ method: "done", id: i.id })}
                        >
                          <Check size={18} />
                        </button>
                        <button
                          className="icon more"
                          aria-label="Другие действия"
                          onClick={(e) => {
                            e.stopPropagation();
                            setMenu(menu === i.id ? 0 : i.id);
                          }}
                        >
                          <Ellipsis size={21} />
                        </button>
                        {menu === i.id && (
                          <div className="menu">
                            <button onClick={() => open("snooze", i)}>
                              <AlarmClock />
                              Отложить
                            </button>
                            <button onClick={() => open("cancel", i)}>
                              <CircleSlash />
                              Отменить
                            </button>
                          </div>
                        )}
                      </div>
                    </>
                  )}
                </article>
              );
            })
          ) : (
            <div className="empty">
              {tab ? "Завершённых напоминаний нет" : "Нет активных напоминаний"}
            </div>
          )}
        </section>
        <footer>
          {local ? "Локальный демон · Unix-сокет" : "Демонстрационный режим"}
        </footer>
      </main>
      {modal && (
        <div
          className="overlay"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) setModal("");
          }}
        >
          <dialog open aria-modal="true">
            <div className="heading">
              <h2>
                {
                  {
                    add: "Новое напоминание",
                    settings: "Настройки",
                    snooze: "Отложить",
                    cancel: "Отменить напоминание?",
                    login: "Доступ к assistantd",
                  }[modal]
                }
              </h2>
              <button
                className="icon"
                aria-label="Закрыть"
                onClick={() => setModal("")}
              >
                <X />
              </button>
            </div>
            {selected && <p>{selected.text}</p>}
            {modal === "add" && (
              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  run({
                    method: "add",
                    text: String(new FormData(e.currentTarget).get("text")),
                    at: new Date(date).toISOString(),
                  });
                }}
              >
                <label>
                  О чём напомнить?
                  <input
                    autoFocus
                    name="text"
                    placeholder="Текст напоминания"
                    required
                    maxLength={500}
                  />
                </label>
                <label>
                  <span>
                    <CalendarDays size={17} />
                    Дата и время
                  </span>
                  <input
                    type="datetime-local"
                    value={date}
                    onChange={(e) => setDate(e.target.value)}
                    required
                  />
                </label>
                <div className="options">
                  {[5, 15, 30, 60].map((m) => (
                    <button
                      type="button"
                      key={m}
                      onClick={() =>
                        setDate(
                          inputDate(
                            Math.ceil(Date.now() / 60000) * 60000 + m * 60000,
                          ),
                        )
                      }
                    >
                      +{m === 60 ? "1 ч" : m + " мин"}
                    </button>
                  ))}
                </div>
                <button className="primary" disabled={busy}>
                  Создать напоминание
                </button>
              </form>
            )}
            {modal === "login" && (
              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  token.current = String(
                    new FormData(e.currentTarget).get("token"),
                  );
                  run({ method: "list" });
                }}
              >
                <input
                  type="password"
                  autoFocus
                  name="token"
                  required
                  placeholder="Токен"
                />
                <button className="primary">Подключиться</button>
              </form>
            )}
            {modal === "cancel" && (
              <button
                className="primary danger"
                disabled={busy}
                onClick={() => run({ method: "cancel", id: selected?.id })}
              >
                Отменить напоминание
              </button>
            )}
            {modal === "snooze" && (
              <div className="options">
                {[5, 15, 30, 60, 1440].map((m) => (
                  <button
                    key={m}
                    disabled={busy}
                    onClick={() =>
                      run({ method: "snooze", minutes: m, id: selected?.id })
                    }
                  >
                    {m === 1440 ? "Сутки" : m === 60 ? "1 ч" : m + " мин"}
                  </button>
                ))}
              </div>
            )}
            {modal === "settings" && (
              <>
                <p>
                  {local
                    ? "Источник данных: локальный демон assistantd."
                    : "Демонстрационный режим. Напоминания сохраняются отдельно от локального демона."}
                </p>
                <label className="toggle">
                  Показывать секунды
                  <input
                    type="checkbox"
                    checked={seconds}
                    onChange={() => {
                      localStorage.seconds = seconds ? "off" : "on";
                      setSeconds(!seconds);
                    }}
                  />
                </label>
                <label className="toggle">
                  Уведомления браузера
                  <input
                    type="checkbox"
                    checked={notify}
                    onChange={async () => {
                      if (
                        !notify &&
                        (!("Notification" in window) ||
                          (await Notification.requestPermission()) !==
                            "granted")
                      ) {
                        setError(
                          "Уведомления недоступны. Проверьте разрешения браузера.",
                        );
                        return;
                      }
                      localStorage.alerts = notify ? "off" : "on";
                      setNotify(!notify);
                    }}
                  />
                </label>
                <p>
                  Уведомления браузера работают при открытой вкладке. Часовой
                  пояс: {Intl.DateTimeFormat().resolvedOptions().timeZone}.
                </p>
              </>
            )}
            {warn}
          </dialog>
        </div>
      )}
    </>
  );
}
