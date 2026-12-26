import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, userEvent } from "src/utils/test-utils";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import ErrorStatusChip from "../ErrorStatusChip";
import ErrorFeedFilters from "../ErrorFeedFilters";
import ReopenedBanner from "../ReopenedBanner";

const mocks = vi.hoisted(() => ({
  allowed: true,
  known: true,
  epochStatus: null as Record<string, unknown> | null,
  statsData: {
    totalErrors: 5,
    escalating: 1,
    reopened: 2,
    acknowledged: 1,
    forReview: 0,
    resolved: 1,
    affectedUsers: 12,
  },
}));

vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { FIX_MY_AGENT: "fix_my_agent" },
  useFeatureAllowed: () => ({ allowed: mocks.allowed, isLoading: false }),
}));

vi.mock("src/api/errorFeed/epochFromIssue", () => ({
  useIssueEpoch: () => ({
    status: mocks.epochStatus,
    known: mocks.known,
  }),
}));

vi.mock("src/api/errorFeed/error-feed", () => ({
  useErrorFeedStats: () => ({ data: mocks.statsData, isLoading: false }),
  useUpdateErrorFeedIssue: () => ({ mutate: vi.fn(), isPending: false }),
}));

describe("Reopened status across Error Feed UI", () => {
  beforeEach(() => {
    mocks.allowed = true;
    mocks.known = true;
    mocks.epochStatus = null;
  });

  it("renders ReopenedBanner with Fix again and invokes onFixAgain", async () => {
    const onFixAgain = vi.fn();
    render(
      <ReopenedBanner
        issue={{
          cluster_id: "S-REOPEN1",
          project_id: "proj-1",
          status: "reopened",
          status_origin: "system",
          status_changed_at: new Date(Date.now() - 10 * 60_000).toISOString(),
          last_seen: new Date(Date.now() - 5 * 60_000).toISOString(),
        }}
        onFixAgain={onFixAgain}
      />,
    );

    expect(screen.getByTestId("reopened-banner")).toBeInTheDocument();
    expect(
      screen.getByText(/Reopened .* seen again after being resolved/i),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Latest occurrence .* Fix again starts a new Epoch/i),
    ).toBeInTheDocument();

    await userEvent.click(screen.getByTestId("reopened-fix-again"));
    expect(onFixAgain).toHaveBeenCalledTimes(1);
  });

  it("renders manual reopen wording when status_origin is manual", () => {
    render(
      <ReopenedBanner
        issue={{
          cluster_id: "S-REOPEN1",
          project_id: "proj-1",
          status: "reopened",
          status_origin: "manual",
          status_changed_at: new Date(Date.now() - 2 * 60_000).toISOString(),
        }}
        onFixAgain={vi.fn()}
      />,
    );

    expect(screen.getByText(/Reopened manually/i)).toBeInTheDocument();
    expect(screen.getByText(/Reopened for another pass/i)).toBeInTheDocument();
  });

  it("hides ReopenedBanner when status is not reopened", () => {
    render(
      <ReopenedBanner
        issue={{
          cluster_id: "S-OPEN1",
          project_id: "proj-1",
          status: "for_review",
        }}
        onFixAgain={vi.fn()}
      />,
    );

    expect(screen.queryByTestId("reopened-banner")).not.toBeInTheDocument();
  });

  it("hides Fix again CTA and CTA sentence when readOnly, unentitled, or an Epoch is live", () => {
    const issue = {
      cluster_id: "S-REOPEN2",
      project_id: "proj-1",
      status: "reopened",
      status_origin: "system",
    };

    const { rerender } = render(
      <ReopenedBanner issue={issue} readOnly onFixAgain={vi.fn()} />,
    );
    expect(screen.getByTestId("reopened-banner")).toBeInTheDocument();
    expect(screen.queryByTestId("reopened-fix-again")).not.toBeInTheDocument();
    expect(
      screen.queryByText(/Fix again starts a new Epoch/i),
    ).not.toBeInTheDocument();

    mocks.allowed = false;
    rerender(<ReopenedBanner issue={issue} onFixAgain={vi.fn()} />);
    expect(screen.queryByTestId("reopened-fix-again")).not.toBeInTheDocument();

    mocks.allowed = true;
    mocks.epochStatus = { jobId: "j-1", phase: "drafting", epoch: null };
    rerender(<ReopenedBanner issue={issue} onFixAgain={vi.fn()} />);
    expect(screen.queryByTestId("reopened-fix-again")).not.toBeInTheDocument();
  });

  it("renders Reopened in ErrorStatusChip", () => {
    render(<ErrorStatusChip status="reopened" />);

    expect(screen.getByText("Reopened")).toBeInTheDocument();
  });

  it("renders fallback wording when status_changed_at is absent and clamps clock skew", () => {
    const { rerender } = render(
      <ReopenedBanner
        issue={{
          cluster_id: "S-REOPEN-NULL",
          project_id: "proj-1",
          status: "reopened",
          status_origin: "system",
          status_changed_at: null,
        }}
        onFixAgain={vi.fn()}
      />,
    );

    expect(
      screen.getByText("Reopened — seen again after being resolved"),
    ).toBeInTheDocument();

    rerender(
      <ReopenedBanner
        issue={{
          cluster_id: "S-REOPEN-FUTURE",
          project_id: "proj-1",
          status: "reopened",
          status_origin: "system",
          status_changed_at: new Date(Date.now() + 60_000).toISOString(),
        }}
        onFixAgain={vi.fn()}
      />,
    );
    expect(
      screen.getByText(/Reopened .* ago — seen again after being resolved/i),
    ).toBeInTheDocument();
  });

  it("includes Reopened in ErrorFeedFilters status filter and omits it from bulk actions", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={queryClient}>
        <ErrorFeedFilters selected={["S-REOPEN1"]} onClearSelection={vi.fn()} />
      </QueryClientProvider>,
    );

    await userEvent.click(screen.getByRole("button", { name: "Bulk actions" }));
    expect(
      screen.queryByRole("menuitem", { name: "Mark as Reopened" }),
    ).not.toBeInTheDocument();
    await userEvent.keyboard("{Escape}");

    await userEvent.click(screen.getByRole("button", { name: /^Filter/i }));
    await userEvent.click(screen.getByRole("button", { name: /^Property$/i }));
    await userEvent.click(screen.getByText(/^Status$/));
    await userEvent.click(screen.getByText(/Select a value/i));
    expect(screen.getByText(/^Reopened$/)).toBeInTheDocument();
  });

  it("locks Fix again for a Viewer and omits the CTA sentence", () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canCreate: false,
      canEdit: false,
      canRun: false,
      canUnlockVersion: false,
    });
    const onFixAgain = vi.fn();
    try {
      render(
        <ReopenedBanner
          issue={{
            cluster_id: "S-REOPEN-VIEWER",
            project_id: "proj-1",
            status: "reopened",
            status_origin: "system",
            status_changed_at: new Date(Date.now() - 10 * 60_000).toISOString(),
            last_seen: new Date(Date.now() - 5 * 60_000).toISOString(),
          }}
          onFixAgain={onFixAgain}
        />,
      );

      const button = screen.getByTestId("reopened-fix-again");
      expect(button).toBeDisabled();
      expect(
        screen.queryByText(/Fix again starts a new Epoch/i),
      ).not.toBeInTheDocument();
      fireEvent.click(button);
      expect(onFixAgain).not.toHaveBeenCalled();
    } finally {
      vi.mocked(useSimulationAccess).mockReturnValue({
        canCreate: true,
        canEdit: true,
        canRun: true,
        canUnlockVersion: true,
      });
    }
  });
});
