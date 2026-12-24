import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { GatewayContext } from "../../context/GatewayContext";
import OrgConfigEditor from "../OrgConfigEditor";
import { sectionEnforcement } from "../sectionEnforcement";
import { CACHE_SETUP_DOCS_URL } from "../../utils/cacheSetup";

vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "default" }),
}));

vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({
    isLoading: false,
    data: {
      gateway: {
        status: "healthy",
        cache_enabled: false,
        org_sections_enforced: [],
      },
      org_sections_enforced: [],
    },
  }),
  useProviderHealth: () => ({
    data: null,
    isLoading: false,
    isError: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true, disabledReason: null }),
}));

describe("OrgConfigEditor Cache tab and sectionEnforcement", () => {
  it("renders the real OrgConfigEditor on the Cache tab without ReferenceError and shows setup docs link", () => {
    render(
      <GatewayContext.Provider
        value={{ hosted: false, deploymentModeConfirmed: true }}
      >
        <OrgConfigEditor
          open
          onClose={vi.fn()}
          onSave={vi.fn()}
          initialTab={3}
          gatewayCacheEnabled={false}
          initialConfig={{ cache: { enabled: false } }}
        />
      </GatewayContext.Provider>,
    );

    fireEvent.click(screen.getByRole("tab", { name: "Cache" }));

    expect(
      screen.getByRole("checkbox", { name: /Enable Response Cache/i }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("gateway-cache-setup-notice")).toBeInTheDocument();
    const docsLink = screen.getByRole("link", {
      name: "How to enable the gateway response cache",
    });
    expect(docsLink).toHaveAttribute("href", CACHE_SETUP_DOCS_URL);
  });

  it("reads org_sections_enforced from nested gateway object so enabled cache is never falsely marked off", () => {
    const query = {
      isLoading: false,
      data: {
        cache: { enabled: false },
        gateway: {
          status: "healthy",
          cache_enabled: true,
          org_sections_enforced: ["cache", "budgets"],
        },
      },
    };
    expect(sectionEnforcement(query, "cache")).toBe("enforced");
  });
});
