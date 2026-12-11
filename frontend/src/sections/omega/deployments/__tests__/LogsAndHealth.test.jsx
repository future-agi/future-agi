import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";

import { fakeApi, renderDeployments } from "./helpers";
import { workspace } from "./session-mock";
import LogsTab from "../detail/LogsTab";
import OverviewTab from "../detail/OverviewTab";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ role: "Owner" }),
}));

const mockStreamState = vi.hoisted(() => ({
  current: {
    lines: [],
    state: "streaming",
    endReason: null,
    error: null,
    restart: vi.fn(),
  },
}));

vi.mock("../lib/useLogStream", () => ({
  LOG_STATE: {
    IDLE: "idle",
    CONNECTING: "connecting",
    STREAMING: "streaming",
    ENDED: "ended",
    ERROR: "error",
  },
  useLogStream: () => mockStreamState.current,
}));

const BASE_DEPLOYMENT = {
  id: "dep-1",
  name: "support-agent",
  status: "running",
  liveRevision: 2,
  url: "https://support-agent.omega.test",
  revisions: [
    {
      revision: 2,
      createdAt: new Date().toISOString(),
      liveAt: new Date().toISOString(),
      bundle: { files: 4, sha256: "abcdef1234567890" },
      studio: true,
    },
  ],
  health: {
    status: "healthy",
    httpStatus: 200,
    revision: 2,
    checkedAt: new Date().toISOString(),
    restarts: 2,
    p95LatencyMs: 342,
    errorRate: 0.015,
  },
};

describe("Deployments LogsTab filters & OverviewTab health metrics (OME-1275)", () => {
  it("filters log lines by time range and severity", () => {
    const now = Date.now();
    mockStreamState.current = {
      lines: [
        {
          id: "1",
          at: new Date(now - 5 * 60 * 1000).toISOString(),
          line: "INFO request handled ok",
          level: "info",
        },
        {
          id: "2",
          at: new Date(now - 2 * 60 * 1000).toISOString(),
          line: "ERROR upstream timeout",
          level: "error",
        },
        {
          id: "3",
          at: new Date(now - 2 * 60 * 60 * 1000).toISOString(),
          line: "ERROR stale outage",
          level: "error",
        },
      ],
      state: "streaming",
      endReason: null,
      error: null,
      restart: vi.fn(),
    };

    renderDeployments(<LogsTab deployment={BASE_DEPLOYMENT} />, {
      api: fakeApi(),
    });

    expect(screen.getAllByTestId("log-line")).toHaveLength(3);

    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Severity" }));
    fireEvent.click(screen.getByRole("option", { name: "Error" }));
    expect(screen.getAllByTestId("log-line")).toHaveLength(2);
    expect(screen.queryByText(/request handled ok/)).not.toBeInTheDocument();

    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Time range" }));
    fireEvent.click(screen.getByRole("option", { name: "Last 15m" }));
    expect(screen.getAllByTestId("log-line")).toHaveLength(1);
    expect(screen.getByText(/upstream timeout/)).toBeInTheDocument();
  });

  it("displays restarts, p95 latency, and error rate in HealthCard", () => {
    renderDeployments(<OverviewTab deployment={BASE_DEPLOYMENT} />, {
      api: fakeApi({
        health: vi.fn(async () => ({ health: BASE_DEPLOYMENT.health })),
      }),
    });

    const card = screen.getByTestId("health-card");
    expect(within(card).getByTestId("health-restarts")).toHaveTextContent("2");
    expect(within(card).getByTestId("health-p95-latency")).toHaveTextContent(
      "342 ms",
    );
    expect(within(card).getByTestId("health-error-rate")).toHaveTextContent(
      "1.5%",
    );
  });
});
