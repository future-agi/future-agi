import React from "react";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup } from "@testing-library/react";
import { render, screen, within } from "src/utils/test-utils";

import { heldReason } from "../catalog-model";
import IntegrationsGrid from "../components/IntegrationsGrid";

// Every held app's row says why that app is held, in its own plain words:
// the Google and Microsoft sign-in gates, a sign-in this deployment has not
// opened, and an app that only runs as a local setup. The reason wraps
// rather than being cut mid-word, and at 390 px (where the Auth and Tier
// columns are hidden) it is the row's second line.
const { media } = vi.hoisted(() => ({ media: { narrow: false } }));

vi.mock("@mui/material/useMediaQuery", () => ({
  default: () => media.narrow,
}));
vi.mock("ag-grid-react", async () => {
  const { AgGridReact } = await import("./ag-grid-mock");
  return { AgGridReact };
});
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

afterEach(() => {
  cleanup();
  media.narrow = false;
});

const bundle = JSON.parse(
  readFileSync(
    resolve(
      process.cwd(),
      "../futureagi/agentcc/connector_catalog/catalog.json",
    ),
    "utf8",
  ),
);

// A held app as the catalog API lists it: its card, status coming_soon, no
// provider, and the auth kind of its default provider (null for a shape the
// Console has no word for, such as a local setup).
const AUTH_KINDS = {
  api_key: "api_key",
  basic: "api_key",
  service_account: "api_key",
  mcp_oauth: "oauth_dcr",
  none: "none",
};
function authKindOf(record) {
  const kind = record?.auth?.kind;
  if (AUTH_KINDS[kind]) return AUTH_KINDS[kind];
  if (kind === "oauth2") {
    const registration = record.auth.oauth2?.registration || [];
    return registration.includes("dcr") || registration.includes("cimd")
      ? "oauth_dcr"
      : "oauth_client_needed";
  }
  return null;
}
const heldCard = (app) => {
  const record = bundle.providers.find(
    (provider) =>
      provider.app === app.id && provider.id === app.defaultProvider,
  );
  return {
    id: app.id,
    name: app.name,
    group: app.group,
    vendor: { name: app.vendor.name },
    status: "coming_soon",
    default_provider: null,
    providers: [],
    servers: [],
    auth_kind: authKindOf(record),
  };
};
const byId = new Map(bundle.apps.map((app) => [app.id, app]));
const card = (id) => heldCard(byId.get(id));

describe("a held app's own reason", () => {
  it("covers every held kind in the bundled catalogue with its own words", () => {
    // The Google and Microsoft gates, a sign-in a deployment has not opened
    // (Slack registers its own client, Figma registers itself), and a local
    // setup only (AWS).
    expect(heldReason(card("gmail"))).toBe(
      "Google sign-in is not open in this deployment yet.",
    );
    expect(heldReason(card("microsoft-teams"))).toBe(
      "Microsoft sign-in is not open in this deployment yet.",
    );
    expect(heldReason(card("slack"))).toBe(
      "Slack sign-in is not open in this deployment yet.",
    );
    expect(heldReason(card("figma"))).toBe(
      "Figma sign-in is not open in this deployment yet.",
    );
    expect(heldReason(card("aws"))).toBe(
      "Amazon Web Services runs only as a local setup on your own machine, which this deployment cannot connect.",
    );
    const generic = "This app's connection is not finished yet.";
    for (const app of bundle.apps) {
      expect(heldReason(heldCard(app)), app.id).not.toBe(generic);
    }
  });

  it("wraps the desktop reason without a line limit", () => {
    render(
      <IntegrationsGrid apps={[card("microsoft-teams")]} onOpen={() => {}} />,
    );
    const row = screen.getByTestId("row-microsoft-teams");
    const reason = within(row).getByText(
      /Microsoft sign-in is not open in this deployment yet\./,
    );
    const style = window.getComputedStyle(reason);
    expect(style.whiteSpace).not.toBe("nowrap");
    expect(style.textOverflow).not.toBe("ellipsis");
    expect(style.webkitLineClamp || style.WebkitLineClamp).not.toBe("2");
    expect(style.overflow).not.toBe("hidden");
  });

  it("wraps the mobile reason without a line limit", () => {
    media.narrow = true;
    render(
      <IntegrationsGrid
        apps={[card("gmail"), card("slack")]}
        canConnect
        onOpen={() => {}}
      />,
    );
    const gmail = screen.getByTestId("row-gmail");
    expect(
      within(gmail).getByText("Not available in this release"),
    ).toBeInTheDocument();
    const reason = within(gmail).getByText(
      "Google sign-in is not open in this deployment yet.",
    );
    const style = window.getComputedStyle(reason);
    expect(reason).toBeInTheDocument();
    expect(style.whiteSpace).not.toBe("nowrap");
    expect(style.webkitLineClamp || style.WebkitLineClamp).not.toBe("2");
    expect(style.overflow).not.toBe("hidden");
    const slack = screen.getByTestId("row-slack");
    expect(
      within(slack).getByText(
        "Slack sign-in is not open in this deployment yet.",
      ),
    ).toBeInTheDocument();
  });
});
