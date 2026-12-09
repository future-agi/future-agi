import { describe, it, expect, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import FilterChips from "../FilterChips";

// The trace list's Bookmarked filter is a list-only query param, not an
// extraFilter row, but it reads as one more removable chip in the same row.
describe("FilterChips Bookmarked chip", () => {
  const bookmarkedChip = () =>
    screen
      .getByText("Bookmarked")
      .closest("[data-filter-chip-column='bookmarked']");

  it("shows a Bookmarked chip on its own, with Clear", () => {
    render(
      <FilterChips
        extraFilters={[]}
        bookmarkedOnly
        onClearBookmarked={vi.fn()}
        onRemoveFilter={vi.fn()}
        onClearAll={vi.fn()}
      />,
    );

    expect(bookmarkedChip()).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Clear" })).toBeInTheDocument();
  });

  it("shows the Bookmarked chip next to filter chips", () => {
    render(
      <FilterChips
        extraFilters={[
          {
            column_id: "latency",
            filter_config: { filter_op: "more_than", filter_value: 7 },
          },
        ]}
        bookmarkedOnly
        onClearBookmarked={vi.fn()}
        onRemoveFilter={vi.fn()}
        onClearAll={vi.fn()}
      />,
    );

    expect(bookmarkedChip()).toBeInTheDocument();
    expect(screen.getByText("Latency")).toBeInTheDocument();
  });

  it("clears only the bookmark filter from the chip's delete", async () => {
    const user = userEvent.setup();
    const onClearBookmarked = vi.fn();
    const onRemoveFilter = vi.fn();
    render(
      <FilterChips
        extraFilters={[
          {
            column_id: "latency",
            filter_config: { filter_op: "more_than", filter_value: 7 },
          },
        ]}
        bookmarkedOnly
        onClearBookmarked={onClearBookmarked}
        onRemoveFilter={onRemoveFilter}
        onClearAll={vi.fn()}
      />,
    );

    await user.click(within(bookmarkedChip()).getByTestId("CancelIcon"));

    expect(onClearBookmarked).toHaveBeenCalledTimes(1);
    expect(onRemoveFilter).not.toHaveBeenCalled();
  });

  it("shows no Bookmarked chip when the filter is off", () => {
    const { container } = render(
      <FilterChips
        extraFilters={[]}
        bookmarkedOnly={false}
        onClearBookmarked={vi.fn()}
        onRemoveFilter={vi.fn()}
        onClearAll={vi.fn()}
      />,
    );

    expect(container.firstChild).toBeNull();
    expect(screen.queryByText("Bookmarked")).not.toBeInTheDocument();
  });
});
