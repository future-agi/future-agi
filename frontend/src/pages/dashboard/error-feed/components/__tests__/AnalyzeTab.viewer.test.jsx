import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import AnalyzeTab from "../AnalyzeTab";
import { useErrorFeedStore } from "../../store";
import { hydrateFromCache } from "../../clusterAnalyzeSocket";

const { mockCanTriage, mockUseErrorFeedRcaTrace } = vi.hoisted(() => ({
  mockCanTriage: vi.fn(() => false),
  mockUseErrorFeedRcaTrace: vi.fn(() => ({ data: undefined })),
}));

vi.mock("src/utils/errorFeedPermissions", () => ({
  useCanTriageErrorFeed: () => mockCanTriage(),
}));

vi.mock("src/api/errorFeed/error-feed", () => ({
  useErrorFeedRcaTrace: (...args) => mockUseErrorFeedRcaTrace(...args),
}));

vi.mock("../../useAnalyzeRunner", () => ({
  useFollowUpRunner: () => ({ runFollowUp: vi.fn() }),
}));

const baseError = {
  cluster_id: "E-viewer-1",
  project_id: "p-1",
  rca: {
    synthesis: "Prompt lacked explicit refund window.",
    fix: "Document the 30-day window.",
    confidence: "H",
  },
};

describe("AnalyzeTab viewer permission gate", () => {
  beforeEach(() => {
    mockCanTriage.mockReset();
    mockUseErrorFeedRcaTrace.mockReset();
    mockUseErrorFeedRcaTrace.mockReturnValue({ data: undefined });
    useErrorFeedStore.setState({ analyzeThreadsByCluster: {} });
  });

  it("hides Re-run and follow-up compose for workspace Viewers while still fetching saved RCA trace", () => {
    mockCanTriage.mockReturnValue(false);
    hydrateFromCache({
      clusterId: baseError.cluster_id,
      rca: baseError.rca,
    });

    render(<AnalyzeTab error={baseError} />);

    expect(
      screen.getByText("Prompt lacked explicit refund window."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Showing the last saved analysis"),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /re-run/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /explain in depth/i }),
    ).not.toBeInTheDocument();
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    expect(mockUseErrorFeedRcaTrace).toHaveBeenCalledWith(
      baseError.cluster_id,
      { enabled: true },
    );
  });

  it("hides Explain in depth for workspace Viewers when no analysis is saved", () => {
    mockCanTriage.mockReturnValue(false);

    render(<AnalyzeTab error={{ cluster_id: "E-viewer-2", project_id: "p-1" }} />);

    expect(
      screen.getByText("No in-depth analysis saved for this issue."),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /explain in depth/i }),
    ).not.toBeInTheDocument();
  });

  it("renders Re-run and follow-up compose for workspace Members", () => {
    mockCanTriage.mockReturnValue(true);
    hydrateFromCache({
      clusterId: baseError.cluster_id,
      rca: baseError.rca,
    });

    render(<AnalyzeTab error={baseError} />);

    expect(
      screen.getByRole("button", { name: /re-run/i }),
    ).toBeInTheDocument();
    expect(screen.getByRole("textbox")).toBeInTheDocument();
  });
});
