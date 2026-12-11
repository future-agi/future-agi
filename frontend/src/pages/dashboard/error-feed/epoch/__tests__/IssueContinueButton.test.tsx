import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { SnackbarProvider } from "notistack";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { fixtureFixRun } from "src/api/simulate-environments/__tests__/fixtures/fixRuns";

const api = vi.hoisted(() => ({
  post: vi.fn(),
  get: vi.fn(),
}));
const issueState = vi.hoisted(() => ({
  status: null as Record<string, unknown> | null,
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal<typeof import("src/utils/axios")>();
  return {
    ...actual,
    default: { ...actual.default, post: api.post, get: api.get },
  };
});

vi.mock("src/hooks/useCapabilities", async (importOriginal) => {
  const actual = await importOriginal<typeof import("src/hooks/useCapabilities")>();
  return {
    ...actual,
    useFeatureAllowed: () => ({ allowed: true, isLoading: false }),
  };
});

vi.mock("src/sections/simulate/environments/hooks/useSimulationAccess", () => ({
  default: () => ({ canRun: true, canEdit: true, canUnlockVersion: true }),
}));

vi.mock("src/api/errorFeed/epochFromIssue", async (importOriginal) => {
  const actual = await importOriginal<typeof import("src/api/errorFeed/epochFromIssue")>();
  return {
    ...actual,
    useIssueEpoch: () => ({ status: issueState.status, known: true }),
  };
});

const { default: IssueEpochAction } = await import("../IssueEpochAction");

function renderAction() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return {
    client,
    ...render(
      <QueryClientProvider client={client}>
        <SnackbarProvider>
          <MemoryRouter>
            <IssueEpochAction
              clusterId="cl-1"
              projectId="p-1"
              onOpenDrawer={vi.fn()}
            />
          </MemoryRouter>
        </SnackbarProvider>
      </QueryClientProvider>,
    ),
  };
}

describe("IssueEpochAction continue flow", () => {
  beforeEach(() => {
    api.post.mockReset();
    api.get.mockReset();
  });

  it("opens continue popover for out_of_time even at max 50,000 credits and submits in place", async () => {
    const baseFix = fixtureFixRun("fix-out-of-budget");
    const epoch = {
      ...baseFix,
      state: "out_of_time",
      continuable: true,
      spent_credits: 12000,
      lineage_spent_credits: 12000,
      lineage_budget_credits: 50000,
      request: { ...baseFix.request, budget_credits: 50000 },
    };
    issueState.status = {
      jobId: "job-1",
      phase: "launched",
      ending: null,
      epoch,
    };
    api.post.mockResolvedValueOnce({ data: { ...epoch, state: "queued" } });

    const { client } = renderAction();
    const invalidateSpy = vi.spyOn(client, "invalidateQueries");

    const trigger = screen.getByTestId("issue-continue-epoch");
    expect(trigger).toHaveTextContent("Extend & continue");
    fireEvent.click(trigger);

    expect(screen.getByTestId("issue-continue-popover")).toBeInTheDocument();
    expect(
      screen.getByText(/Budget already at max 50,000 credits/i),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("issue-continue-submit"));

    await waitFor(() => {
      expect(api.post).toHaveBeenCalledWith(
        `/simulate/api/agent-fix-runs/${epoch.id}/continue/`,
        { extra_minutes: 60 },
      );
    });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["agent-fix-issues"] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["agent-fix-issue"] });
  });
});
