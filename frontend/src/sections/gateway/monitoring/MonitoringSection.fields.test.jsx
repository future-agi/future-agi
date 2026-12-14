import React, { forwardRef } from "react";
import PropTypes from "prop-types";
import { describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { render } from "@testing-library/react";

import MonitoringSection from "./MonitoringSection";

const captured = vi.hoisted(() => ({ rowData: null, columnDefs: null }));

vi.mock("ag-grid-react", () => {
  const MockGrid = forwardRef(function MockGrid(props, _ref) {
    captured.rowData = props.rowData;
    captured.columnDefs = props.columnDefs;
    return <div data-testid="ag-grid" />;
  });
  MockGrid.propTypes = {
    rowData: PropTypes.array,
    columnDefs: PropTypes.array,
  };
  return { AgGridReact: MockGrid };
});

vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "default", managedOffered: true }),
}));

vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: null }),
  useProviderHealth: () => ({
    data: {
      providers: [
        {
          name: "anthropic",
          request_count: 9150,
          avg_latency_ms: 465,
          error_rate: 0.3,
          models: ["claude-sonnet-4-5"],
          config: { api_format: "anthropic" },
        },
      ],
    },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({
    data: { total_requests: 9150 },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

describe("MonitoringSection provider field normalization", () => {
  it("normalizes config.api_format and avg_latency_ms for the providers grid", () => {
    render(
      <HelmetProvider>
        <MemoryRouter>
          <MonitoringSection />
        </MemoryRouter>
      </HelmetProvider>,
    );
    expect(captured.rowData).toHaveLength(1);
    expect(captured.rowData[0].api_format).toBe("anthropic");
    expect(captured.rowData[0].avg_latency).toBe(465);
  });
});
