import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

vi.mock("src/components/status-badge", () => ({
  default: ({ label }) => <div>{label}</div>,
}));

const { default: RunReadingProgress } = await import("../RunReadingProgress");

describe("RunReadingProgress", () => {
  it("shows how far the reading is once the server counts it", () => {
    render(
      <RunReadingProgress
        title="Where is the agent failing?"
        runLabel="Run 2"
        run={{ progress: { total: 40, done: 10 }, sample_size: 40 }}
      />,
    );

    expect(screen.getByText("Where is the agent failing?")).toBeVisible();
    expect(
      screen.getByText(
        "Reading 40 trials from Run 2 and grouping what it finds…",
      ),
    ).toBeVisible();
    expect(
      screen.getByRole("progressbar", { name: "Reading 40 trials" }),
    ).toHaveAttribute("aria-valuenow", "25");
  });

  it("keeps the bar moving, and names no count, before the server has one", () => {
    render(
      <RunReadingProgress title="Q" runLabel="Run 2" run={{ progress: {} }} />,
    );

    const bar = screen.getByRole("progressbar", { name: "Reading the trials" });
    expect(bar).not.toHaveAttribute("aria-valuenow");
  });
});
