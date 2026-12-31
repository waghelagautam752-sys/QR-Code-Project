import * as Dialog from "@radix-ui/react-dialog";
import * as Switch from "@radix-ui/react-switch";
import { Minus, Plus, Settings, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { PRESETS } from "@/lib/pomodoro/model";
import { usePomodoro } from "@/lib/pomodoro/store";
import { requestNotify } from "@/lib/pomodoro/audio";
import { cn } from "@/lib/utils";

export function SettingsDialog() {
  const settings = usePomodoro((state) => state.settings);
  const setSettings = usePomodoro((state) => state.setSettings);

  return (
    <Dialog.Root>
      <Dialog.Trigger asChild>
        <Button variant="ghost" size="icon" aria-label="Settings">
          <Settings className="size-5" strokeWidth={1.75} />
        </Button>
      </Dialog.Trigger>
      <Dialog.Portal>
        <Dialog.Overlay className="dialog-overlay" />
        <Dialog.Content className="dialog-panel rounded-2xl border border-line bg-surface p-6 shadow-panel">
          <div className="flex items-start justify-between gap-4">
            <div>
              <Dialog.Title className="font-display text-2xl tracking-tight text-ink">
                Settings
              </Dialog.Title>
              <Dialog.Description className="mt-1 text-sm text-pretty text-muted">
                Changes apply to the next interval, unless this one is still waiting.
              </Dialog.Description>
            </div>
            <Dialog.Close asChild>
              <Button variant="ghost" size="icon" aria-label="Close settings">
                <X className="size-5" strokeWidth={1.75} />
              </Button>
            </Dialog.Close>
          </div>

          <div className="mt-5 flex flex-wrap gap-2">
            {PRESETS.map((preset) => {
              const active =
                settings.focusMin === preset.patch.focusMin &&
                settings.shortMin === preset.patch.shortMin &&
                settings.longMin === preset.patch.longMin &&
                settings.rounds === preset.patch.rounds;
              return (
                <button
                  key={preset.id}
                  type="button"
                  onClick={() => setSettings(preset.patch)}
                  className={cn(
                    "pressable h-11 rounded-full border px-4 text-sm font-medium",
                    active
                      ? "border-ring bg-elevated text-ink"
                      : "border-line text-muted hover:bg-elevated hover:text-ink",
                  )}
                  aria-pressed={active}
                >
                  {preset.label}
                </button>
              );
            })}
          </div>

          <div className="mt-4">
            <Stepper
              label="Focus"
              value={settings.focusMin}
              min={1}
              max={90}
              suffix="min"
              onChange={(focusMin) => setSettings({ focusMin })}
            />
            <Stepper
              label="Short break"
              value={settings.shortMin}
              min={1}
              max={30}
              suffix="min"
              onChange={(shortMin) => setSettings({ shortMin })}
            />
            <Stepper
              label="Long break"
              value={settings.longMin}
              min={1}
              max={45}
              suffix="min"
              onChange={(longMin) => setSettings({ longMin })}
            />
            <Stepper
              label="Sessions before long break"
              value={settings.rounds}
              min={2}
              max={8}
              onChange={(rounds) => setSettings({ rounds })}
            />
          </div>

          <div className="mt-4 border-t border-line pt-2">
            <ToggleRow
              label="Sound"
              description="A soft chime when an interval ends."
              checked={settings.sound}
              onCheckedChange={(sound) => setSettings({ sound })}
            />
            <ToggleRow
              label="Auto-start next"
              description="Begin the following interval on its own."
              checked={settings.autoStart}
              onCheckedChange={(autoStart) => setSettings({ autoStart })}
            />
            <ToggleRow
              label="Notifications"
              description="A browser notice when an interval ends."
              checked={settings.notify}
              onCheckedChange={(notify) => {
                setSettings({ notify });
                if (notify) requestNotify();
              }}
            />
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

function Stepper({
  label,
  value,
  min,
  max,
  suffix,
  onChange,
}: {
  label: string;
  value: number;
  min: number;
  max: number;
  suffix?: string;
  onChange: (value: number) => void;
}) {
  return (
    <div className="flex items-center justify-between gap-4 border-b border-line py-3">
      <p className="text-sm text-ink">{label}</p>
      <div className="flex items-center gap-2">
        <Button
          variant="secondary"
          size="icon"
          aria-label={`Decrease ${label}`}
          disabled={value <= min}
          onClick={() => onChange(value - 1)}
        >
          <Minus className="size-4" strokeWidth={1.75} />
        </Button>
        <span className="w-16 text-center text-sm tabular-nums text-ink">
          {value}
          {suffix ? <span className="text-subtle"> {suffix}</span> : null}
        </span>
        <Button
          variant="secondary"
          size="icon"
          aria-label={`Increase ${label}`}
          disabled={value >= max}
          onClick={() => onChange(value + 1)}
        >
          <Plus className="size-4" strokeWidth={1.75} />
        </Button>
      </div>
    </div>
  );
}

function ToggleRow({
  label,
  description,
  checked,
  onCheckedChange,
}: {
  label: string;
  description: string;
  checked: boolean;
  onCheckedChange: (checked: boolean) => void;
}) {
  const id = label.toLowerCase().replace(/\s+/g, "-");
  return (
    <div className="flex items-center justify-between gap-4 py-3">
      <div>
        <label htmlFor={id} className="text-sm text-ink">
          {label}
        </label>
        <p className="text-sm text-pretty text-subtle">{description}</p>
      </div>
      <Switch.Root
        id={id}
        checked={checked}
        onCheckedChange={onCheckedChange}
        className="pressable relative h-7 w-12 shrink-0 rounded-full bg-line focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-surface focus-visible:outline-none data-[state=checked]:bg-ring"
      >
        <Switch.Thumb className="pointer-events-none block size-5 translate-x-1 translate-y-1 rounded-full bg-ink transition-transform duration-150 data-[state=checked]:translate-x-6" />
      </Switch.Root>
    </div>
  );
}
