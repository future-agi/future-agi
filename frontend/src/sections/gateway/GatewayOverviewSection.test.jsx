import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import GatewayOverviewSection from "./GatewayOverviewSection";
import { resolveGatewayQuickstartUrl } from "./utils/gatewayUrl";
import { QUICKSTART_GATEWAY } from "src/components/empty-state/quickstarts";

vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({
    mode: "oss",
    isCloud: false,
    isOSS: true,
    isEE: false,
    isLoading: false,
    isSuccess: true,
  }),
}));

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
  it("titles the page AI Gateway and keeps the quick links", () => {
    render(<GatewayOverviewSection />);

    expect(
      screen.getByRole("heading", { name: "AI Gateway" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Synthetic gateway")).toBeNull();
    expect(screen.getByText("Quick links")).toBeInTheDocument();
  });

  it("shows dashes, not measured zeros, before any traffic", () => {
    render(<GatewayOverviewSection />);

    expect(screen.queryByText("0ms")).toBeNull();
    expect(screen.queryByText("0.0%")).toBeNull();
    expect(screen.getAllByText("\u2014").length).toBeGreaterThanOrEqual(2);
  });

  it("puts provider count, models and last check on one line", () => {
    render(<GatewayOverviewSection />);

    expect(
      screen.getByText("3 providers \u00b7 3 models \u00b7 Not checked yet"),
    ).toBeInTheDocument();
  });

  it("names each provider in the provider status list", () => {
    render(<GatewayOverviewSection />);

    expect(screen.getByText("OpenAI")).toBeInTheDocument();
    expect(screen.getByText("Hugging Face")).toBeInTheDocument();
    expect(screen.getByText("Team proxy")).toBeInTheDocument();
    expect(screen.queryByText("openai")).toBeNull();
  });

  it("resolves self-hosted quickstart URL without falling back to cloud gateway", () => {
    expect(
      resolveGatewayQuickstartUrl("http://localhost:8090/v1", {
        isCloud: false,
      }),
    ).toBe("http://localhost:8090/v1");

    const selfHostFallback = resolveGatewayQuickstartUrl("", {
      isCloud: false,
    });
    expect(selfHostFallback).not.toContain("gateway.futureagi.com");
    expect(selfHostFallback).toMatch(/^https?:\/\/.+:8090\/v1$/);

    expect(resolveGatewayQuickstartUrl("", { isCloud: true })).toBe(
      "https://gateway.futureagi.com/v1",
    );
    expect(QUICKSTART_GATEWAY.snippets[0].code).toContain("sk-agentcc-");
  });

  it("honors AGENTCC_GATEWAY_PORT from runtime config for self-hosted quickstart URLs", () => {
    vi.stubGlobal("__FUTURE_AGI_CONFIG__", { AGENTCC_GATEWAY_PORT: "28090" });
    try {
      expect(resolveGatewayQuickstartUrl("", { isCloud: false })).toMatch(
        /^https?:\/\/.+:28090\/v1$/,
      );
      expect(
        resolveGatewayQuickstartUrl("http://localhost:8090/v1", {
          isCloud: false,
        }),
      ).toMatch(/^https?:\/\/.+:28090\/v1$/);
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
