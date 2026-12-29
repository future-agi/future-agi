import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import ErrorFeedDetailView, {
  computeNavWindowOffset,
} from "../ErrorFeedDetailView";
import { useErrorFeedStore } from "../store";

const navMock = vi.hoisted(() => ({
  clusterId: "E-001",
  listCalls: [],
  total: 230,
  tracesTabMounts: 0,
}));

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ id: navMock.clusterId }),
}));

vi.mock("src/api/errorFeed/error-feed", () => ({
  useErrorFeedList: (params) => {
    navMock.listCalls.push(params);
    const offset = params?.offset ?? 0;
    const limit = params?.limit ?? 200;
    const count = Math.max(0, Math.min(limit, navMock.total - offset));
    const data = Array.from({ length: count }, (_, idx) => ({
      cluster_id: `E-${String(offset + idx + 1).padStart(3, "0")}`,
    }));
    return {
      data: { data, total: navMock.total },
      isLoading: false,
    };
  },
  useErrorFeedRedirect: () => ({
    data: { resolved_cluster_id: navMock.clusterId },
    isLoading: false,
    isError: false,
  }),
  useErrorFeedDetail: () => ({
    data: {
      row: {
        cluster_id: navMock.clusterId,
        project_id: "proj-1",
        error: { name: "Timeout", type: "llm" },
        status: "open",
        status_origin: "system",
        status_changed_at: null,
        severity: "high",
        trace_count: 3,
      },
      description: "Issue detail",
      fix_hypothesis: "",
      falsifier: "",
    },
    isLoading: false,
  }),
  useUpdateErrorFeedIssue: () => ({ mutate: vi.fn(), isPending: false }),
  useExportErrorFeedTraces: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("src/components/share-dialog", () => ({ ShareDialog: () => null }));
vi.mock("../useAnalyzeRunner", () => ({ useAnalyzeRunner: () => {} }));
vi.mock("../components/ErrorMetadataPanel", () => ({
  default: () => null,
  LinearTeamPicker: () => null,
}));
vi.mock("../components/OverviewTab", () => ({ default: () => null }));
vi.mock("../components/TracesTab", async () => {
  const { useEffect } = await import("react");
  const TracesTabStub = () => {
    useEffect(() => {
      navMock.tracesTabMounts += 1;
    }, []);
    return null;
  };
  return { default: TracesTabStub };
});
vi.mock("../components/TrendsTab", () => ({ default: () => null }));
vi.mock("../components/ClusterHeadlineCard", () => ({ default: () => null }));
vi.mock("../components/AnalyzeTab", () => ({ default: () => null }));
vi.mock("../epoch/IssueEpochAction", () => ({ default: () => null }));
vi.mock("../epoch/IssueEpochStrip", () => ({ default: () => null }));
vi.mock("../epoch/RunEpochDrawer", () => ({ default: () => null }));
vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { FIX_MY_AGENT: "fix_my_agent" },
  useFeatureAllowed: () => ({ allowed: true, isLoading: false }),
}));
vi.mock("src/api/errorFeed/epochFromIssue", () => ({
  useIssueEpoch: () => ({ status: null, known: true }),
}));

describe("ErrorFeedDetailView pagination window and total count", () => {
  beforeEach(() => {
    navMock.listCalls = [];
    navMock.total = 230;
    useErrorFeedStore.setState({
      page: 0,
      pageSize: 25,
      activeTab: "overview",
    });
  });

  it("centers the 200-item navigation window around the list offset", () => {
    expect(computeNavWindowOffset(0)).toBe(0);
    expect(computeNavWindowOffset(50)).toBe(0);
    expect(computeNavWindowOffset(225)).toBe(125);
  });

  it("shows the real server total instead of capping the counter at 200", () => {
    navMock.clusterId = "E-001";
    render(<ErrorFeedDetailView />);
    expect(screen.getByText("1 / 230")).toBeInTheDocument();
  });

  it("keeps prev/next navigation and counter working past issue 200", () => {
    useErrorFeedStore.setState({ page: 9, pageSize: 25 }); // offset = 225
    navMock.clusterId = "E-226";
    render(<ErrorFeedDetailView />);
    expect(screen.getByText("226 / 230")).toBeInTheDocument();
    expect(screen.getByLabelText("Previous issue")).not.toBeDisabled();
    expect(screen.getByLabelText("Next issue")).not.toBeDisabled();
    expect(navMock.listCalls.at(-1)?.offset).toBe(125);
  });

  it("remounts the Traces tab only when the issue changes", () => {
    navMock.clusterId = "E-001";
    navMock.tracesTabMounts = 0;
    useErrorFeedStore.setState({ activeTab: "traces" });

    const { rerender } = render(<ErrorFeedDetailView />);
    expect(navMock.tracesTabMounts).toBe(1);

    rerender(<ErrorFeedDetailView />);
    expect(navMock.tracesTabMounts).toBe(1);

    navMock.clusterId = "E-002";
    rerender(<ErrorFeedDetailView />);
    expect(navMock.tracesTabMounts).toBe(2);
  });
});
