import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import GatewayGuard from "./GatewayGuard";

const context = vi.hoisted(() => ({ value: {} }));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => context.value,
}));

const renderGuard = () =>
  render(
    <HelmetProvider>
      <GatewayGuard>
        <div>content</div>
      </GatewayGuard>
    </HelmetProvider>,
  );

beforeEach(() => {
  context.value = {
    gatewayId: null,
    isLoading: false,
    error: new Error("x"),
    refreshGateways: vi.fn(),
  };
});

describe("GatewayGuard r5g2 words", () => {
  it("says Try again, never Retry, after a failed read", () => {
    renderGuard();
    expect(screen.getByRole("button", { name: "Try again" })).toBeEnabled();
    expect(screen.getByText(/Try again in a moment\./)).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/Retry/);
  });

  it("says Trying again... while pending and in the empty copy", () => {
    context.value = { ...context.value, error: null, isRefreshing: true };
    renderGuard();
    expect(
      screen.getByRole("button", { name: "Trying again..." }),
    ).toBeDisabled();
    expect(document.body.textContent).not.toMatch(/Retry/);
  });

  it("tells the no-gateway case to try again", () => {
    context.value = { ...context.value, error: null };
    renderGuard();
    expect(document.body.textContent).toMatch(/or try again to check\./);
  });
});
