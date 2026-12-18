import type {
  SuiteSchedule,
  SuiteScheduleRun,
} from "src/api/simulate-environments/suiteSchedules";

export const SCHEDULE_COPY = Object.freeze({
  title: "Schedules",
  subtitle:
    "Run a named suite every day or every week, pinned to one environment version. You get an email when a run's pass rate drops.",
  empty: "No schedules yet.",
  create: "New schedule",
  save: "Create schedule",
  cancel: "Cancel",
  suite: "Suite",
  noSuites: "Save a named suite first; a schedule runs one.",
  cadence: "Repeats",
  hour: "Hour (UTC)",
  weekday: "Day",
  threshold: "Alert on a drop of (points)",
  pause: "Pause",
  resume: "Resume",
  delete: "Delete schedule",
  history: "History",
  noHistory: "No scheduled runs yet.",
  paused: "Paused",
  regression: "Regression",
  loadError: "Schedules could not be loaded.",
  saveError: "The schedule could not be saved.",
});

export const WEEKDAYS = [
  "Monday",
  "Tuesday",
  "Wednesday",
  "Thursday",
  "Friday",
  "Saturday",
  "Sunday",
];

export const pad = (hour: number) => `${String(hour).padStart(2, "0")}:00 UTC`;

export function cadenceLabel(
  schedule: Pick<SuiteSchedule, "cadence" | "hour_utc" | "weekday">,
): string {
  if (schedule.cadence === "weekly") {
    return `Every ${WEEKDAYS[schedule.weekday ?? 0]} at ${pad(schedule.hour_utc)}`;
  }
  return `Daily at ${pad(schedule.hour_utc)}`;
}

export function runResultLabel(run: SuiteScheduleRun): string {
  if (run.status === "skipped") {
    return `Skipped: ${run.skip_reason || run.skip_code}`;
  }
  if (run.status === "completed") {
    return run.pass_rate == null ? "Completed" : `${run.pass_rate}% passed`;
  }
  if (run.status === "failed" && run.skip_reason) {
    return `Failed: ${run.skip_reason}`;
  }
  return run.status.charAt(0).toUpperCase() + run.status.slice(1);
}
