import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import OrgConfigEditor from "../OrgConfigEditor";
import { sectionEnforcement } from "../sectionEnforcement";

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
      <OrgConfigEditor
        open
        onClose={vi.fn()}
        onSave={vi.fn()}
        initialTab={3}
        gatewayCacheEnabled={false}
        initialConfig={{ cache: { enabled: false } }}
      />,
    );

    fireEvent.click(screen.getByRole("tab", { name: "Cache" }));

    expect(
      screen.getByRole("checkbox", { name: /Enable Response Cache/i }),
    ).toBeInTheDocument();
    const docsLink = screen.getByTestId("cache-config-docs-link");
    expect(docsLink).toHaveAttribute(
      "href",
      "https://github.com/future-agi/future-agi/blob/release/2026-12-11/INSTALLATION.md#gateway-response-cache",
    );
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
