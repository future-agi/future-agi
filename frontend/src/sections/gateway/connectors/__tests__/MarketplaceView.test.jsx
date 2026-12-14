import { describe, expect, it } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";

import MarketplaceView from "../components/MarketplaceView";
import { catalogReadiness } from "../readiness-cutover";

// OME-1894: the Marketplace view renders the catalog model's Connected filter
// and count. Server cards are shaped as the catalog API builds them from the
// gateway's /-/mcp/status (agentcc/views/connector_catalog.py).
function publicApp(id, name, server) {
  return {
    id,
    name,
    description: `${name} documentation`,
    providers: [{ id: "official", credential: { mode: "none", kind: "none" } }],
    servers: [
      {
        server_id: id,
        catalog_ref: `${id}/official@1.0.0`,
        provider: "official",
        credential_mode: "none",
        enabled: true,
        ...server,
      },
    ],
  };
}

const healthy = (tools) => ({
  connected: true,
  reachable: true,
  healthy: true,
  discovered: true,
  tool_count: tools,
  status: "healthy",
  last_discovered_at: "2026-12-13T12:00:00Z",
});

const AWS = publicApp("aws-knowledge", "AWS Knowledge", healthy(2));
const CLOUDFLARE = publicApp("cloudflare-docs", "Cloudflare Docs", healthy(3));
// Saved, but the gateway reports it unhealthy.
const UNREACHABLE = publicApp("unreachable-docs", "Unreachable Docs", {
  connected: false,
  reachable: false,
  healthy: false,
  discovered: false,
  tool_count: 0,
  status: "unreachable",
});
// The gateway status call failed: the API returns {} for it, so the server
// reads connected=true with reachable=null and nothing discovered.
const STATUS_FAILED = publicApp("status-failed-docs", "Status Failed Docs", {
  connected: true,
  reachable: null,
  healthy: null,
  discovered: false,
  tool_count: 0,
  status: "configured",
  last_discovered_at: null,
});
const NOT_ADDED = {
  id: "github",
  name: "GitHub",
  providers: [
    { id: "official", credential: { mode: "shared", kind: "api_key" } },
  ],
  servers: [],
};

const APPS = [AWS, CLOUDFLARE, UNREACHABLE, STATUS_FAILED, NOT_ADDED];

const readinessFor = (app) =>
  catalogReadiness(app, {
    cutover: true,
    orgId: "org-1",
    gatewayId: "gw-1",
    catalogCurrent: true,
    switchState: "on",
  });

function renderView(props = {}) {
  return render(
    <MarketplaceView apps={APPS} readinessFor={readinessFor} {...props} />,
  );
}

const rowIds = () =>
  screen
    .queryAllByTestId(/^marketplace-row-/)
    .map((row) => row.dataset.testid.replace("marketplace-row-", ""));

describe("Connectors Marketplace view (OME-1894)", () => {
  it("counts the two discovered public connectors under Connected", () => {
    renderView();
    expect(screen.getByRole("button", { name: "All (5)" })).toBeInTheDocument();
    const connected = screen.getByRole("button", { name: "Connected (2)" });

    fireEvent.click(connected);
    expect(rowIds()).toEqual(["aws-knowledge", "cloudflare-docs"]);
    for (const id of ["aws-knowledge", "cloudflare-docs"]) {
      expect(
        within(screen.getByTestId(`marketplace-row-${id}`)).getByText(
          "Connected",
        ),
      ).toBeInTheDocument();
    }
  });

  it("shows a saved but unreachable connector as Not confirmed, with the reason, and does not count it", () => {
    renderView();
    const row = screen.getByTestId("marketplace-row-unreachable-docs");
    expect(within(row).getByText("Not confirmed")).toBeInTheDocument();
    expect(
      within(row).getByText(/The gateway can't reach Unreachable Docs/),
    ).toBeInTheDocument();
    expect(within(row).queryByText("Connected")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Connected (2)" }));
    expect(rowIds()).not.toContain("unreachable-docs");
  });

  it("shows a connector as not confirmed when the gateway status call failed", () => {
    renderView();
    const row = screen.getByTestId("marketplace-row-status-failed-docs");
    expect(within(row).getByText("Not confirmed")).toBeInTheDocument();
    expect(
      within(row).getByText(/hasn't confirmed it can reach it yet/),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Connected (2)" }));
    expect(rowIds()).not.toContain("status-failed-docs");
  });

  it("combines search with the filter, and clearing search restores the filtered list", () => {
    renderView();
    fireEvent.click(screen.getByRole("button", { name: "Connected (2)" }));
    const search = screen.getByRole("textbox", { name: "Search connectors" });

    fireEvent.change(search, { target: { value: "cloudflare" } });
    expect(rowIds()).toEqual(["cloudflare-docs"]);

    fireEvent.change(search, { target: { value: "unreachable" } });
    expect(rowIds()).toEqual([]);
    expect(
      screen.getByText("No connectors match your search"),
    ).toBeInTheDocument();

    fireEvent.change(search, { target: { value: "" } });
    expect(rowIds()).toEqual(["aws-knowledge", "cloudflare-docs"]);
  });

  it('shows "No confirmed connections" when nothing is confirmed', () => {
    renderView({ apps: [UNREACHABLE, STATUS_FAILED, NOT_ADDED] });
    fireEvent.click(screen.getByRole("button", { name: "Connected (0)" }));
    expect(screen.getByText("No confirmed connections")).toBeInTheDocument();
    expect(rowIds()).toEqual([]);
  });
});
