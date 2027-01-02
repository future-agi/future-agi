import { describe, expect, it, vi } from "vitest";
import { QueryClient } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import TestExecutionDetailTabs from "../TestExecutionDetailTabs";
import FixMyAgentHeader from "../FixMyAgentDrawer/FixMyAgentHeader";
import FixableRecommendations from "../FixMyAgentDrawer/FixableRecommendations";

const mockBlocked = vi.hoisted(() => ({
  current: { disabled: false, reason: "", checking: false },
}));

// The open check reads the run's calls; here the panel is open.
vi.mock("../common", async (importOriginal) => ({
  ...(await importOriginal()),
  useFixMyAgentBlocked: () => mockBlocked.current,
}));

// The panel says what it does, as its Environments equivalent does.
const OLD_NAMES = /fix my agent|optimize my agent/i;

describe("Run Simulation's Debug failures panel", () => {
  it("opens from a Debug failures button", () => {
    render(
      <TestExecutionDetailTabs
        tabs={[]}
        currentTab=""
        onTabChange={vi.fn()}
        agentType="voice"
      />,
    );
    expect(
      screen.getByRole("button", { name: "Debug failures" }),
    ).toBeInTheDocument();
    expect(screen.queryByText(OLD_NAMES)).toBeNull();
  });

  it("is headed Debug failures", () => {
    render(<FixMyAgentHeader onClose={vi.fn()} />);
    expect(screen.getByText("Debug failures")).toBeInTheDocument();
    expect(screen.queryByText(OLD_NAMES)).toBeNull();
  });

  // Environments opens the same optimization form from "Launch optimization".
  it("offers to launch an optimization", () => {
    const queryClient = new QueryClient();
    queryClient.setQueryData(["capabilities"], {
      data: { features: { optimization: { allowed: true } } },
    });
    render(
      <FixableRecommendations
        summary="Callers are put on hold too long."
        domainLevelFixableRecommendations={[]}
        agentLevelFixableRecommendations={[]}
        refetch={vi.fn()}
      />,
      { queryClient },
    );
    expect(
      screen.getByRole("button", { name: "Launch optimization" }),
    ).toBeInTheDocument();
    expect(screen.queryByText(OLD_NAMES)).toBeNull();
  });

  it("disables Debug failures with aria-busy while checking", () => {
    mockBlocked.current = { disabled: true, reason: "", checking: true };
    try {
      render(
        <TestExecutionDetailTabs
          tabs={[]}
          currentTab=""
          onTabChange={vi.fn()}
          agentType="voice"
        />,
      );
      const btn = screen.getByRole("button", { name: "Debug failures" });
      expect(btn).toBeDisabled();
      expect(btn).toHaveAttribute("aria-busy", "true");
      expect(btn.querySelector('[role="progressbar"]')).toBeNull();
    } finally {
      mockBlocked.current = { disabled: false, reason: "", checking: false };
    }
  });
});
