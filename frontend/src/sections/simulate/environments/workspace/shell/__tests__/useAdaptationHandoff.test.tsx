import { waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { myEnvironmentsListKey } from "src/api/simulate-environments/environments";
import { paths } from "src/routes/paths";
import useAdaptationHandoff from "../useAdaptationHandoff";
import type { WorkspaceJob } from "../workspaceShell.types";
import {
  ELSEWHERE,
  ENV_ID,
  OTHER_ENV_ID as COMPOSITION_ID,
  renderInPage,
} from "./renderInPage";

const { environments } = paths.dashboard.simulate;

const adaptationJob = (
  mode: string,
  result: object | null,
  status: object = { state: "running", stage: "adapting" },
) =>
  ({
    job: {
      job_id: ENV_ID,
      metadata: { adaptation: { mode }, adaptation_result: result },
    },
    status,
  }) as WorkspaceJob;

function openPage(first?: WorkspaceJob, search?: string) {
  const latest = { job: first };
  const page = renderInPage(
    (envId) => useAdaptationHandoff(envId, latest.job),
    { search },
  );
  return { ...page, latest };
}

describe("following an adaptation", () => {
  it("opens the environment it made, in place of the job's page", async () => {
    const { address, router } = openPage(
      adaptationJob("review", { composition_id: COMPOSITION_ID }),
    );

    await waitFor(() =>
      expect(address()).toBe(environments.detail(COMPOSITION_ID)),
    );
    expect(router.state.historyAction).toBe("REPLACE");
  });

  it("stays while the job has made nothing, then moves and refreshes the list", async () => {
    const { address, goTo, latest, queryClient } = openPage(
      adaptationJob("review", null),
    );
    queryClient.setQueryData(myEnvironmentsListKey(), {});
    expect(address()).toBe(environments.detail(ENV_ID));

    latest.job = adaptationJob("review", { composition_id: COMPOSITION_ID });
    await goTo(`${environments.detail(ENV_ID)}?tab=overview`);

    await waitFor(() =>
      expect(address()).toBe(environments.detail(COMPOSITION_ID)),
    );
    expect(
      queryClient.getQueryState(myEnvironmentsListKey())?.isInvalidated,
    ).toBe(true);
  });

  it("leaves an environment that is its own composition on its open tab", () => {
    const { address } = openPage(
      adaptationJob("review", { composition_id: ENV_ID }),
      "?tab=overview",
    );

    expect(address()).toBe(`${environments.detail(ENV_ID)}?tab=overview`);
  });

  it("never moves someone who left before the job finished", async () => {
    const { latest, goTo, address, queryClient } = openPage(
      adaptationJob("review", null),
    );
    queryClient.setQueryData(myEnvironmentsListKey(), {});

    await goTo(ELSEWHERE);
    latest.job = adaptationJob("review", { composition_id: COMPOSITION_ID });
    await goTo(`${ELSEWHERE}/further`);

    expect(address()).toBe(`${ELSEWHERE}/further`);
    expect(
      queryClient.getQueryState(myEnvironmentsListKey())?.isInvalidated,
    ).toBe(false);
  });
});

describe("an adaptation that starts a run by itself", () => {
  const made = { composition_id: COMPOSITION_ID };

  it("waits on its own Runs tab until the run starts", async () => {
    const { address } = openPage(adaptationJob("run", made));

    await waitFor(() =>
      expect(address()).toBe(environments.workspaceTab(ENV_ID, "runs")),
    );
  });

  it("then opens the Runs tab of the environment it made", async () => {
    const { address } = openPage(
      adaptationJob("run", { ...made, run: { run_id: "run-1" } }),
      "?tab=runs",
    );

    await waitFor(() =>
      expect(address()).toBe(environments.workspaceTab(COMPOSITION_ID, "runs")),
    );
  });

  it("stays on its own Runs tab when the run could not start", async () => {
    const { address } = openPage(
      adaptationJob(
        "run",
        { ...made, run_failure: { message: "No credits left." } },
        { state: "failed", stage: "failed" },
      ),
    );

    await waitFor(() =>
      expect(address()).toBe(environments.workspaceTab(ENV_ID, "runs")),
    );
  });

  it("stays open for someone inspecting the adaptation itself", () => {
    const { address, screen } = openPage(
      adaptationJob("run", { ...made, run: { run_id: "run-1" } }),
      "?view=adaptation",
    );

    expect(address()).toBe(environments.adaptation(ENV_ID));
    expect(screen.current.inspectingAdaptation).toBe(true);
  });
});
