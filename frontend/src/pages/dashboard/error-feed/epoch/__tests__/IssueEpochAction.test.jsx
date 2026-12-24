import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";

const mocks = vi.hoisted(() => ({
  allowed: true,
  known: true,
  status: null,
  linked: { isSuccess: true, data: [{ id: "env-1" }] },
}));

vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { FIX_MY_AGENT: "fix_my_agent" },
  useFeatureAllowed: () => ({ allowed: mocks.allowed, isLoading: false }),
}));

vi.mock("src/api/errorFeed/epochFromIssue", () => ({
  useIssueEpoch: () => ({ status: mocks.status, known: mocks.known }),
}));

vi.mock("src/api/simulate-environments/evidenceReview", () => ({
  useLinkedEnvironments: () => mocks.linked,
}));

vi.mock("src/sections/simulate/environments/evidence/LinkProjectModal", () => ({
  default: () => <div data-testid="link-project-modal" />,
}));

const { default: IssueEpochAction } = await import("../IssueEpochAction");

function renderAction(onOpenDrawer = vi.fn()) {
  return {
    onOpenDrawer,
    ...render(
      <MemoryRouter>
        <IssueEpochAction
          clusterId="cl-1"
          projectId="proj-1"
          onOpenDrawer={onOpenDrawer}
        />
      </MemoryRouter>,
    ),
  };
}

beforeEach(() => {
  mocks.allowed = true;
  mocks.known = true;
  mocks.status = null;
  mocks.linked = { isSuccess: true, data: [{ id: "env-1" }] };
  vi.mocked(useSimulationAccess).mockReturnValue({
    canEdit: true,
    canRun: true,
  });
});

describe("IssueEpochAction Viewer locks", () => {
  it("locks Run Epoch and Link agent for a Viewer with tooltip copy", async () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canEdit: false,
      canRun: false,
    });
    const user = userEvent.setup();
    const { rerender, onOpenDrawer } = renderAction();

    const runBtn = screen.getByTestId("issue-run-epoch");
    expect(runBtn).toBeDisabled();
    await user.hover(runBtn.parentElement);
    expect(
      await screen.findByText("You don't have permission to start runs."),
    ).toBeInTheDocument();
    expect(onOpenDrawer).not.toHaveBeenCalled();

    mocks.linked = { isSuccess: true, data: [] };
    rerender(
      <MemoryRouter>
        <IssueEpochAction
          clusterId="cl-1"
          projectId="proj-1"
          onOpenDrawer={onOpenDrawer}
        />
      </MemoryRouter>,
    );
    const linkBtn = screen.getByTestId("issue-link-agent");
    expect(linkBtn).toBeDisabled();
    expect(screen.queryByTestId("link-project-modal")).not.toBeInTheDocument();
  });

  it.each(["drafting", "measuring"])(
    "keeps the drawer button enabled for a Viewer during %s",
    async (phase) => {
      vi.mocked(useSimulationAccess).mockReturnValue({
        canEdit: false,
        canRun: false,
      });
      mocks.status = { jobId: "job-1", phase, ending: null, epoch: null };
      const { onOpenDrawer } = renderAction();

      const btn = screen.getByTestId("issue-run-epoch");
      expect(btn).toBeEnabled();
      await userEvent.setup().click(btn);
      expect(onOpenDrawer).toHaveBeenCalledTimes(1);
    },
  );

  it("enables Run Epoch and opens the drawer when canRun is true", async () => {
    const { onOpenDrawer } = renderAction();
    const btn = screen.getByTestId("issue-run-epoch");
    expect(btn).toBeEnabled();
    await userEvent.setup().click(btn);
    expect(onOpenDrawer).toHaveBeenCalledTimes(1);
  });
});
