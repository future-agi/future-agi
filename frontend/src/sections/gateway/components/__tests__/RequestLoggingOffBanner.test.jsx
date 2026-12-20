import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import RequestLoggingOffBanner from "../RequestLoggingOffBanner";

const mockState = vi.hoisted(() => ({
  config: null,
}));

vi.mock("ag-grid-react", () => import("../../logs/__tests__/fakeAgGrid"));

vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: false }),
}));

vi.mock("src/hooks/use-responsive", () => ({
  useResponsive: () => false,
}));

vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gateway: {
      id: "gw-1",
      name: "AI Gateway",
      status: "healthy",
      baseUrl: "http://localhost:28490/v1",
      providerCount: 1,
    },
    gatewayId: "gw-1",
    isLoading: false,
    error: null,
    managedOffered: false,
    refreshGateways: vi.fn(),
  }),
}));

vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: mockState.config, isLoading: false }),
  useProviderHealth: () => ({
    data: { providers: [] },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

vi.mock("../../hooks/useGatewayHealthCheck", () => ({
  useGatewayHealthCheck: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("../../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({
    data: { total_requests: 0 },
    isLoading: false,
    isFetching: false,
    isPlaceholderData: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

vi.mock("../../keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({ data: [] }),
}));

vi.mock("../../mcp/hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({ data: null, isLoading: false, isError: false }),
}));

vi.mock("../../models/hooks/useManagedModels", () => ({
  useManagedModelsStatus: () => ({ data: null }),
}));

vi.mock("../../logs/hooks/useRequestLogs", () => {
  const query = () => ({
    data: { logs: [], total: 0 },
    isLoading: false,
    isFetching: false,
    isPlaceholderData: false,
    error: null,
    refetch: vi.fn(),
  });
  return {
    default: query,
    requestLogQueryParams: () => ({}),
    useRequestLogs: query,
    useRequestLogDetail: () => ({ data: null, isLoading: false }),
    useOldestRequestTime: () => ({ data: null, isLoading: false }),
    useRequestVolume: () => ({
      data: null,
      isLoading: false,
      isError: false,
      isFetching: false,
      dataUpdatedAt: 0,
    }),
  };
});

vi.mock("../../analytics/UsageCharts", () => ({ default: () => null }));
vi.mock("../../analytics/CostAnalytics", () => ({ default: () => null }));
vi.mock("../../analytics/LatencyAnalytics", () => ({ default: () => null }));
vi.mock("../../analytics/ErrorAnalytics", () => ({ default: () => null }));
vi.mock("../../analytics/ModelComparison", () => ({ default: () => null }));

import GatewayOverviewSection from "../../GatewayOverviewSection";
import RequestExplorerSection from "../../logs/RequestExplorerSection";
import AnalyticsDashboardSection from "../../analytics/AnalyticsDashboardSection";
import MonitoringSection from "../../monitoring/MonitoringSection";
import { GatewayContext } from "../../context/GatewayContext";

describe("RequestLoggingOffBanner", () => {
  it("renders nothing when logging is missing or enabled", () => {
    const { container, rerender } = render(
      <RequestLoggingOffBanner logging={null} />,
    );
    expect(container.firstChild).toBeNull();

    rerender(
      <RequestLoggingOffBanner
        logging={{ request_logging: true, storage_mode: "raw_050" }}
      />,
    );
    expect(container.firstChild).toBeNull();

    rerender(<RequestLoggingOffBanner logging={{}} />);
    expect(container.firstChild).toBeNull();
  });

  // The gateway's /-/config always reports a content mode ("full" when none
  // is set); with logging off nothing is stored, so the banner leaves it out.
  it("says new requests aren't stored and links Gateway settings when logging is off", () => {
    render(
      <RequestLoggingOffBanner
        logging={{
          request_logging: false,
          storage_mode: "off",
          content_mode: "full",
        }}
      />,
    );

    const banner = screen.getByTestId("request-logging-off-banner");
    expect(banner).toHaveTextContent(
      "Request logging is off, so new requests aren't stored. Check Gateway settings.",
    );
    expect(banner).not.toHaveTextContent("Mode");
    expect(banner).not.toHaveTextContent("full");

    const link = screen.getByRole("link", { name: "Gateway settings" });
    expect(link).toHaveAttribute("href", "/dashboard/gateway/settings");
  });

  it("renders when storage_mode is off even if request_logging is omitted", () => {
    render(<RequestLoggingOffBanner logging={{ storage_mode: "off" }} />);
    expect(
      screen.getByTestId("request-logging-off-banner"),
    ).toBeInTheDocument();
  });

  it("renders when GET /agentcc/gateways/{id}/config/ reports gateway_log_storage_mode off", () => {
    const configResponse = {
      gateway_log_storage_mode: "off",
      logging: { request_logging: false, storage_mode: "off" },
    };
    render(
      <RequestLoggingOffBanner
        logging={configResponse.logging}
        storageMode={configResponse.gateway_log_storage_mode}
      />,
    );

    const banner = screen.getByTestId("request-logging-off-banner");
    expect(banner).toHaveTextContent(
      "Request logging is off, so new requests aren't stored. Check Gateway settings.",
    );
  });

  it("renders when only storageMode prop is off and hides when raw_050", () => {
    const { container, rerender } = render(
      <RequestLoggingOffBanner storageMode="off" />,
    );
    expect(
      screen.getByTestId("request-logging-off-banner"),
    ).toBeInTheDocument();

    rerender(
      <RequestLoggingOffBanner
        logging={{ request_logging: true, storage_mode: "raw_050" }}
        storageMode="raw_050"
      />,
    );
    expect(container.firstChild).toBeNull();
  });
});

describe("RequestLoggingOffBanner across gateway sections", () => {
  const sections = [
    {
      name: "GatewayOverviewSection",
      element: () => <GatewayOverviewSection />,
    },
    {
      name: "RequestExplorerSection",
      element: () => (
        <GatewayContext.Provider value={{ gatewayId: "gw-1" }}>
          <RequestExplorerSection />
        </GatewayContext.Provider>
      ),
    },
    {
      name: "AnalyticsDashboardSection",
      element: () => <AnalyticsDashboardSection gatewayId="gw-1" />,
    },
    {
      name: "MonitoringSection",
      element: () => <MonitoringSection />,
    },
  ];

  beforeEach(() => {
    mockState.config = null;
  });

  it.each(sections)(
    "shows the banner on $name when storage_mode is off",
    ({ element }) => {
      mockState.config = {
        logging: { request_logging: false, storage_mode: "off" },
      };
      render(element());
      expect(
        screen.getByTestId("request-logging-off-banner"),
      ).toBeInTheDocument();
    },
  );

  it.each(sections)(
    "shows the banner on $name when only gateway_log_storage_mode is off",
    ({ element }) => {
      mockState.config = {
        gateway_log_storage_mode: "off",
      };
      render(element());
      expect(
        screen.getByTestId("request-logging-off-banner"),
      ).toBeInTheDocument();
    },
  );

  it.each(sections)(
    "hides the banner on $name when storage_mode is raw_050 and logging is on",
    ({ element }) => {
      mockState.config = {
        logging: { request_logging: true, storage_mode: "raw_050" },
        gateway_log_storage_mode: "raw_050",
      };
      render(element());
      expect(screen.queryByTestId("request-logging-off-banner")).toBeNull();
    },
  );
});

describe("RequestLoggingOffBanner — Logs not arriving banner", () => {
  it("shows Logs not arriving warning with request count and links when logging is on, logCount is 0, and gateway requests were counted", () => {
    render(
      <RequestLoggingOffBanner
        logging={{ request_logging: true, storage_mode: "raw_050" }}
        logCount={0}
        gatewayRequestCount={12}
      />,
    );
    const banner = screen.getByTestId("logs-not-arriving-banner");
    expect(banner).toHaveTextContent(/Logs not arriving/i);
    expect(banner).toHaveTextContent(/12 requests/i);
    expect(screen.queryByTestId("request-logging-off-banner")).toBeNull();
  });

  it("shows Logs not arriving warning when only API key activity is observed", () => {
    render(
      <RequestLoggingOffBanner
        storageMode="indexed_100"
        logCount={0}
        hasKeyActivity
      />,
    );
    const banner = screen.getByTestId("logs-not-arriving-banner");
    expect(banner).toHaveTextContent(/Logs not arriving/i);
    expect(banner).toHaveTextContent(/API key activity/i);
  });

  it("prefers the logging-off banner when request logging is off even if traffic occurred", () => {
    render(
      <RequestLoggingOffBanner
        logging={{ request_logging: false, storage_mode: "off" }}
        logCount={0}
        gatewayRequestCount={7}
      />,
    );
    expect(
      screen.getByTestId("request-logging-off-banner"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("logs-not-arriving-banner")).toBeNull();
  });

  it("hides Logs not arriving once logs have arrived", () => {
    render(
      <RequestLoggingOffBanner
        logging={{ request_logging: true, storage_mode: "raw_050" }}
        logCount={3}
        gatewayRequestCount={3}
      />,
    );
    expect(screen.queryByTestId("logs-not-arriving-banner")).toBeNull();
    expect(screen.queryByTestId("request-logging-off-banner")).toBeNull();
  });

  it("does not show Logs not arriving when logging is on and all counted requests failed", () => {
    render(
      <RequestLoggingOffBanner
        logging={{ request_logging: true, storage_mode: "raw_050" }}
        logCount={0}
        gatewayRequestCount={5}
        gatewayErrorCount={5}
        hasKeyActivity
      />,
    );
    expect(screen.queryByTestId("logs-not-arriving-banner")).toBeNull();
    expect(screen.queryByTestId("request-logging-off-banner")).toBeNull();
  });

  it("respects explicit logsNotArriving=false even when logCount is 0 and key activity exists", () => {
    render(
      <RequestLoggingOffBanner
        logging={{ request_logging: true, storage_mode: "raw_050" }}
        logCount={0}
        gatewayRequestCount={0}
        hasKeyActivity
        logsNotArriving={false}
      />,
    );
    expect(screen.queryByTestId("logs-not-arriving-banner")).toBeNull();
  });
});
