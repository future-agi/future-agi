import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import AccountPoolsAnalyticsTab from "../AccountPoolsAnalyticsTab";

const mockAnalyticsHook = vi.fn();

vi.mock("../hooks/useAccountPoolAnalytics", () => ({
  default: (...args) => mockAnalyticsHook(...args),
}));

const ANALYTICS = {
  loading: false,
  error: null,
  data: {
    summary: { total_requests: 1, total_tokens: 10, total_cost_usd: 0 },
    by_account: [
      {
        account_pool_id: "pool_1",
        label: "Team Codex",
        provider: "openai-codex",
        requests: 1,
        tokens: 10,
        cost_usd: 0,
      },
    ],
    by_user: [],
    by_api_key: [],
  },
};

describe("AccountPoolsAnalyticsTab onInspectLogs", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockAnalyticsHook.mockReturnValue(ANALYTICS);
  });

  it("hides the View logs action when no onInspectLogs handler is passed", () => {
    render(<AccountPoolsAnalyticsTab />);
    expect(screen.getByText("Team Codex")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "View logs" })).toBeNull();
  });

  it("calls onInspectLogs with the row's account pool id", () => {
    const onInspectLogs = vi.fn();
    render(<AccountPoolsAnalyticsTab onInspectLogs={onInspectLogs} />);
    fireEvent.click(screen.getByRole("button", { name: "View logs" }));
    expect(onInspectLogs).toHaveBeenCalledWith("pool_1");
  });
});
