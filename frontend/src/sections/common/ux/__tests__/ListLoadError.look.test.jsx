import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import ListLoadError from "../ListLoadError";

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));

// A list's read failure is drawn like an empty state: a framed tile, a
// readable title and a body in the secondary text colour.
describe("ListLoadError look", () => {
  it("frames the icon in a 40 px rounded-square tile with the error tint", () => {
    render(
      <ListLoadError thing="datasets" cause="server" onRetry={() => {}} />,
    );
    const tile = screen.getByTestId("error-state-icon");
    const style = getComputedStyle(tile);
    expect(style.width).toBe("40px");
    expect(style.height).toBe("40px");
    expect(style.borderRadius).not.toBe("50%");
    expect(style.borderRadius).not.toBe("");
    expect(style.backgroundColor).toBe("rgb(254, 242, 242)");
    expect(tile.querySelector("[data-icon]")).not.toBeNull();
  });

  it("reads at the empty-state title size, with the body in the secondary colour", () => {
    render(
      <ListLoadError thing="datasets" cause="server" onRetry={() => {}} />,
    );
    const title = screen.getByText("Couldn't load datasets");
    const body = screen.getByText("Try again in a moment.");
    const titleSize = parseFloat(getComputedStyle(title).fontSize);
    const bodySize = parseFloat(getComputedStyle(body).fontSize);
    expect(titleSize).toBeGreaterThanOrEqual(13);
    expect(bodySize).toBeGreaterThanOrEqual(12);
    expect(getComputedStyle(body).color).toBe("rgb(82, 82, 91)");
  });
});
