import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { startOfToday, startOfTomorrow } from "date-fns";
import { formatDate } from "src/utils/report-utils";
import { getDefaultTaskValues } from "../common";
import { inferPreset } from "src/sections/projects/legacyPresetInference";

const task = (dateRange, extra = {}, runType = "historical") => ({
  run_type: runType,
  filters_applied: { date_range: dateRange, ...extra },
  evals_applied: [],
  spans_limit: 100000,
  sampling_rate: 50,
});

// Hydration is a pure restore. Re-anchoring here slid the window forward on
// every poll of the task-details query and misreported what a completed task
// actually ran on — it happens at save time instead.
describe("getDefaultTaskValues time window", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.setSystemTime(new Date("2026-08-21T06:00:00Z"));
  });
  afterEach(() => vi.useRealTimers());

  it("uses the stored preset when present", () => {
    const v = getDefaultTaskValues(
      task(["2026-08-18 00:00:00", "2026-08-19 00:00:00"], {
        date_preset: "today",
      }),
      null,
    );
    expect(v.datePreset).toBe("Today");
  });

  it("infers the preset for a legacy task", () => {
    expect(
      getDefaultTaskValues(
        task(["2025-07-23 18:13:32", "2026-07-23 23:59:59"]),
        null,
      ).datePreset,
    ).toBe("12M");
  });

  it("keeps a legacy Custom window as Custom", () => {
    expect(
      getDefaultTaskValues(
        task(["2026-06-01 00:00:00", "2026-07-01 00:00:00"]),
        null,
      ).datePreset,
    ).toBe("Custom");
  });

  // An inferred Today stops being identifiable once its day passes, so trusting
  // one would re-anchor the task onto the wrong day.
  it("downgrades an inferred Today to Custom", () => {
    const v = getDefaultTaskValues(
      task([formatDate(startOfToday()), formatDate(startOfTomorrow())]),
      null,
    );
    expect(v.datePreset).toBe("Custom");
  });

  it("returns the stored dates verbatim", () => {
    const v = getDefaultTaskValues(
      task(["2025-07-23 18:13:32", "2026-07-23 23:59:59"]),
      null,
    );
    expect(v.startDate).toBe("2025-07-23 18:13:32");
    expect(v.endDate).toBe("2026-07-23 23:59:59");
  });

  // Continuous tasks skip the date block; without a preset here, switching to
  // historical later would send "custom" with the untouched 6-month default.
  it("sets a preset on continuous tasks too", () => {
    const v = getDefaultTaskValues(task(["a", "b"], {}, "continuous"), null);
    expect(v.datePreset).toBeDefined();
  });

  // date_preset lives inside filters, but it is time-window metadata, not a
  // filter row — hydrating it as one renders a bogus "date_preset is one of
  // 12m" chip in the Filters panel.
  it("does not hydrate date_preset as a filter row", () => {
    const v = getDefaultTaskValues(
      task(["2025-08-21 14:33:22", "2026-08-22 00:00:00"], {
        date_preset: "12m",
      }),
      null,
    );
    expect(v.filters.map((f) => f.property)).not.toContain("date_preset");
    expect(v.filters).toHaveLength(0);
  });

  // Placeholder shape only — every caller resets with real data before render.
  // It still has to describe its own range, or it seeds a frozen window if a
  // caller ever loses its load guard.
  it("labels the no-data placeholder to match its six-month range", () => {
    const v = getDefaultTaskValues(null, null);
    expect(v.datePreset).toBe("6M");
    expect(inferPreset(v.startDate, v.endDate)).toBe("6M");
  });

  it("preserves savedHistoricalWindow and savedDatePreset for a historical task", () => {
    const saved = ["2025-12-23T04:35:34.252Z", "2026-12-24T00:00:00.000Z"];
    const v = getDefaultTaskValues(task(saved, { date_preset: "12m" }), null);
    expect(v.savedHistoricalWindow).toEqual(saved);
    expect(v.savedDatePreset).toBe("12m");
  });

  it("does not set savedHistoricalWindow on a continuous task", () => {
    const v = getDefaultTaskValues(
      task(
        ["2025-12-23T04:35:34.252Z", "2026-12-24T00:00:00.000Z"],
        {},
        "continuous",
      ),
      null,
    );
    expect(v.savedHistoricalWindow).toBeUndefined();
  });
});

describe("getDefaultTaskValues weekly spend limit", () => {
  it.each([
    ["5.000000", 5],
    ["0.250000", 0.25],
    [null, null],
    [undefined, null],
  ])("maps the API value %j to the form value %j", (apiValue, formValue) => {
    const v = getDefaultTaskValues(
      { ...task(null, {}, "continuous"), weekly_spend_limit_usd: apiValue },
      null,
    );
    expect(v.weekly_spend_limit_usd).toBe(formValue);
  });
});

describe("getDefaultTaskValues run condition and webhook hydration", () => {
  it("hydrates run_condition, webhook_saved, and webhook_condition from task details", () => {
    const runCondition = {
      task_id: "task-up-1",
      eval_config_id: "cfg-1",
      operator: "fail",
      value: null,
    };
    const webhookCondition = {
      eval_config_id: "cfg-1",
      operator: "lt",
      value: 0.5,
    };
    const values = getDefaultTaskValues(
      {
        ...task(["2026-06-01 00:00:00", "2026-07-01 00:00:00"]),
        run_condition: runCondition,
        webhook_configured: true,
        webhook_condition: webhookCondition,
      },
      null,
    );
    expect(values.run_condition).toEqual(runCondition);
    expect(values.webhook_saved).toBe(true);
    expect(values.webhook_condition).toEqual(webhookCondition);
  });

  it("defaults missing condition and webhook fields cleanly", () => {
    const values = getDefaultTaskValues(
      task(["2026-06-01 00:00:00", "2026-07-01 00:00:00"]),
      null,
    );
    expect(values.run_condition).toBeNull();
    expect(values.webhook_saved).toBe(false);
    expect(values.webhook_condition).toBeNull();
  });
});
