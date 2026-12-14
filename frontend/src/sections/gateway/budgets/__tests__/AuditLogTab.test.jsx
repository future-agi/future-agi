import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render as baseRender, screen, within } from "src/utils/test-utils";
import axiosInstance from "src/utils/axios";
import { AuditLogTab } from "../BudgetRBACSection";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: { gateway: { requestLogs: "/agentcc/request-logs/" } },
}));

vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: vi.fn(),
  useRemoveBudget: vi.fn(),
}));

vi.mock("../../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: vi.fn(),
}));

vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: vi.fn(),
}));

vi.mock("../SetBudgetDialog", () => ({
  default: () => null,
}));

const render = (ui) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return baseRender(
    <QueryClientProvider client={client}>{ui}</QueryClientProvider>,
  );
};

const makeLogs = (n) =>
  Array.from({ length: n }, (_, i) => ({
    id: `log-${i}`,
    model: `model-${i}`,
    status_code: 200,
    cost: 0.001,
    started_at: "2026-01-01T00:00:00Z",
  }));

const bodyRows = () =>
  within(screen.getAllByRole("rowgroup")[1]).getAllByRole("row");

describe("Budgets Recent Activity tab", () => {
  beforeEach(() => {
    axiosInstance.get.mockReset();
  });

  it("requests only the rows it shows and states the total with a link to the full log", async () => {
    axiosInstance.get.mockResolvedValue({
      data: { count: 137, results: makeLogs(25) },
    });

    render(<AuditLogTab gatewayId="gw-1" />);

    expect(
      await screen.findByText("Showing 25 of 137 requests"),
    ).toBeInTheDocument();
    expect(bodyRows()).toHaveLength(25);

    const url = axiosInstance.get.mock.calls[0][0];
    const limit = Number(new URL(url, "http://x").searchParams.get("limit"));
    expect(limit).toBe(bodyRows().length);

    expect(
      screen.getByRole("link", { name: "View all in Request Logs" }),
    ).toHaveAttribute("href", "/dashboard/gateway/logs");
  });

  it("reads the total from the wrapped response shape", async () => {
    axiosInstance.get.mockResolvedValue({
      data: { status: true, result: { count: 40, results: makeLogs(3) } },
    });

    render(<AuditLogTab gatewayId="gw-1" />);

    expect(
      await screen.findByText("Showing 3 of 40 requests"),
    ).toBeInTheDocument();
    expect(bodyRows()).toHaveLength(3);
    expect(
      screen.getByRole("link", { name: "View all in Request Logs" }),
    ).toBeInTheDocument();
  });

  it("keeps the empty state and shows no footer when there are no rows", async () => {
    axiosInstance.get.mockResolvedValue({ data: { count: 0, results: [] } });

    render(<AuditLogTab gatewayId="gw-1" />);

    expect(
      await screen.findByText("No activity logs found"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/^Showing /)).toBeNull();
    expect(
      screen.queryByRole("link", { name: "View all in Request Logs" }),
    ).toBeNull();
  });
});
