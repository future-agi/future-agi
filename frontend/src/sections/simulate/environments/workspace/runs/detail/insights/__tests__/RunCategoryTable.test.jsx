import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/projects/Insights/parts", () => ({
  NotableChip: () => null,
  Swatch: () => null,
}));

const category = (id, name, count, extra = {}) => ({
  id,
  name,
  level: 1,
  stats: { count, share: count / 10 },
  notable: [],
  ...extra,
});
const mocks = vi.hoisted(() => ({ tree: [] }));
vi.mock("src/sections/projects/Insights/reportContext", () => ({
  useReport: () => ({ tree: mocks.tree, colorOf: () => "#123456" }),
}));
vi.mock("src/sections/projects/Insights/insightsDistribution", () => ({
  // Largest first, as the real sort does for count/desc.
  sortCategoryTree: (tree) =>
    [...tree].sort((a, b) => b.stats.count - a.stats.count),
}));

const { default: RunCategoryTable } = await import("../RunCategoryTable");

describe("RunCategoryTable", () => {
  it("lists categories largest first, with their trial counts", () => {
    mocks.tree = [category("a", "Small", 2), category("b", "Large", 7)];
    render(<RunCategoryTable onOpenCategory={vi.fn()} />);

    const rows = screen.getAllByRole("row").slice(1);
    expect(within(rows[0]).getByText("Large")).toBeVisible();
    expect(within(rows[1]).getByText("Small")).toBeVisible();
    expect(screen.getByText("Categories 2")).toBeVisible();
  });

  it("opens a category's trials from its name, once", async () => {
    const user = userEvent.setup();
    const onOpenCategory = vi.fn();
    mocks.tree = [category("a", "Skips the check", 3)];
    render(<RunCategoryTable onOpenCategory={onOpenCategory} />);

    await user.click(
      screen.getByRole("button", {
        name: "See the 3 trials in Skips the check",
      }),
    );

    expect(onOpenCategory).toHaveBeenCalledTimes(1);
    expect(onOpenCategory).toHaveBeenCalledWith("a");
  });

  it("shows a category's parts on request and opens a part", async () => {
    const user = userEvent.setup();
    const onOpenCategory = vi.fn();
    mocks.tree = [
      category("a", "Skips the check", 5, {
        expandable: true,
        childRows: [category("a1", "Never asks", 3, { level: 2 })],
      }),
    ];
    render(<RunCategoryTable onOpenCategory={onOpenCategory} />);
    expect(screen.queryByText("Never asks")).toBeNull();

    await user.click(
      screen.getByRole("button", { name: "Show the parts of Skips the check" }),
    );
    await user.click(
      screen.getByRole("button", { name: "See the 3 trials in Never asks" }),
    );

    expect(onOpenCategory).toHaveBeenCalledWith("a1");
    await user.click(screen.getByRole("button", { name: "Collapse all" }));
    expect(screen.queryByText("Never asks")).toBeNull();
  });
});
