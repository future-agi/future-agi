import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import ConfigNotAppliedBanner from "../ConfigNotAppliedBanner";

// R-LIT classified (API copy): what validate_org_config answers for a config
// the gateway's contract refuses.
const REASON =
  "The gateway cannot accept this config. routing.conditional_routes.0.value: Input should be a finite number";

describe("ConfigNotAppliedBanner", () => {
  it.each([
    ["no delivery", undefined],
    ["a config the gateway took", { skipped: false, error: null }],
  ])("shows nothing for %s", (_name, delivery) => {
    render(<ConfigNotAppliedBanner delivery={delivery} />);
    expect(screen.queryByTestId("config-not-applied-banner")).toBeNull();
  });

  it("names the server's reason and where to fix the config", () => {
    render(
      <ConfigNotAppliedBanner delivery={{ skipped: true, error: REASON }} />,
    );
    const banner = screen.getByTestId("config-not-applied-banner");
    expect(banner).toHaveTextContent(
      "The gateway did not apply your active config",
    );
    expect(banner).toHaveTextContent(REASON);
    expect(screen.getByRole("link", { name: "Org config" })).toHaveAttribute(
      "href",
      "/dashboard/gateway/settings?tab=org-config",
    );
  });

  it("still warns when the server gives no reason", () => {
    render(
      <ConfigNotAppliedBanner delivery={{ skipped: true, error: null }} />,
    );
    expect(screen.getByTestId("config-not-applied-banner")).toHaveTextContent(
      /Until this is fixed, the gateway runs without this organization's settings/,
    );
  });
});
