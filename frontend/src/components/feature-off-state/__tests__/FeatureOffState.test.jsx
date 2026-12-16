import React from "react";
import { fireEvent, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { render } from "src/utils/test-utils";

import FeatureOffState from "../FeatureOffState";

const PROPS = {
  title: "Reports",
  summary: "Share scheduled reports with your team.",
  status: "Reports aren't turned on",
  adminLine: "An administrator can turn them on for this deployment.",
  docsHref: "https://docs.example.com/reports",
  adminDetails: (
    <p>
      Set <code>REPORTS_ENABLED=1</code> and restart the server.
    </p>
  ),
};

describe("FeatureOffState", () => {
  it("draws a page header, the off status and one real step", () => {
    const { container } = render(<FeatureOffState {...PROPS} />);
    // Every icon on the card is in the offline bundle (no fallback glyph).
    expect(container.querySelector("[data-missing-icon]")).toBeNull();
    expect(
      screen.getByRole("heading", { level: 1, name: "Reports" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Share scheduled reports with your team."),
    ).toBeInTheDocument();
    const section = screen.getByRole("region", {
      name: "Reports aren't turned on",
    });
    expect(
      within(section).getByRole("link", { name: /Read setup guide/ }),
    ).toHaveAttribute("href", "https://docs.example.com/reports");
    expect(
      within(section).getByRole("button", { name: "Copy link for your admin" }),
    ).toBeInTheDocument();
  });

  it("leaves the header to the page frame when asked", () => {
    render(<FeatureOffState {...PROPS} showHeader={false} />);
    expect(screen.queryByRole("heading", { level: 1 })).toBeNull();
    expect(
      screen.getByRole("heading", {
        level: 2,
        name: "Reports aren't turned on",
      }),
    ).toBeInTheDocument();
  });

  it("mounts the admin details only when For admins is opened", () => {
    const { container } = render(<FeatureOffState {...PROPS} />);
    expect(container.textContent).not.toContain("REPORTS_ENABLED");
    const toggle = screen.getByRole("button", { name: "For admins" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).not.toHaveAttribute("aria-controls");
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("REPORTS_ENABLED=1")).toBeVisible();
  });

  it("shows no For admins section without admin details", () => {
    render(<FeatureOffState {...PROPS} adminDetails={undefined} />);
    expect(screen.queryByRole("button", { name: "For admins" })).toBeNull();
  });
});
