import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "../../../utils/test-utils";
import userEvent from "@testing-library/user-event";
import { HelmetProvider } from "react-helmet-async";
import FallbacksSectionPage from "./FallbacksSection";

// The gateway admin role check (useGatewayAdmin): saving is Owner or Admin
// only. The cases below run as an Admin unless one says otherwise.
let mockOrgLevel = 8;
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: mockOrgLevel }),
}));

const FallbacksSection = () => (
  <HelmetProvider>
    <FallbacksSectionPage />
  </HelmetProvider>
);

// ---------------------------------------------------------------------------
// Mock the useFallbackConfig hook
// ---------------------------------------------------------------------------

const mockSaveRouting = vi.fn();
const mockRefetch = vi.fn();
const mockProviderRefetch = vi.fn();
const mockReloadConfig = vi.fn();
let providerQuery;

const DEFAULT_ROUTING = {
  fallback_enabled: true,
  default_model: "gpt-4o",
  model_fallbacks: {
    "gpt-4o": ["claude-sonnet-4-20250514", "gpt-4-turbo"],
    "claude-sonnet-4-20250514": ["gpt-4o"],
  },
  failover: {
    enabled: true,
    max_attempts: 3,
    on_status_codes: [429, 500, 502, 503, 504],
    on_timeout: true,
    per_attempt_timeout: "30s",
  },
  retry: {
    enabled: false,
    max_retries: 2,
    initial_delay: "500ms",
    max_delay: "10s",
    multiplier: 2.0,
    on_status_codes: [429, 500, 502, 503],
    on_timeout: true,
  },
  circuit_breaker: {
    enabled: true,
    failure_threshold: 5,
    success_threshold: 2,
    cooldown: "30s",
    on_status_codes: [500, 502, 503, 504],
  },
  model_timeouts: {
    o1: "300s",
    "gpt-4o": "60s",
  },
};

let hookReturn;

vi.mock("./hooks/useFallbackConfig", () => ({
  useFallbackConfig: () => hookReturn,
}));

vi.mock("../providers/hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({ data: null }),
}));

vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "test-gateway-id",
    gateway: { id: "test-gateway-id" },
  }),
}));

const mockProviderHealth = {
  providers: [
    {
      name: "openai",
      status: "healthy",
      models: Object.keys(DEFAULT_ROUTING.model_fallbacks).concat(
        ...Object.values(DEFAULT_ROUTING.model_fallbacks),
      ),
    },
  ],
};

vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: undefined }),
  useProviderHealth: () => providerQuery,
  useReloadConfig: () => ({ mutateAsync: mockReloadConfig, isPending: false }),
}));

beforeEach(() => {
  mockOrgLevel = 8;
  mockSaveRouting.mockReset();
  mockRefetch.mockReset();
  mockProviderRefetch.mockReset();
  mockReloadConfig.mockReset();
  providerQuery = {
    data: mockProviderHealth,
    isPending: false,
    isFetching: false,
    error: null,
    refetch: mockProviderRefetch,
  };
  hookReturn = {
    routing: { ...DEFAULT_ROUTING },
    isLoading: false,
    error: null,
    refetch: mockRefetch,
    saveRouting: mockSaveRouting,
    isSaving: false,
  };
});

describe("Fallbacks read failures say Try again", () => {
  it("offers Try config again when the config read fails with a draft open", async () => {
    const view = render(<FallbacksSection />);
    await userEvent.click(
      screen.getByRole("checkbox", { name: "Model fallback chains on" }),
    );
    hookReturn = { ...hookReturn, error: { message: "Oops" } };
    view.rerender(<FallbacksSection />);
    await userEvent.click(
      screen.getByRole("button", { name: "Try config again" }),
    );
    expect(mockRefetch).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("button", { name: /Retry config/ })).toBeNull();
  });

  it("says try again, not retry, while model discovery fails", () => {
    providerQuery = {
      ...providerQuery,
      data: undefined,
      isFetching: true,
      error: new Error("offline"),
    };
    render(<FallbacksSection />);
    const alert = screen
      .getByText(/Couldn.t load available models/)
      .closest('[role="alert"]');
    expect(alert).toHaveTextContent("try again to refresh the model choices");
    expect(alert).toHaveTextContent("Trying again…");
    expect(alert).not.toHaveTextContent(/retr/i);
  });
});
