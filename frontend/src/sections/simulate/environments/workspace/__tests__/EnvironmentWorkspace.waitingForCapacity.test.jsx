import { describe, it, expect, beforeEach, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import { MemoryRouter, Routes, Route } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { clearScenarioSelection } from "../../buildEnvironment/console/scenarioSelectionBus";

vi.mock("src/api/harness/harness", () => ({
  getHarnessJob: vi.fn(),
  listHarnessJobs: vi.fn(),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: vi.fn() } };
});

const { getHarnessJob } = await import("src/api/harness/harness");
const axiosMod = await import("src/utils/axios");
const axios = axiosMod.default;
const { default: EnvironmentWorkspace } = await import(
  "../EnvironmentWorkspace"
);
const { resetEnvironmentsStore } = await import(
  "../../store/useEnvironmentsStore"
);

const NOW = "2026-12-17T10:00:00Z";

function makeQueuedBuildJob(capacityQueue) {
  return {
    job: {
      job_id: "job-queued",
      metadata: { name: "Queued Environment" },
      scenario_count: 50,
      agent: { connector: "livekit" },
    },
    status: {
      stage: "generating_environment",
      created_at: NOW,
      ...(capacityQueue ? { capacity_queue: capacityQueue } : {}),
    },
    credentials: { detected_connectors: ["livekit"] },
    stage_outputs: [],
  };
}

function renderWorkspace(jobId = "job-queued") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, retryDelay: 0 } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter
        initialEntries={[`/dashboard/simulate/environments/${jobId}`]}
      >
        <Routes>
          <Route
            path="/dashboard/simulate/environments/:envId"
            element={<EnvironmentWorkspace />}
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("EnvironmentWorkspace waiting-for-capacity header pill", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    resetEnvironmentsStore();
    clearScenarioSelection();
    getHarnessJob.mockReset();
    axios.get.mockReset();
    axios.get.mockImplementation((url) => {
      if (/\/harness-environments\/[^/]+\/$/.test(url)) {
        return Promise.reject(
          Object.assign(new Error("Not found"), { statusCode: 404 }),
        );
      }
      return Promise.resolve({ data: { results: [], count: 0 } });
    });
  });

  it("derives Waiting for capacity in the workspace header when capacity_queue is waiting_for_capacity", async () => {
    getHarnessJob.mockResolvedValue(
      makeQueuedBuildJob({
        state: "waiting_for_capacity",
        reason: "org_capacity",
        position: 2,
      }),
    );

    renderWorkspace();

    const title = await screen.findByText("Queued Environment");
    const titleRow = title.parentElement;
    expect(
      await within(titleRow).findByText("Waiting for capacity"),
    ).toBeInTheDocument();
    expect(within(titleRow).queryByText("Building")).toBeNull();
    expect(
      within(titleRow).getByLabelText(
        "Waiting for capacity for your organization. Starts automatically when a slot frees up.",
      ),
    ).toBeInTheDocument();
  });

  it("uses sandbox tooltip wording when capacity_queue reason is platform_capacity", async () => {
    getHarnessJob.mockResolvedValue(
      makeQueuedBuildJob({
        state: "waiting_for_capacity",
        reason: "platform_capacity",
        position: 1,
      }),
    );

    renderWorkspace();

    const title = await screen.findByText("Queued Environment");
    const titleRow = title.parentElement;
    expect(
      await within(titleRow).findByText("Waiting for capacity"),
    ).toBeInTheDocument();
    expect(
      within(titleRow).getByLabelText(
        "Waiting for capacity. Starts automatically when a sandbox frees up.",
      ),
    ).toBeInTheDocument();
  });

  it("keeps Building in the workspace header when the build is not queued for capacity", async () => {
    getHarnessJob.mockResolvedValue(makeQueuedBuildJob(null));

    renderWorkspace();

    const title = await screen.findByText("Queued Environment");
    const titleRow = title.parentElement;
    expect(await within(titleRow).findByText("Building")).toBeInTheDocument();
    expect(within(titleRow).queryByText("Waiting for capacity")).toBeNull();
  });
});
