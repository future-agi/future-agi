import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import RoutingConfigView from "./RoutingConfigView";

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("./hooks/useGatewayConfig", () => ({
  useUpdateConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("./hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({ data: null }),
  useCreateOrgConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../../gateway/settings/OrgConfigEditor", () => ({
  default: () => null,
}));

describe("Providers > Routing words (r5)", () => {
  it("uses sentence case for titles, labels and buttons", () => {
    const { container } = render(
      <RoutingConfigView config={{ routing: {} }} gatewayId="default" />,
    );
    const text = container.textContent;
    for (const w of [
      "Routing strategy",
      "Failover configuration",
      "Max attempts",
      "Failover on status codes",
      "Retry on status codes",
      "Retry on timeout",
      "Rate limiting",
      "Advanced routing",
      "Configure advanced routing",
      "Complexity routing",
      "Adaptive routing",
      "Provider locking",
    ]) {
      expect(text).toContain(w);
    }
    expect(text).not.toMatch(
      /Routing Strategy|Max Attempts|Status Codes|Rate Limiting|Advanced Routing/,
    );
    expect(
      screen.getByRole("switch", { name: "Retry on timeout" }),
    ).toBeInTheDocument();
  });
});
