import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import StackedCardsSkeleton from "../StackedCardsSkeleton";

describe("StackedCardsSkeleton", () => {
  it("renders three cards by default with the stacked card box", () => {
    render(<StackedCardsSkeleton />);
    const cards = screen.getAllByTestId("stacked-card-skeleton");
    expect(cards).toHaveLength(3);
    expect(getComputedStyle(cards[0]).borderRadius).toBe("8px");
    expect(screen.getByTestId("stacked-cards-skeleton")).toHaveAttribute(
      "aria-busy",
      "true",
    );
  });

  it("takes a count", () => {
    render(<StackedCardsSkeleton count={4} />);
    expect(screen.getAllByTestId("stacked-card-skeleton")).toHaveLength(4);
  });
});
