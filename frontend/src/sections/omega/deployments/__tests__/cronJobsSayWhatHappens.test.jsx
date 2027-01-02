import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { DeploymentEnvSecretsPane } from "../detail/DeploymentLiveWorkspace";
import { absoluteTime } from "../lib/format";
import { ID, detailView, fakeApi, renderDeployments } from "./helpers";
import { session, workspace } from "./session-mock";

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
});
afterEach(() => {
  vi.useRealTimers();
});

const NEXT = "2026-12-25T23:05:00.000Z";
const job = (over = {}) => ({
  id: "cron-1",
  schedule: "5/15 * * * *",
  method: "POST",
  path: "/tick",
  timeoutMs: 30_000,
  enabled: true,
  nextRunAt: NEXT,
  lastStatus: "ok",
  ...over,
});
const run = (over = {}) => ({
  id: "run-1",
  jobId: "cron-1",
  trigger: "schedule",
  status: "ok",
  reason: null,
  startedAt: "2026-12-25T22:35:00.000Z",
  durationMs: 142,
  httpStatus: 200,
  skippedCount: null,
  lastSkippedAt: null,
  ...over,
});
/** The card of these jobs; `api` is what the server answers. */
async function card(jobs, runs = []) {
  const api = fakeApi({
    listCronJobs: vi.fn(async () => jobs),
    listCronRuns: vi.fn(async () => runs),
    runCronJob: vi.fn(async () => ({ accepted: true })),
  });
  renderDeployments(<DeploymentEnvSecretsPane deployment={detailView()} />, {
    api,
    route: `/dashboard/deployments/${ID}/settings?section=automation`,
  });
  await screen.findByTestId("cron-row-cron-1");
  return api;
}
const row = () => screen.getByTestId("cron-row-cron-1");
const history = () =>
  fireEvent.click(screen.getByTestId("cron-runs-btn-cron-1"));

describe("a cron job of a deployment", () => {
  it("says when it runs next, so that nobody is surprised by its schedule", async () => {
    await card([job()]);
    expect(screen.getByTestId("cron-next-cron-1")).toHaveTextContent(
      `Next run: ${absoluteTime(NEXT)}`,
    );
  });

  it.each([
    ["a schedule that never comes", { nextRunAt: null }, "No next run"],
    ["a job that is paused", { enabled: false, nextRunAt: null }, null],
    ["a server that does not say it", { nextRunAt: undefined }, null],
  ])("says no time for %s", async (_what, over, words) => {
    await card([job(over)]);
    const said = screen.queryByTestId("cron-next-cron-1");
    if (words) expect(said).toHaveTextContent(words);
    else expect(said).toBeNull();
  });

  it("says why a run did not happen or did not end, and gives it no time that it did not take", async () => {
    const reason =
      "The run before was still going, so this job was not called.";
    const last = "2026-12-25T22:40:00.000Z";
    await card(
      [job()],
      [
        run({
          id: "a",
          status: "skipped",
          reason,
          durationMs: null,
          httpStatus: null,
          skippedCount: 3,
          lastSkippedAt: last,
        }),
        run({
          id: "b",
          status: "cut_off",
          reason:
            "The server stopped while this run was going. The run is not repeated.",
          durationMs: null,
          httpStatus: null,
        }),
        run({ id: "c", reason: "docker run failed (exit 125)" }),
      ],
    );
    history();
    await waitFor(() => expect(row()).toHaveTextContent(reason));
    expect(row()).toHaveTextContent(
      `schedule · skipped · 3 times, last ${absoluteTime(last)}`,
    );
    expect(row()).toHaveTextContent("schedule · cut off");
    expect(row()).toHaveTextContent("The run is not repeated.");
    expect(row()).toHaveTextContent("ok (HTTP 200) · 142 ms");
    expect(row()).not.toHaveTextContent(/null|· ms|docker/);
  });

  it("shows the end of a run that was started here, without another click", async () => {
    const api = await card([job({ lastStatus: null })]);
    vi.useFakeTimers();
    await act(async () => {
      fireEvent.click(screen.getByTestId("cron-run-now-cron-1"));
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(api.runCronJob).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Manual cron run queued.")).toBeInTheDocument();
    // Still at work: nothing new yet.
    await act(() => vi.advanceTimersByTimeAsync(3_000));
    expect(row()).not.toHaveTextContent("manual");
    api.listCronRuns.mockResolvedValue([run({ trigger: "manual" })]);
    api.listCronJobs.mockResolvedValue([job({ lastStatus: "ok" })]);
    await act(() => vi.advanceTimersByTimeAsync(3_000));
    expect(row()).toHaveTextContent("manual · ok (HTTP 200) · 142 ms");
    expect(row()).toHaveTextContent("Last: ok");
    expect(screen.queryByText("Manual cron run queued.")).toBeNull();
    const asked = api.listCronRuns.mock.calls.length;
    await act(() => vi.advanceTimersByTimeAsync(60_000));
    expect(api.listCronRuns).toHaveBeenCalledTimes(asked);
  });

  it("shows the end of the first run also when a second job was started meanwhile", async () => {
    const api = await card([job(), job({ id: "cron-2", path: "/other" })]);
    vi.useFakeTimers();
    for (const id of ["cron-1", "cron-2"])
      await act(async () => {
        fireEvent.click(screen.getByTestId(`cron-run-now-${id}`));
        await vi.advanceTimersByTimeAsync(0);
      });
    expect(api.runCronJob).toHaveBeenCalledTimes(2);
    const ends = (which) =>
      api.listCronRuns.mockImplementation(async (_, id) =>
        which.includes(id) ? [run({ jobId: id, trigger: "manual" })] : [],
      );
    ends(["cron-1"]);
    await act(() => vi.advanceTimersByTimeAsync(3_000));
    expect(row()).toHaveTextContent("manual · ok (HTTP 200)");
    // The other one is still at work.
    const other = screen.getByTestId("cron-row-cron-2");
    expect(other).not.toHaveTextContent("manual");
    expect(screen.getByText("Manual cron run queued.")).toBeInTheDocument();
    ends(["cron-1", "cron-2"]);
    await act(() => vi.advanceTimersByTimeAsync(3_000));
    expect(other).toHaveTextContent("manual · ok (HTTP 200)");
    expect(screen.queryByText("Manual cron run queued.")).toBeNull();
  });

  it("stops looking for it once it cannot come any more", async () => {
    const api = await card([job()]);
    vi.useFakeTimers();
    await act(async () => {
      fireEvent.click(screen.getByTestId("cron-run-now-cron-1"));
      await vi.advanceTimersByTimeAsync(60_000);
    });
    const asked = api.listCronRuns.mock.calls.length;
    expect(asked).toBeGreaterThan(10);
    await act(() => vi.advanceTimersByTimeAsync(60_000));
    expect(api.listCronRuns).toHaveBeenCalledTimes(asked);
  });
});
