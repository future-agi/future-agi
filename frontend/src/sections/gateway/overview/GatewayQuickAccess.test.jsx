import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import GatewayQuickAccess, {
  formatConnectorsQuickCaption,
} from "./GatewayQuickAccess";

// The Overview's quick access row: Models, Connectors, Providers and Gateway
// keys, each one link. Never displays hardcoded connector/tool marketing counts.
describe("the AI Gateway quick access row", () => {
  it("formats connector captions dynamically without hardcoded or false verified claims", () => {
    expect(formatConnectorsQuickCaption(null)).toBe("SaaS apps & MCP servers");
    expect(formatConnectorsQuickCaption({ total: 0 })).toBe(
      "SaaS apps & MCP servers",
    );
    expect(
      formatConnectorsQuickCaption({
        total: 2404,
        connectable: 1926,
        verified: 0,
        inlineTools: 25480,
      }),
    ).toBe("1,926 ready of 2,404 listed · 25,480 catalog tools");
    expect(
      formatConnectorsQuickCaption({
        total: 100,
        connectable: 100,
        verified: 12,
        inlineTools: 340,
      }),
    ).toBe("12 verified · 100 catalog-listed · 340 catalog tools");
  });

  it("links to Models, Connectors, Providers and Gateway keys without hardcoded 2,404/27,033 copy", () => {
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
    const connectorsTile = screen.getByTestId("quick-access-connectors");
    expect(within(connectorsTile).getByText("SaaS apps & MCP servers")).toBeVisible();
    expect(connectorsTile).not.toHaveTextContent(/2,404|27,033|verified/i);
  });

  it("renders dynamic live connector counts when connectorSummary is supplied", () => {
    render(
      <GatewayQuickAccess
        connectorSummary={{
          total: 2404,
          connectable: 398,
          verified: 0,
          inlineTools: 25480,
        }}
      />,
    );
    const connectorsTile = screen.getByTestId("quick-access-connectors");
    expect(
      within(connectorsTile).getByText(
        "398 ready of 2,404 listed · 25,480 catalog tools",
      ),
    ).toBeVisible();
    expect(connectorsTile).not.toHaveTextContent(/verified/i);
  });
});
