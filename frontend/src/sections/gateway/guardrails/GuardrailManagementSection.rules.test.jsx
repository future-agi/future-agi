import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "src/utils/test-utils";
import GuardrailManagementSection from "./GuardrailManagementSection";

const { mutate, active } = vi.hoisted(() => ({
  mutate: vi.fn(),
  active: { config: null },
}));

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return {
    ...actual,
    useParams: () => ({ tab: "rules" }),
    useNavigate: () => vi.fn(),
  };
});

vi.mock("../providers/hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({ data: active.config, isLoading: false }),
  useCreateOrgConfig: () => ({ mutate, isPending: false }),
}));

vi.mock("../providers/hooks/useGatewayConfig", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useGatewayConfig: () => ({ data: active.config, isLoading: false }),
    useToggleGuardrail: () => ({ mutate: vi.fn(), isPending: false }),
  };
});

vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gateway-1", isLoading: false }),
}));

vi.mock("./GuardrailAnalyticsTab", () => ({ default: () => null }));
vi.mock("./FeedbackSummaryCard", () => ({ default: () => null }));

describe("GuardrailManagementSection rules view", () => {
  beforeEach(() => {
    mutate.mockReset();
    active.config = {
      guardrails: {
        enabled: true,
        checks: {
          "pii-detector": { enabled: true, action: "mask" },
        },
      },
    };
  });

  it("renders the Guardrails heading and Rules tab with configured rules", () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={queryClient}>
        <HelmetProvider>
          <GuardrailManagementSection />
        </HelmetProvider>
      </QueryClientProvider>,
    );
    expect(
      screen.getByRole("heading", { level: 1, name: "Guardrails" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Rules" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });
});
