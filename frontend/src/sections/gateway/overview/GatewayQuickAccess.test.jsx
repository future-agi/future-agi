import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import { CATALOG_PARITY_STATS } from "../connectors/parity-tools-catalog.generated";
import GatewayQuickAccess, {
  CONNECTOR_COUNT,
  NATIVE_TOOL_COUNT,
} from "./GatewayQuickAccess";

// The Overview's quick access row: Models, Connectors, Providers and Gateway
// keys, each one link. The connector counts it states are the catalog's own.
describe("the AI Gateway quick access row", () => {
  it("states the connector catalog's own counts", () => {
    expect(CONNECTOR_COUNT).toBe(CATALOG_PARITY_STATS.connectorCount);
    expect(NATIVE_TOOL_COUNT).toBe(CATALOG_PARITY_STATS.toolCount);
  });

  it("links to Models, Connectors, Providers and Gateway keys", () => {
    render(<GatewayQuickAccess />);
    const nav = screen.getByRole("navigation", {
      name: "AI Gateway quick access",
    });
    const links = within(nav).getAllByRole("link");
    expect(links.map((link) => link.getAttribute("href"))).toEqual([
      "/dashboard/gateway/models",
      "/dashboard/gateway/connectors",
      "/dashboard/gateway/providers",
      "/dashboard/gateway/keys",
    ]);
    expect(
      within(screen.getByTestId("quick-access-connectors")).getByText(
        "2,404 connectors · 27,033 native tools",
      ),
    ).toBeVisible();
  });
});
