import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import FilterPanel from "../logs/FilterPanel";
import { boundPerRequestCost } from "../analytics/ModelComparison";
import RateLimitingConfigTab from "../settings/RateLimitingConfigTab";
import KeyDetailDrawer from "../keys/KeyDetailDrawer";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "user-1" } }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: 8,
    isReady: true,
    currentOrganizationId: "org-1",
  }),
}));
vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));
vi.mock("../logs/hooks/useMetadataValues", () => ({
  default: () => ({ data: { application: [], service: [], tags: [] } }),
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1" }),
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({
    data: { org_sections_enforced: ["rate_limiting"] },
    isLoading: false,
  }),
}));
vi.mock("../keys/hooks/useApiKeys", () => ({
  useApiKeyLimits: () => ({ data: undefined, refetch: vi.fn() }),
  useApiKeyDetail: () => ({
    data: { id: "key-1", name: "Primary Key", status: "active" },
    error: null,
    isError: false,
    isLoading: false,
    isFetching: false,
    refetch: vi.fn(),
  }),
  useCreateApiKey: () => ({ mutate: vi.fn() }),
  useRevokeApiKey: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateApiKey: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: undefined }),
}));
vi.mock("../analytics/hooks/useAnalyticsUsage", () => ({
  useAnalyticsUsage: () => ({ data: undefined }),
}));
vi.mock("react-apexcharts", () => ({ default: () => <div /> }));

describe("Gateway console UI fixes", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("blocks decimal or negative latency filters in FilterPanel and applies whole milliseconds", () => {
    const onApply = vi.fn();
    render(
      <FilterPanel open onClose={vi.fn()} filters={{}} onApply={onApply} />,
    );

    const minInput = screen.getByLabelText("Min (ms)");
    const applyButton = screen.getByRole("button", { name: "Apply" });

    fireEvent.change(minInput, { target: { value: "12.5" } });
    expect(
      screen.getByText("Enter a whole number of milliseconds (0 or more)"),
    ).toBeInTheDocument();
    expect(applyButton).toBeDisabled();

    fireEvent.change(minInput, { target: { value: "-3" } });
    expect(applyButton).toBeDisabled();

    fireEvent.change(minInput, { target: { value: "125" } });
    expect(applyButton).toBeEnabled();
    fireEvent.click(applyButton);
    expect(onApply).toHaveBeenCalledWith({ minLatency: "125" });
  });

  it("bounds repeating-decimal per-request costs instead of rendering 28 fractional digits", () => {
    expect(boundPerRequestCost("0.0001428571428571428571428571")).toBe(
      0.000143,
    );
    expect(boundPerRequestCost("0.0333333333333333333333333333")).toBe(0.0333);
    expect(boundPerRequestCost("1.6666666666666666666666666667")).toBe(1.67);
    expect(boundPerRequestCost("0.0000001234567890123456789")).toBe(1.2e-7);
    expect(boundPerRequestCost(0)).toBe(0);
    expect(boundPerRequestCost(null)).toBeNull();
  });

  it("rejects negative rate limits and negative default output tokens in RateLimitingConfigTab", () => {
    const onChange = vi.fn();
    render(
      <RateLimitingConfigTab
        rateLimiting={{
          enabled: true,
          global_rpm: 60,
          global_tpm: 0,
          per_key_rpm: 0,
          per_key_tpm: 0,
          per_model_rpm: 0,
          per_user_rpm: 0,
          default_output_tokens: 0,
        }}
        onChange={onChange}
      />,
    );

    const rpmInput = screen.getByLabelText("Requests per minute (RPM)");
    fireEvent.change(rpmInput, { target: { value: "-5" } });
    expect(onChange).not.toHaveBeenCalled();
    expect(
      screen.getByText("Must be 0 or greater. 0 = unlimited."),
    ).toBeInTheDocument();

    fireEvent.change(rpmInput, { target: { value: "120" } });
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({ global_rpm: 120 }),
    );

    onChange.mockClear();
    const outputInput = screen.getByLabelText(
      "Output tokens assumed per request",
    );
    fireEvent.change(outputInput, { target: { value: "-10" } });
    expect(onChange).not.toHaveBeenCalled();
    expect(
      screen.getByText("Must be 0 or greater. Empty or 0 = none."),
    ).toBeInTheDocument();
  });

  it("renders a runnable key self-check command using requestBaseUrl and AGENTCC_API_KEY", () => {
    const { container } = render(
      <KeyDetailDrawer
        keyId="key-1"
        open
        onClose={vi.fn()}
        gatewayId="gw-1"
        requestBaseUrl="https://gateway.example.test/v1"
      />,
    );

    const pre = container.ownerDocument.querySelector("pre");
    expect(pre).not.toBeNull();
    expect(pre.textContent).toContain("https://gateway.example.test/v1/key");
    expect(pre.textContent).toContain("$AGENTCC_API_KEY");
    expect(pre.textContent).not.toContain("$GATEWAY_URL");
    expect(pre.textContent).not.toContain("$GATEWAY_API_KEY");
  });
});
