import { create } from "zustand";
import { createJSONStorage, persist } from "zustand/middleware";
import {
  clampSettings,
  DEFAULT_SETTINGS,
  phaseDurationMs,
  todayKey,
  type LastEvent,
  type Phase,
  type Settings,
  type Task,
} from "@/lib/pomodoro/model";

type Status = "idle" | "running" | "paused";

type PomodoroState = {
  phase: Phase;
  status: Status;
  endsAt: number | null;
  remainingMs: number;
  round: number;
  completedToday: number;
  todayKey: string;
  days: Record<string, number>;
  settings: Settings;
  tasks: Task[];
  activeTaskId: string | null;
  eventSeq: number;
  lastEvent: LastEvent | null;
  toggle: () => void;
  reset: () => void;
  skip: () => void;
  tick: () => void;
  selectPhase: (phase: Phase) => void;
  setSettings: (patch: Partial<Settings>) => void;
  addTask: (title: string) => void;
  toggleTask: (id: string) => void;
  removeTask: (id: string) => void;
  setActiveTask: (id: string) => void;
};

function freshRemaining(phase: Phase, settings: Settings) {
  return phaseDurationMs(phase, settings);
}

function nextPhase(phase: Phase, round: number, rounds: number): { phase: Phase; round: number } {
  if (phase === "focus") {
    return { phase: round >= rounds ? "long" : "short", round };
  }
  if (phase === "long") return { phase: "focus", round: 0 };
  return { phase: "focus", round };
}

function pruneDays(days: Record<string, number>) {
  const cutoff = new Date();
  cutoff.setDate(cutoff.getDate() - 21);
  const min = todayKey(cutoff);
  const next: Record<string, number> = {};
  for (const [key, count] of Object.entries(days)) {
    if (key >= min && count > 0) next[key] = count;
  }
  return next;
}

const memoryStorage = {
  getItem: () => null,
  setItem: () => undefined,
  removeItem: () => undefined,
};

