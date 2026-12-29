import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import { GatewayContext } from "../../context/GatewayContext";
import WebhookManagementSection from "../WebhookManagementSection";

const state = vi.hoisted(() => ({ config: undefined, asked: [] }));

vi.mock("ag-grid-react", () => ({ AgGridReact: () => null }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("../../providers/hooks/useGatewayConfig", async (importOriginal) => ({
  ...(await importOriginal()),
  useGatewayConfig: (gatewayId) => {
    state.asked.push(gatewayId);
    return { data: state.config };
  },
}));
vi.mock("../hooks/useWebhooks", () => {
  const read = () => ({
    data: [
      {
        id: "wh-ops",
        name: "ops-events",
        url: "https://hooks.example.com/ops",
        events: ["error.occurred"],
        is_active: true,
      },
    ],
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  });
  const write = () => ({ mutate: vi.fn(), isPending: false });
  return {
    useWebhooks: read,
    useWebhookEvents: () => ({ ...read(), data: [] }),
    useCreateWebhook: write,
    useUpdateWebhook: write,
    useDeleteWebhook: write,
    useTestWebhook: write,
    useRetryWebhookEvent: write,
  };
});

const page = () => {
  window.history.pushState({}, "", "/dashboard/gateway/webhooks");
  render(
    <HelmetProvider>
      <GatewayContext.Provider value={{ gatewayId: "gw-1" }}>
        <Routes>
          <Route
            path="/dashboard/gateway/webhooks"
            element={<WebhookManagementSection />}
          />
        </Routes>
      </GatewayContext.Provider>
    </HelmetProvider>,
  );
};

describe("The Webhooks page while request logging is off", () => {
  beforeEach(() => {
    state.config = undefined;
    state.asked = [];
  });

  it.each([
    [
      "the organization stores no logs",
      {
        gateway_log_storage_mode: "off",
        logging: { request_logging: false, storage_mode: "off" },
      },
    ],
    [
      "the gateway makes no logs",
      {
        gateway_log_storage_mode: "raw_050",
        logging: { request_logging: false },
      },
    ],
  ])("says that webhooks stay silent when %s", (_, config) => {
    state.config = config;
    page();
    const notice = screen.getByTestId("webhooks-log-storage-off");
    expect(notice).toHaveTextContent(
      "Request logging is off, so requests, errors, guardrails and budgets send no webhooks. Only Batch completed is sent.",
    );
    expect(
      within(notice).getByRole("link", { name: "Gateway settings" }),
    ).toHaveAttribute(
      "href",
      "/dashboard/gateway/settings?tab=org-config&section=security",
    );
    expect(state.asked).toContain("gw-1");
  });

  it.each([
    [
      "logs are stored",
      {
        gateway_log_storage_mode: "raw_050",
        logging: { request_logging: true },
      },
    ],
    ["the setting is not known", undefined],
  ])("says nothing when %s", (_, config) => {
    state.config = config;
    page();
    expect(screen.queryByTestId("webhooks-log-storage-off")).toBeNull();
  });
});
