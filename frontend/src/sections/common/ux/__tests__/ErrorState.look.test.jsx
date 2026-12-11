import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import ErrorState from "../ErrorState";

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));

// The error state's icon sits in the same framed tile as the empty states'.
describe("ErrorState icon", () => {
  it("sits in the empty states' 40 px rounded-square tile with an error tint", () => {
    render(
      <ErrorState thing="agents" onRetry={() => {}} detail="Try again." />,
    );
    const tile = screen.getByTestId("error-state-icon");
    const style = getComputedStyle(tile);
    expect(style.width).toBe("40px");
    expect(style.height).toBe("40px");
    expect(style.borderRadius).not.toBe("50%");
    expect(style.borderRadius).not.toBe("");
    // A tinted tile, not the neutral grey of the page behind it.
    expect(style.backgroundColor).toBe("rgb(254, 242, 242)");
    expect(tile.querySelector("[data-icon]")).not.toBeNull();
  });
});
