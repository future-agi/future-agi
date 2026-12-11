import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "src/utils/test-utils";
import BlockedHandoffAlert from "../BlockedHandoffAlert";
import WorkspacePanels from "../../workspace/WorkspacePanels";
import { BUILD_STATUS } from "../../myEnvironments.constants";

vi.mock("src/api/simulate-environments/runs", () => ({
  useEnvironmentRuns: () => ({
    runs: [],
    count: 0,
    isLoading: false,
    error: null,
  }),
}));

vi.mock("src/api/simulate-environments/fixRuns", async (importOriginal) => ({
  ...((await importOriginal()) as object),
  useEnvironmentFixRuns: () => ({
    count: 0,
    isLoading: false,
    error: null,
  }),
}));

const renderAtUrl = (ui: React.ReactElement, url: string, state?: unknown) => {
  window.history.pushState(state ? { usr: state } : {}, "", url);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>,
  );
};

beforeEach(() => {
  vi.clearAllMocks();
});

describe("BlockedHandoffAlert", () => {
  it("explains why selected traces could not be added on a stopped environment", () => {
    const onOpenOverview = vi.fn();
    const onDismiss = vi.fn();

    renderAtUrl(
      <BlockedHandoffAlert
        handoff={{
          source: "observe",
          preselected: {
            kind: "trace",
            projectId: "proj-1",
            ids: ["t1", "t2"],
          },
        }}
        buildStatus={BUILD_STATUS.FAILED}
        onOpenOverview={onOpenOverview}
        onDismiss={onDismiss}
      />,
      "/dashboard/simulate/environments/env-1?tab=scenarios",
    );

    const alert = screen.getByTestId("blocked-handoff-alert");
    expect(alert).toHaveTextContent("Couldn't add 2 selected traces");
    expect(alert).toHaveTextContent(
      "This environment's build stopped before it became Ready, so 2 selected traces couldn't be added.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Go to Overview" }));
    expect(onOpenOverview).toHaveBeenCalledTimes(1);
    expect(
      screen.getByRole("link", { name: "Build new environment" }),
    ).toHaveAttribute("href", "/dashboard/simulate/environments?build=1");
  });

  it("surfaces a non-silent warning on WorkspacePanels when ?add=production&kind=trace lands on a failed environment waiting on scenarios", async () => {
    const onTabChange = vi.fn();

    renderAtUrl(
      <WorkspacePanels
        env={{
          id: "env-failed",
          name: "Broken env",
          buildStatus: BUILD_STATUS.FAILED,
          agentType: "text",
          status: "failed",
        }}
        envState={{
          agent: { typeId: "endpoint", via: "endpoint", values: {} },
          scenarios: [],
          evals: [],
          runs: [],
        }}
        tab="scenarios"
        patch={vi.fn()}
        onTabChange={onTabChange}
        tabWaits={{
          scenarios: {
            stopped: true,
            phase: "Writing scenarios",
          },
        }}
      />,
      "/dashboard/simulate/environments/env-failed?tab=scenarios&add=production&kind=trace",
      {
        source: "observe",
        projectId: "proj-1",
        kind: "trace",
        ids: ["trace-1", "trace-2"],
      },
    );

    const alert = await screen.findByTestId("blocked-handoff-alert");
    expect(alert).toHaveTextContent("Couldn't add 2 selected traces");
    expect(alert).toHaveTextContent(/build stopped before it became Ready/i);

    fireEvent.click(screen.getByRole("button", { name: "Go to Overview" }));
    expect(onTabChange).toHaveBeenCalledWith("overview");
  });
});
