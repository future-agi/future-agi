import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import {
  render,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";

import RunSimulationMenu from "../RunSimulationMenu";
import { cadenceLabel, runResultLabel } from "../suiteSchedules.copy";

const http = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({ default: http }));
vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { FIX_MY_AGENT: "fix_my_agent" },
  useFeatureAllowed: () => ({ allowed: true }),
}));
vi.mock("src/api/simulate-environments/runPolicy", () => ({
  useSimulationRunPolicy: () => ({ data: null }),
}));
vi.mock("src/hooks/useSdkUrls", () => ({ useSdkUrls: () => null }));
vi.mock("src/api/simulate-environments/namedSuites", () => ({
  useNamedSuites: () => ({
    data: [{ id: "suite-1", name: "Nightly" }],
  }),
}));

const ENV = { id: "env-1", name: "Refunds desk" };
const BASE = "/simulate/api/harness-environments/env-1/suite-schedules/";

const RUN = {
  id: "run-2",
  slot_at: "2026-03-04T06:00:00Z",
  run_id: "job-2",
  test_execution_id: "te-2",
  status: "completed",
  pass_rate: 70,
  previous_pass_rate: 90,
  regression: true,
  skip_code: "",
  skip_reason: "",
  finished_at: "2026-03-04T06:30:00Z",
  created_at: "2026-03-04T06:00:00Z",
};
const SKIPPED = {
  ...RUN,
  id: "run-1",
  slot_at: "2026-03-03T06:00:00Z",
  run_id: null,
  status: "skipped",
  pass_rate: null,
  previous_pass_rate: null,
  regression: false,
  skip_code: "run_limit_over_policy",
  skip_reason: "Over the workspace maximum",
};
const SCHEDULE = {
  id: "sched-1",
  environment_id: "env-1",
  named_suite_id: "suite-1",
  named_suite_name: "Nightly",
  environment_version_id: "ver-3",
  environment_version_number: 3,
  cadence: "daily",
  hour_utc: 6,
  weekday: null,
  trials: 1,
  paused: false,
  regression_threshold_pts: 10,
  next_run_at: "2026-03-05T06:00:00Z",
  last_run: RUN,
  created_by_email: "a@futureagi.com",
  created_at: "2026-03-01T00:00:00Z",
  updated_at: "2026-03-01T00:00:00Z",
};

const renderMenu = () => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <RunSimulationMenu
        env={ENV}
        canRun
        backed
        trials={2}
        onRunHere={vi.fn()}
      />
    </QueryClientProvider>,
  );
};

const openSchedules = async () => {
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Run simulation" }));
  await user.click(screen.getByRole("menuitem", { name: /Schedule/ }));
  return {
    user,
    panel: await screen.findByRole("dialog", { name: "Schedules" }),
  };
};

describe("Schedule", () => {
  let schedules: (typeof SCHEDULE)[];
  beforeEach(() => {
    schedules = [SCHEDULE];
    http.get.mockReset().mockImplementation((url: string) => {
      if (url === BASE) return Promise.resolve({ data: { schedules } });
      if (url === `${BASE}sched-1/history/`)
        return Promise.resolve({
          data: { schedule: SCHEDULE, runs: [RUN, SKIPPED] },
        });
      return Promise.reject(new Error(`unexpected ${url}`));
    });
    http.post.mockReset().mockResolvedValue({ data: SCHEDULE });
    http.delete.mockReset().mockResolvedValue({ data: null });
  });

  it("is offered only for a saved environment", async () => {
    const qc = new QueryClient();
    render(
      <QueryClientProvider client={qc}>
        <RunSimulationMenu
          env={ENV}
          canRun
          backed={false}
          trials={1}
          onRunHere={vi.fn()}
        />
      </QueryClientProvider>,
    );
    await userEvent
      .setup()
      .click(screen.getByRole("button", { name: "Run simulation" }));
    expect(screen.getByRole("menuitem", { name: /Schedule/ })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });

  it("lists schedules with their cadence, pinned version and last result", async () => {
    renderMenu();
    const { panel } = await openSchedules();
    const row = await within(panel).findByRole("listitem", { name: "Nightly" });
    expect(
      within(row).getByText("Daily at 06:00 UTC · environment version 3"),
    ).toBeVisible();
    expect(within(row).getByText("Last run: 70% passed")).toBeVisible();
  });

  it("shows each run's result, skips and regressions in history", async () => {
    renderMenu();
    const { user, panel } = await openSchedules();
    const row = await within(panel).findByRole("listitem", { name: "Nightly" });
    await user.click(within(row).getByRole("button", { name: "History" }));
    expect(await within(row).findByText("70% passed (was 90%)")).toBeVisible();
    expect(within(row).getByText("Regression")).toBeVisible();
    expect(
      within(row).getByText("Skipped: Over the workspace maximum"),
    ).toBeVisible();
  });

  it("pauses, resumes and deletes a schedule", async () => {
    renderMenu();
    const { user, panel } = await openSchedules();
    const row = await within(panel).findByRole("listitem", { name: "Nightly" });
    schedules = [{ ...SCHEDULE, paused: true }];
    await user.click(within(row).getByRole("button", { name: "Pause" }));
    expect(http.post).toHaveBeenCalledWith(`${BASE}sched-1/pause/`);
    await waitFor(() =>
      expect(
        within(panel).getByRole("button", { name: "Resume" }),
      ).toBeVisible(),
    );
    await user.click(within(panel).getByRole("button", { name: "Resume" }));
    expect(http.post).toHaveBeenCalledWith(`${BASE}sched-1/resume/`);
    await user.click(
      within(panel).getByRole("button", { name: "Delete schedule" }),
    );
    expect(http.delete).toHaveBeenCalledWith(`${BASE}sched-1/`);
  });

  it("creates a weekly schedule of a named suite", async () => {
    schedules = [];
    renderMenu();
    const { user, panel } = await openSchedules();
    expect(await within(panel).findByText("No schedules yet.")).toBeVisible();
    await user.click(
      within(panel).getByRole("button", { name: "New schedule" }),
    );
    await user.click(within(panel).getByRole("combobox", { name: "Repeats" }));
    await user.click(await screen.findByRole("option", { name: "Weekly" }));
    await user.click(within(panel).getByRole("combobox", { name: "Day" }));
    await user.click(await screen.findByRole("option", { name: "Wednesday" }));
    await user.click(
      within(panel).getByRole("button", { name: "Create schedule" }),
    );
    await waitFor(() =>
      expect(http.post).toHaveBeenCalledWith(BASE, {
        named_suite_id: "suite-1",
        cadence: "weekly",
        hour_utc: 6,
        weekday: 2,
        regression_threshold_pts: 10,
        trials: 2,
      }),
    );
  });

  it("labels cadences and results", () => {
    expect(cadenceLabel({ cadence: "weekly", hour_utc: 9, weekday: 0 })).toBe(
      "Every Monday at 09:00 UTC",
    );
    expect(runResultLabel({ ...RUN, status: "running", pass_rate: null })).toBe(
      "Running",
    );
  });
});
