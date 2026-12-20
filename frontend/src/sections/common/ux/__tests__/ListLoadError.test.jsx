import React from "react";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import ListLoadError from "../ListLoadError";

describe("ListLoadError copy and offset", () => {
  it("says what to do, without codes or ids", () => {
    render(
      <ListLoadError
        thing="scenarios"
        onRetry={() => {}}
        error={{ response: { status: 500, data: { detail: "boom" } } }}
      />,
    );
    expect(screen.getByText("Couldn't load scenarios")).toBeInTheDocument();
    expect(screen.getByText("Try again in a moment.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again" })).toBeVisible();
    expect(screen.getByRole("alert").textContent).not.toMatch(/500|boom|id/i);
  });

  it("sits at one fixed top offset for every list", () => {
    render(<ListLoadError thing="agents" onRetry={() => {}} />);
    const style = getComputedStyle(screen.getByRole("alert"));
    expect(style.marginTop).toBe("0px");
    expect(style.paddingTop).toBe("48px");
  });

  it("keeps the offset when a caller passes its own spacing", () => {
    render(
      <ListLoadError
        thing="agents"
        onRetry={() => {}}
        sx={{ pt: 20, mt: 9 }}
      />,
    );
    const style = getComputedStyle(screen.getByRole("alert"));
    expect(style.marginTop).toBe("0px");
    expect(style.paddingTop).toBe("48px");
  });
});
