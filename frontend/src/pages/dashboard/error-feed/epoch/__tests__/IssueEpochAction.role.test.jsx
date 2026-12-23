import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ROLES } from "src/utils/rolePermissionMapping";

vi.unmock("src/sections/simulate/environments/hooks/useSimulationAccess");

const state = vi.hoisted(() => ({
  role: ROLES.WORKSPACE_VIEWER,
  status: null,
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: state.role }),
}));

vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { FIX_MY_AGENT: "fix_my_agent" },
  useFeatureAllowed: () => ({ allowed: true, isLoading: false }),
}));

vi.mock("src/api/errorFeed/epochFromIssue", () => ({
  useIssueEpoch: () => ({ status: state.status, known: true }),
}));

vi.mock("src/api/simulate-environments/evidenceReview", () => ({
  useLinkedEnvironments: () => ({ isSuccess: true, data: [{ id: "env-1" }] }),
}));

const { default: IssueEpochAction } = await import("../IssueEpochAction");

beforeEach(() => {
  state.role = ROLES.WORKSPACE_VIEWER;
  state.status = null;
});

describe("IssueEpochAction real role mapping", () => {
  it("locks Run Epoch for workspace_viewer while keeping View progress open", () => {
    const { rerender } = render(
      <MemoryRouter>
        <IssueEpochAction
          clusterId="cl-1"
          projectId="proj-1"
          onOpenDrawer={vi.fn()}
        />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("issue-run-epoch")).toBeDisabled();

    state.status = {
      jobId: "job-1",
      phase: "measuring",
      ending: null,
      epoch: null,
    };
    rerender(
      <MemoryRouter>
        <IssueEpochAction
          clusterId="cl-1"
          projectId="proj-1"
          onOpenDrawer={vi.fn()}
        />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("issue-run-epoch")).toBeEnabled();
  });
});
