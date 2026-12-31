export type Phase = "focus" | "short" | "long";

export const PHASES: Phase[] = ["focus", "short", "long"];

export function phaseLabel(phase: Phase) {
  if (phase === "focus") return "Focus";
  if (phase === "short") return "Short break";
  return "Long break";
}

export function phaseShort(phase: Phase) {
  if (phase === "focus") return "Focus";
  if (phase === "short") return "Short";
  return "Long";
}

export type Settings = {
  focusMin: number;
  shortMin: number;
  longMin: number;
  rounds: number;
  sound: boolean;
  autoStart: boolean;
  notify: boolean;
};

export const DEFAULT_SETTINGS: Settings = {
  focusMin: 25,
  shortMin: 5,
  longMin: 15,
  rounds: 4,
  sound: true,
  autoStart: false,
  notify: false,
};

function clamp(n: number, min: number, max: number) {
  if (!Number.isFinite(n)) return min;
  return Math.min(max, Math.max(min, Math.round(n)));
}

export function clampSettings(input: Settings): Settings {
  return {
    focusMin: clamp(input.focusMin, 1, 90),
    shortMin: clamp(input.shortMin, 1, 30),
    longMin: clamp(input.longMin, 1, 45),
    rounds: clamp(input.rounds, 2, 8),
    sound: Boolean(input.sound),
    autoStart: Boolean(input.autoStart),
    notify: Boolean(input.notify),
  };
}

export function phaseMinutes(phase: Phase, settings: Settings) {
  if (phase === "focus") return settings.focusMin;
  if (phase === "short") return settings.shortMin;
  return settings.longMin;
}

export function phaseDurationMs(phase: Phase, settings: Settings) {
  return phaseMinutes(phase, settings) * 60_000;
}

export function formatMs(ms: number) {
  const total = Math.max(0, Math.ceil(ms / 1000));
  const m = Math.floor(total / 60);
  const s = total % 60;
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

export function todayKey(d: Date) {
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}

export type Task = {
  id: string;
  title: string;
  done: boolean;
  pomodoros: number;
};

export type LastEvent = {
  id: number;
  kind: "complete" | "skip";
  finished: Phase;
  next: Phase;
  counted: boolean;
};

export function eventMessage(event: LastEvent, autoStart: boolean) {
  const next = phaseLabel(event.next);
  if (event.kind === "skip") {
    return autoStart ? `Skipped. ${next} started.` : `Skipped. ${next} is ready.`;
  }
  if (event.finished === "focus") {
    if (event.next === "long") {
      return autoStart
        ? "Session set complete. Long break started."
        : "Session set complete. Long break is ready.";
    }
    return autoStart ? "Focus complete. Break started." : "Focus complete. A short break is ready.";
  }
  if (event.finished === "short") {
    return autoStart ? "Break over. Focus started." : "Break over. Ready to focus.";
  }
  return autoStart ? "Long break over. Focus started." : "Long break over. Ready when you are.";
}

export function notifyCopy(event: LastEvent) {
  if (event.finished === "focus") {
    return {
      title: "Focus complete",
      body: event.next === "long" ? "Time for a long break." : "Time for a short break.",
    };
  }
  if (event.finished === "short") {
    return { title: "Break over", body: "Ready to focus again." };
  }
  return { title: "Long break over", body: "Ready when you are." };
}

export const PRESETS: {
  id: string;
  label: string;
  patch: Pick<Settings, "focusMin" | "shortMin" | "longMin" | "rounds">;
}[] = [
  { id: "classic", label: "Classic", patch: { focusMin: 25, shortMin: 5, longMin: 15, rounds: 4 } },
  { id: "deep", label: "Deep work", patch: { focusMin: 50, shortMin: 10, longMin: 20, rounds: 3 } },
  { id: "sprint", label: "Sprint", patch: { focusMin: 15, shortMin: 3, longMin: 10, rounds: 4 } },
];
