import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import GatewayOverviewSection from "./GatewayOverviewSection";

const providerHealth = {
  providers: [
    { name: "openai", display_name: "openai", healthy: true },
    { name: "huggingface", display_name: "", healthy: true },
    { name: "my-proxy", display_name: "Team proxy", healthy: false },
  ],
};

vi.mock("./context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gateway: {
      name: "Synthetic gateway",
      status: "healthy",
      baseUrl: "https://gateway.example.test/v1",
      providerCount: 3,
      modelCount: 3,
      lastHealthCheck: null,
    },
    gatewayId: "gw-1",
    isLoading: false,
    error: null,
    refreshGateways: vi.fn(),
  }),
}));

vi.mock("./providers/hooks/useGatewayConfig", () => ({
  useProviderHealth: () => ({ data: providerHealth }),
}));

vi.mock("./analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: null }),
}));

vi.mock("./keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({ data: [] }),
}));

vi.mock("./hooks/useGatewayHealthCheck", () => ({
  useGatewayHealthCheck: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("src/components/code-block", () => ({ default: () => null }));
vi.mock("./components/GettingStartedCard", () => ({ default: () => null }));

describe("GatewayOverviewSection", () => {
  it("names each provider in the provider status list", () => {
    render(<GatewayOverviewSection />);

    expect(screen.getByText("OpenAI")).toBeInTheDocument();
    expect(screen.getByText("Hugging Face")).toBeInTheDocument();
    expect(screen.getByText("Team proxy")).toBeInTheDocument();
    expect(screen.queryByText("openai")).toBeNull();
  });
});
