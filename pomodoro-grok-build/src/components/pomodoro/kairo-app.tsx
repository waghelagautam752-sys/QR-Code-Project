import { useEffect, useRef, useState } from "react";
import { Check, Pause, Play, Plus, RotateCcw, SkipForward, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { SettingsDialog } from "@/components/pomodoro/settings-dialog";
import { chime, notify, primeAudio, requestNotify } from "@/lib/pomodoro/audio";
import {
  eventMessage,
  formatMs,
  notifyCopy,
  PHASES,
  phaseDurationMs,
  phaseLabel,
  phaseShort,
  todayKey,
} from "@/lib/pomodoro/model";
import { usePomodoro } from "@/lib/pomodoro/store";
import { cn } from "@/lib/utils";

const RADIUS = 44;
const CIRC = 2 * Math.PI * RADIUS;

export function KairoApp() {
  const phase = usePomodoro((state) => state.phase);
  const status = usePomodoro((state) => state.status);
  const remainingMs = usePomodoro((state) => state.remainingMs);
  const round = usePomodoro((state) => state.round);
  const completedToday = usePomodoro((state) => state.completedToday);
  const settings = usePomodoro((state) => state.settings);
  const tasks = usePomodoro((state) => state.tasks);
  const activeTaskId = usePomodoro((state) => state.activeTaskId);
  const days = usePomodoro((state) => state.days);
  const [note, setNote] = useState<string | null>(null);
  const [draft, setDraft] = useState("");

  useEffect(() => {
    void usePomodoro.persist.rehydrate();
  }, []);

  useEffect(() => {
    if (status !== "running") return;
    const id = window.setInterval(() => usePomodoro.getState().tick(), 200);
    usePomodoro.getState().tick();
    return () => window.clearInterval(id);
  }, [status]);

  useEffect(() => {
    if (status !== "running") return;
    let lock: WakeLockSentinel | null = null;
    let cancelled = false;
    void navigator.wakeLock
      ?.request("screen")
      .then((sentinel) => {
        if (cancelled) void sentinel.release();
        else lock = sentinel;
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
      void lock?.release().catch(() => undefined);
    };
  }, [status]);

  useEffect(() => {
    let lastId = usePomodoro.getState().lastEvent?.id ?? 0;
    return usePomodoro.subscribe((state) => {
      const event = state.lastEvent;
      if (!event || event.id === lastId) return;
      lastId = event.id;
      if (event.kind === "complete") {
        if (state.settings.sound) chime();
        if (state.settings.notify) {
          const copy = notifyCopy(event);
          notify(copy.title, copy.body);
        }
      }
      setNote(eventMessage(event, state.settings.autoStart));
    });
  }, []);

  useEffect(() => {
    if (!note) return;
    const id = window.setTimeout(() => setNote(null), 4200);
    return () => window.clearTimeout(id);
  }, [note]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      const target = event.target;
      if (
        target instanceof HTMLElement &&
        (target.closest("input, textarea, [role='dialog']") || target.isContentEditable)
      ) {
        return;
      }
      const store = usePomodoro.getState();
      if (event.key === " ") {
        event.preventDefault();
        if (store.status !== "running") armSession();
        store.toggle();
      } else if (event.key === "s" || event.key === "S") {
        store.skip();
      } else if (event.key === "r" || event.key === "R") {
        store.reset();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  useEffect(() => {
    if (status === "running") {
      document.title = `${formatMs(remainingMs)} · ${phaseLabel(phase)} · Kairo`;
    } else {
      document.title = "Kairo";
    }
  }, [status, remainingMs, phase]);

  const total = phaseDurationMs(phase, settings);
  const progress = total > 0 ? Math.min(1, Math.max(0, remainingMs / total)) : 0;
  const prevProgress = useRef(progress);
  const jump = Math.abs(progress - prevProgress.current) > 0.2;
  useEffect(() => {
    prevProgress.current = progress;
  }, [progress]);

  const activeTask = tasks.find((task) => task.id === activeTaskId && !task.done);
  const running = status === "running";
  const sessionLabel =
    phase === "focus"
      ? `Session ${Math.min(round + 1, settings.rounds)} of ${settings.rounds}`
      : phaseLabel(phase);

  return (
    <main className="safe-page mx-auto flex w-full max-w-5xl flex-col px-5 sm:px-8">
      <header className="flex items-center justify-between gap-4">
        <div>
          <p className="font-display text-2xl tracking-tight text-ink">Kairo</p>
          <p className="text-sm text-subtle">Pomodoro</p>
        </div>
        <div className="flex items-center gap-2">
          <p className="text-sm tabular-nums text-muted">
            <span className="text-ink">{completedToday}</span> today
          </p>
          <SettingsDialog />
        </div>
      </header>

      <div className="mt-10 grid items-start gap-10 lg:mt-14 lg:grid-cols-[minmax(0,1fr)_22rem] lg:gap-16">
        <section className="flex flex-col items-center" aria-label="Timer">
          <div
            className="flex w-full max-w-sm rounded-full border border-line bg-surface p-1"
            role="group"
            aria-label="Interval"
          >
            {PHASES.map((item) => {
              const selected = item === phase;
              return (
                <button
                  key={item}
                  type="button"
                  className={cn(
                    "pressable h-11 flex-1 rounded-full text-sm font-medium",
                    selected ? "bg-elevated text-ink" : "text-muted hover:text-ink",
                  )}
                  aria-pressed={selected}
                  aria-label={phaseLabel(item)}
                  disabled={running}
                  onClick={() => usePomodoro.getState().selectPhase(item)}
                >
                  {phaseShort(item)}
                </button>
              );
            })}
          </div>

          <div className="relative mt-8 size-64 sm:size-72">
            <svg viewBox="0 0 100 100" className="size-full -rotate-90" aria-hidden="true">
              <circle
                cx="50"
                cy="50"
                r={RADIUS}
                fill="none"
                strokeWidth="3"
                className="stroke-line"
              />
              <circle
                cx="50"
                cy="50"
                r={RADIUS}
                fill="none"
                strokeWidth="3"
                strokeLinecap={progress > 0.985 ? "butt" : "round"}
                className={cn(
                  !jump && "ring-progress",
                  status === "paused" ? "stroke-subtle" : "stroke-ring",
                )}
                strokeDasharray={CIRC}
                strokeDashoffset={CIRC * (1 - progress)}
              />
            </svg>
            <div className="absolute inset-0 flex flex-col items-center justify-center px-8 text-center">
              <p className="text-6xl font-medium tracking-tight text-ink tabular-nums" role="timer">
                {formatMs(remainingMs)}
              </p>
              <p className="mt-1 font-display text-lg text-muted">{phaseLabel(phase)}</p>
              {activeTask ? (
                <p className="mt-1 max-w-full truncate text-sm text-subtle">{activeTask.title}</p>
              ) : null}
            </div>
          </div>

          <div className="mt-8 flex items-center gap-3">
            <Button
              variant="secondary"
              size="icon"
              aria-label="Reset timer"
              onClick={() => usePomodoro.getState().reset()}
            >
              <RotateCcw className="size-5" strokeWidth={1.75} />
            </Button>
            <Button
              size="lg"
              className="min-w-40"
              onClick={() => {
                if (!running) armSession();
                usePomodoro.getState().toggle();
              }}
            >
              {running ? (
                <>
                  <Pause className="size-5" strokeWidth={1.75} />
                  Pause
                </>
              ) : (
                <>
                  <Play className="size-5" strokeWidth={1.75} />
                  {status === "paused" ? "Resume" : "Start"}
                </>
              )}
            </Button>
            <Button
              variant="secondary"
              size="icon"
              aria-label="Skip interval"
              onClick={() => usePomodoro.getState().skip()}
            >
              <SkipForward className="size-5" strokeWidth={1.75} />
            </Button>
          </div>

          <div className="mt-6 flex flex-col items-center gap-3">
            <div className="flex items-center gap-2" aria-hidden="true">
              {Array.from({ length: settings.rounds }, (_, index) => (
                <span
                  key={index}
                  className={cn(
                    "size-2 rounded-full",
                    index < round ? "bg-ring" : "bg-line",
                  )}
                />
              ))}
            </div>
            <p className="text-sm text-muted">{sessionLabel}</p>
            <p className="min-h-5 text-sm text-subtle" aria-live="polite">
              {note}
            </p>
          </div>

          <p className="mt-4 text-xs text-subtle">Space starts or pauses · S skips · R resets</p>
        </section>

        <aside className="rounded-2xl border border-line bg-surface p-6">
          <h2 className="text-sm font-medium text-muted">Tasks</h2>
          <form
            className="mt-4 flex gap-2"
            onSubmit={(event) => {
              event.preventDefault();
              usePomodoro.getState().addTask(draft);
              setDraft("");
            }}
          >
            <label className="sr-only" htmlFor="task-title">
              Task
            </label>
            <input
              id="task-title"
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
              placeholder="Add a task"
              maxLength={80}
              autoComplete="off"
              className="h-11 min-w-0 flex-1 rounded-sm border border-line bg-elevated px-3 text-sm text-ink placeholder:text-subtle focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
            />
            <Button type="submit" variant="secondary" aria-label="Add task">
              <Plus className="size-4" strokeWidth={1.75} />
            </Button>
          </form>

          {tasks.length === 0 ? (
            <p className="mt-4 text-sm text-pretty text-subtle">
              Nothing queued. Add what you want to finish this session.
            </p>
          ) : (
            <ul className="mt-3">
              {tasks.map((task) => {
                const active = task.id === activeTaskId && !task.done;
                return (
                  <li key={task.id} className="flex items-center gap-1">
                    <button
                      type="button"
                      className="pressable flex size-11 shrink-0 items-center justify-center rounded-sm border border-line text-ink"
                      aria-label={task.done ? `Mark not done: ${task.title}` : `Mark done: ${task.title}`}
                      aria-pressed={task.done}
                      onClick={() => usePomodoro.getState().toggleTask(task.id)}
                    >
                      {task.done ? <Check className="size-4" strokeWidth={1.75} /> : null}
                    </button>
                    <button
                      type="button"
                      className={cn(
                        "pressable min-h-11 min-w-0 flex-1 truncate rounded-sm px-2 text-left text-sm",
                        active && "bg-elevated",
                        task.done ? "text-subtle line-through" : "text-ink",
                      )}
                      aria-pressed={active}
                      disabled={task.done}
                      onClick={() => usePomodoro.getState().setActiveTask(task.id)}
                    >
                      {task.title}
                    </button>
                    <span className="w-6 text-right text-xs tabular-nums text-subtle">
                      {task.pomodoros}
                    </span>
                    <button
                      type="button"
                      className="pressable flex size-11 shrink-0 items-center justify-center rounded-sm text-subtle hover:text-ink"
                      aria-label={`Remove ${task.title}`}
                      onClick={() => usePomodoro.getState().removeTask(task.id)}
                    >
                      <X className="size-4" strokeWidth={1.75} />
                    </button>
                  </li>
                );
              })}
            </ul>
          )}

          <WeekStrip days={days} />
        </aside>
      </div>
    </main>
  );
}

function armSession() {
  const { settings } = usePomodoro.getState();
  if (settings.sound) primeAudio();
  if (settings.notify) requestNotify();
}

function WeekStrip({ days }: { days: Record<string, number> }) {
  const [cols, setCols] = useState<{ key: string; label: string; count: number }[] | null>(null);

  useEffect(() => {
    const now = new Date();
    const next = [];
    for (let offset = 6; offset >= 0; offset -= 1) {
      const date = new Date(now);
      date.setHours(12, 0, 0, 0);
      date.setDate(date.getDate() - offset);
      const key = todayKey(date);
      next.push({
        key,
        label: new Intl.DateTimeFormat(undefined, { weekday: "narrow" }).format(date),
        count: days[key] ?? 0,
      });
    }
    setCols(next);
  }, [days]);

  const shown =
    cols ??
    Array.from({ length: 7 }, (_, index) => ({
      key: `placeholder-${index}`,
      label: "",
      count: 0,
    }));
  const max = Math.max(1, ...shown.map((col) => col.count));

  return (
    <div className="mt-6 border-t border-line pt-5">
      <h3 className="text-sm font-medium text-muted">This week</h3>
      <div className="mt-4 grid grid-cols-7 gap-2">
        {shown.map((col) => (
          <div key={col.key} className="flex flex-col items-center gap-2">
            <div className="flex h-16 w-full items-end">
              <div
                className={cn(
                  "w-full rounded-sm",
                  col.count > 0 ? "bg-ring" : "bg-line",
                )}
                style={{ height: col.count === 0 ? 4 : `${Math.max(18, (col.count / max) * 100)}%` }}
              />
            </div>
            <span className="text-xs text-subtle">{col.label || "·"}</span>
          </div>
        ))}
      </div>
      <p className="sr-only">
        {shown.map((col) => `${col.label || "day"} ${col.count}`).join(", ")}
      </p>
    </div>
  );
}
