import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import GatewayGuard from "./GatewayGuard";

const context = vi.hoisted(() => ({ value: {} }));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => context.value,
}));

const renderAt = (path) => {
  window.history.pushState({}, "", path);
  return render(
    <HelmetProvider>
      <GatewayGuard>
        <div>Gateway content</div>
      </GatewayGuard>
    </HelmetProvider>,
  );
};

beforeEach(() => {
  context.value = {
    gatewayId: null,
    isLoading: false,
    error: new Error("read failed"),
    refreshGateways: vi.fn(),
  };
});

describe("GatewayGuard page title", () => {
  it.each([
    ["/dashboard/gateway/keys", "Gateway keys"],
    ["/dashboard/gateway/providers/openai", "Providers"],
    ["/dashboard/gateway/logs", "Logs"],
    ["/dashboard/gateway/monitoring/rules", "Alerts"],
    ["/dashboard/gateway", "Overview"],
  ])("uses the page's own title at %s", (path, title) => {
    renderAt(path);
    expect(
      screen.getByRole("heading", { level: 1, name: title }),
    ).toBeInTheDocument();
  });

  it("keeps AI Gateway when the route has no title", () => {
    renderAt("/dashboard/gateway/unknown-page");
    expect(
      screen.getByRole("heading", { level: 1, name: "AI Gateway" }),
    ).toBeInTheDocument();
  });
});
