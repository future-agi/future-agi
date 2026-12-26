import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import AnalyzeTab from "../AnalyzeTab";
import ClusterHeadlineCard from "../ClusterHeadlineCard";
import { useErrorFeedStore } from "../../store";
import { hydrateFromCache } from "../../clusterAnalyzeSocket";

vi.mock("../../useAnalyzeRunner", () => ({
  useFollowUpRunner: () => ({ runFollowUp: vi.fn() }),
}));

const cluster = {
  cluster_id: "S-RCA-BILL-1",
  project_id: "proj-1",
  source: "scanner",
  error: { name: "Tool call retries exhaust budget" },
  trace_count: 42,
  description: "The agent retries the same failing tool call.",
  fix_hypothesis: "Stop retrying after an explicit validation error.",
  falsifier: "Retries still loop when validation errors are handled.",
  rca: {
    synthesis: "Repeated retries on invalid arguments.",
    fix: "Return early on validation errors.",
    confidence: "H",
  },
};

describe("Root-cause analysis billing tooltips", () => {
  beforeEach(() => {
    useErrorFeedStore.setState({
      analyzeThreadsByCluster: {},
      analyzePendingStartByCluster: {},
    });
  });

  it("describes measured usage billing on the Explain in depth tooltip", async () => {
    render(<AnalyzeTab error={cluster} />);

    const button = screen.getByRole("button", { name: "Explain in depth" });
    await userEvent.hover(button);

    expect(
      await screen.findByText("Billed by measured usage"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/1 credit/i)).not.toBeInTheDocument();
  });

  it("describes measured usage billing on the AnalyzeTab Re-run tooltip", async () => {
    hydrateFromCache({
      clusterId: cluster.cluster_id,
      rca: cluster.rca,
    });

    render(<AnalyzeTab error={cluster} />);

    const rerunButton = await screen.findByRole("button", { name: "Re-run" });
    await userEvent.hover(rerunButton);

    expect(
      await screen.findByText(
        "Re-run with current cluster state (billed by measured usage)",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/1 credit/i)).not.toBeInTheDocument();
  });

  it("describes measured usage billing on the ClusterHeadlineCard re-run tooltip", async () => {
    render(<ClusterHeadlineCard error={cluster} />);

    const trigger = screen.getByLabelText(
      "Re-run analysis (billed by measured usage)",
    );
    expect(trigger).toBeInTheDocument();
    expect(screen.queryByLabelText(/1 credit/i)).not.toBeInTheDocument();
  });
});
