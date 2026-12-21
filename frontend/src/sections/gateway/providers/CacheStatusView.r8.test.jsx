// Providers > Cache while the gateway runs no response cache: one empty
// state tile that says what is off, with one way forward (gateway settings
// list the organization sections this gateway runs).
import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "src/utils/test-utils";
import { paths } from "src/routes/paths";
import CacheStatusView from "./CacheStatusView";

const navigate = vi.fn();
vi.mock("react-router-dom", async (orig) => ({
  ...(await orig()),
  useNavigate: () => navigate,
}));
vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: {} }),
}));
vi.mock("./hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({ data: null }),
  useCreateOrgConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../../gateway/settings/OrgConfigEditor", () => ({
  default: () => null,
}));

describe("Providers > Cache with caching off", () => {
  it("shows an icon tile with a title, one line and one action to gateway settings", () => {
    const { container } = render(
      <CacheStatusView
        config={{
          cache: { enabled: true },
          org_sections_enforced: ["budgets"],
        }}
        gatewayId="gw-1"
      />,
    );
    expect(
      screen.getByRole("heading", { name: "Response caching is off" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        /^This gateway does not run a response cache, so no request is answered from cache\. To turn it on, set cache\.enabled: true/,
      ),
    ).toBeInTheDocument();
    expect(container.querySelector(".svg-color")).not.toBeNull();
    const buttons = screen.getAllByRole("button");
    expect(buttons).toHaveLength(1);
    expect(buttons[0]).toHaveAccessibleName("Open gateway settings");
    fireEvent.click(buttons[0]);
    expect(navigate).toHaveBeenCalledWith(paths.dashboard.gateway.settings);
  });

  it("adds the gateway's own reason to the line when it gives one", () => {
    render(
      <CacheStatusView
        config={{
          org_sections_enforced: ["cache"],
          org_sections_not_enforced: { cache: "disabled by node" },
        }}
        gatewayId="gw-1"
      />,
    );
    expect(
      screen.getByText(
        /^This gateway does not run a response cache, so no request is answered from cache\. Reason: disabled by node\. To turn it on/,
      ),
    ).toBeInTheDocument();
  });
});
