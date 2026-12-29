import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/projects/Insights/parts", () => ({
  StackedBar: () => null,
}));

const { default: RunReportRail } = await import("../RunReportRail");

const report = (id, sampleSize, extra = {}) => ({
  id,
  name: `Report ${id}`,
  created_at: "2026-12-17T08:00:00Z",
  latest_run: {
    status: "completed",
    sample_size: sampleSize,
    created_at: "2026-12-17T08:00:00Z",
  },
  ...extra,
});

describe("RunReportRail", () => {
  it("opens a saved report and marks the open one", async () => {
    const user = userEvent.setup();
    const onOpen = vi.fn();
    render(
      <RunReportRail
        reports={[report("a", 4), report("b", 9)]}
        selectedId="b"
        onOpen={onOpen}
        onNew={vi.fn()}
      />,
    );

    await user.click(screen.getByRole("button", { name: /Report a/ }));

    expect(onOpen).toHaveBeenCalledWith("a");
    expect(screen.getByRole("button", { name: /Report b/ })).toHaveAttribute(
      "aria-current",
      "true",
    );
  });

  it("starts a new report, and one from a template", async () => {
    const user = userEvent.setup();
    const onNew = vi.fn();
    render(
      <RunReportRail
        reports={[]}
        selectedId={null}
        onOpen={vi.fn()}
        onNew={onNew}
      />,
    );

    await user.click(screen.getByRole("button", { name: "New report" }));
    await user.click(
      screen.getByRole("button", { name: /What are callers asking for\?/ }),
    );

    expect(onNew).toHaveBeenNthCalledWith(1, "failures");
    expect(onNew).toHaveBeenNthCalledWith(2, "usage");
  });

  it("counts one trial as one trial", () => {
    render(
      <RunReportRail
        reports={[report("a", 1), report("b", 4)]}
        selectedId={null}
        onOpen={vi.fn()}
        onNew={vi.fn()}
      />,
    );

    expect(screen.getByText(/^1 trial ·/)).toBeInTheDocument();
    expect(screen.getByText(/^4 trials ·/)).toBeInTheDocument();
    expect(screen.queryByText(/1 trials/)).toBeNull();
  });
});
