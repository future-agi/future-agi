// Org config > Providers: "Manage providers" sits outside any table, so it is
// a 32 px page button, not the compact 28 px size.
import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import ProviderConfigTab from "./ProviderConfigTab";

vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useProviderHealth: () => ({
    data: { providers: [] },
    isSuccess: true,
    refetch: vi.fn(),
  }),
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gateway-1" }),
}));

describe("Org config Providers header", () => {
  it("gives Manage providers the 32 px button size", () => {
    render(<ProviderConfigTab />);
    const manage = screen.getByRole("link", { name: /Manage providers/ });
    expect(manage).toHaveClass("MuiButton-sizeMedium");
    expect(manage).not.toHaveClass("MuiButton-sizeSmall");
  });
});
