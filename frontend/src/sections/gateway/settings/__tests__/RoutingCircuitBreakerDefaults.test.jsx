import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

vi.mock("../../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));

vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true, disabledReason: null }),
}));

import RoutingConfigTab from "../RoutingConfigTab";

describe("RoutingConfigTab circuit breaker defaults", () => {
  it("uses the canonical success_threshold default of 2 matching FallbacksSection", () => {
    render(
      <RoutingConfigTab
        routing={{ circuit_breaker: { enabled: true } }}
        onChange={vi.fn()}
      />,
    );

    const successField = screen.getByLabelText(/success threshold/i);
    expect(successField.value).toBe("2");
  });
});