export const usePomodoro = create<PomodoroState>()(
  persist(
    (set, get) => ({
      phase: "focus",
      status: "idle",
      endsAt: null,
      remainingMs: freshRemaining("focus", DEFAULT_SETTINGS),
      round: 0,
      completedToday: 0,
      todayKey: "",
      days: {},
      settings: DEFAULT_SETTINGS,
      tasks: [],
      activeTaskId: null,
      eventSeq: 0,
      lastEvent: null,

      toggle: () => {
        const state = get();
        if (state.status === "running") {
          const remainingMs = Math.max(0, (state.endsAt ?? Date.now()) - Date.now());
          set({ status: "paused", endsAt: null, remainingMs });
          return;
        }
        const remainingMs =
          state.remainingMs > 0 ? state.remainingMs : freshRemaining(state.phase, state.settings);
        set({ status: "running", remainingMs, endsAt: Date.now() + remainingMs });
      },

      reset: () => {
        const state = get();
        set({
          status: "idle",
          endsAt: null,
          remainingMs: freshRemaining(state.phase, state.settings),
        });
      },

      skip: () => {
        advance(set, get, false);
      },

      tick: () => {
        const state = get();
        if (state.status !== "running" || state.endsAt == null) return;
        const left = state.endsAt - Date.now();
        if (left > 0) {
          set({ remainingMs: left });
          return;
        }
        advance(set, get, true);
      },

      selectPhase: (phase) => {
        const state = get();
        if (state.status === "running") return;
        set({
          phase,
          status: "idle",
          endsAt: null,
          remainingMs: freshRemaining(phase, state.settings),
        });
      },

      setSettings: (patch) => {
        const state = get();
        const settings = clampSettings({ ...state.settings, ...patch });
        const full = freshRemaining(state.phase, settings);
        let round = state.round;
        if (round > settings.rounds) round = settings.rounds;
        if (state.status === "idle") {
          set({ settings, round, remainingMs: full, endsAt: null });
          return;
        }
        if (state.status === "paused") {
          set({ settings, round, remainingMs: Math.min(state.remainingMs, full) });
          return;
        }
        const left = state.endsAt == null ? state.remainingMs : state.endsAt - Date.now();
        if (left > full) {
          set({ settings, round, remainingMs: full, endsAt: Date.now() + full });
          return;
        }
        set({ settings, round });
      },

      addTask: (title) => {
        const clean = title.trim().slice(0, 80);
        if (!clean) return;
        const task: Task = {
          id: crypto.randomUUID(),
          title: clean,
          done: false,
          pomodoros: 0,
        };
        const state = get();
        set({
          tasks: [task, ...state.tasks].slice(0, 40),
          activeTaskId: state.activeTaskId ?? task.id,
        });
      },

      toggleTask: (id) => {
        const state = get();
        const tasks = state.tasks.map((task) =>
          task.id === id ? { ...task, done: !task.done } : task,
        );
        const task = tasks.find((item) => item.id === id);
        let activeTaskId = state.activeTaskId;
        if (task?.done && activeTaskId === id) activeTaskId = null;
        set({ tasks, activeTaskId });
      },

      removeTask: (id) => {
        const state = get();
        set({
          tasks: state.tasks.filter((task) => task.id !== id),
          activeTaskId: state.activeTaskId === id ? null : state.activeTaskId,
        });
      },

      setActiveTask: (id) => {
        const state = get();
        const task = state.tasks.find((item) => item.id === id);
        if (!task || task.done) return;
        set({ activeTaskId: state.activeTaskId === id ? null : id });
      },
    }),
    {
      name: "kairo",
      skipHydration: true,
      storage: createJSONStorage(() =>
        typeof window === "undefined" ? memoryStorage : localStorage,
      ),
      partialize: (state) => ({
        phase: state.phase,
        status: state.status,
        endsAt: state.endsAt,
        remainingMs: state.remainingMs,
        round: state.round,
        completedToday: state.completedToday,
        todayKey: state.todayKey,
        days: state.days,
        settings: state.settings,
        tasks: state.tasks,
        activeTaskId: state.activeTaskId,
      }),
      onRehydrateStorage: () => (state) => {
        if (!state) return;
        const key = todayKey(new Date());
        if (state.todayKey !== key) {
          state.completedToday = 0;
          state.todayKey = key;
        }
        state.settings = clampSettings(state.settings ?? DEFAULT_SETTINGS);
        if (state.status === "running" && state.endsAt) {
          const left = state.endsAt - Date.now();
          if (left > 0) state.remainingMs = left;
        }
      },
    },
  ),
);

function advance(
  set: (partial: Partial<PomodoroState>) => void,
  get: () => PomodoroState,
  countFocus: boolean,
) {
  const state = get();
  const key = todayKey(new Date());
  let completedToday = state.todayKey === key ? state.completedToday : 0;
  let days = state.days;
  let tasks = state.tasks;
  let round = state.round;
  const counted = countFocus && state.phase === "focus";

  if (counted) {
    completedToday += 1;
    round += 1;
    days = pruneDays({ ...days, [key]: (days[key] ?? 0) + 1 });
    if (state.activeTaskId) {
      tasks = tasks.map((task) =>
        task.id === state.activeTaskId ? { ...task, pomodoros: task.pomodoros + 1 } : task,
      );
    }
  }

  const upcoming = nextPhase(state.phase, round, state.settings.rounds);
  const remainingMs = freshRemaining(upcoming.phase, state.settings);
  const auto = state.settings.autoStart;
  const eventSeq = state.eventSeq + 1;
  set({
    phase: upcoming.phase,
    round: upcoming.round,
    completedToday,
    todayKey: key,
    days,
    tasks,
    remainingMs,
    status: auto ? "running" : "idle",
    endsAt: auto ? Date.now() + remainingMs : null,
    eventSeq,
    lastEvent: {
      id: eventSeq,
      kind: countFocus ? "complete" : "skip",
      finished: state.phase,
      next: upcoming.phase,
      counted,
    },
  });
}

declare global {
  interface Window {
    __kairo?: typeof usePomodoro;
  }
}

if (import.meta.env.DEV && typeof window !== "undefined") {
  window.__kairo = usePomodoro;
}
