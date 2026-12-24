import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import ErrorState from "../ErrorState";
import { setLaunchVisibilityProvider } from "src/utils/launchVisibility";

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

  it("hides Request id in launch mode and shows it when errors.requestId is enabled", () => {
    setLaunchVisibilityProvider({
      isLaunchBuild: () => true,
      isSurfaceShown: (id) => id !== "errors.requestId",
    });
    const { rerender } = render(
      <ErrorState
        thing="agents"
        onRetry={() => {}}
        requestId="req-123"
        error={{ requestId: "err-456" }}
      />,
    );
    expect(screen.queryByText(/Request id/i)).toBeNull();
    expect(screen.queryByText("req-123")).toBeNull();

    setLaunchVisibilityProvider({
      isLaunchBuild: () => false,
      isSurfaceShown: () => true,
    });
    rerender(
      <ErrorState
        thing="agents"
        onRetry={() => {}}
        requestId="req-123"
        error={{ requestId: "err-456" }}
      />,
    );
    expect(screen.getByText(/Request id/i)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Copy request id" }),
    ).toBeInTheDocument();
    setLaunchVisibilityProvider(null);
  });

  it("offers the answer's request id in a release build, and no other id", () => {
    const { rerender } = render(
      <ErrorState
        thing="agents"
        error={{ responseHeaders: { "x-request-id": "req-789" } }}
      />,
    );
    expect(
      screen.getByRole("button", { name: "Copy request id" }),
    ).toBeInTheDocument();
    rerender(<ErrorState thing="agents" error={{ requestId: "err-456" }} />);
    expect(screen.queryByText(/Request id/i)).toBeNull();
  });
});
