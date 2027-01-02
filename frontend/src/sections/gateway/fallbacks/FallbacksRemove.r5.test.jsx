import React from "react";
import { describe, expect, it, vi } from "vitest";
import { HelmetProvider } from "react-helmet-async";
import userEvent from "@testing-library/user-event";
import { render, screen, within } from "src/utils/test-utils";
import FallbacksSection from "./FallbacksSection";

const routing = {
  fallback_enabled: true,
  model_fallbacks: { primary: ["secondary"] },
  failover: { enabled: true, on_status_codes: [429] },
  model_timeouts: { primary: "30s" },
};
vi.mock("../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true, disabledReason: null }),
}));
vi.mock("./hooks/useFallbackConfig", () => ({
  useFallbackConfig: () => ({
    routing,
    isLoading: false,
    error: null,
    refetch: vi.fn(),
    saveRouting: vi.fn(),
    isSaving: false,
  }),
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: undefined }),
  useProviderHealth: () => ({
    data: {
      providers: [{ name: "fixture", models: ["primary", "secondary"] }],
    },
  }),
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "fixture",
    gateway: { id: "fixture" },
  }),
}));

describe("fallback removal confirm follows D4", () => {
  it("names the thing in the title, has an X and a verb-named action", async () => {
    const user = userEvent.setup();
    render(
      <HelmetProvider>
        <FallbacksSection />
      </HelmetProvider>,
    );
    await user.click(screen.getByRole("button", { name: "Remove this chain" }));
    const dialog = await screen.findByRole("dialog", {
      name: "Remove fallback chain?",
    });
    expect(dialog).not.toHaveTextContent("Remove configuration");
    expect(dialog).toHaveTextContent(
      '"primary" is removed when you click Save & apply.',
    );
    expect(within(dialog).getByRole("button", { name: "Close" })).toBeTruthy();
    expect(
      within(dialog).getByRole("button", { name: "Remove fallback chain" }),
    ).toBeTruthy();
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toBeTruthy();
  });
});
