import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import DeploymentHealthPage from "../DeploymentHealthPage";
import {
  deriveAuthHealth,
  deriveClickHouseHealth,
  deriveCoreHealth,
  deriveGatewayHealth,
  summarizeOverallState,
} from "../healthStatus";

const mockGet = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => mockGet(...args) },
  endpoints: {
    settings: {
      v2: {
        deploymentInfo: "/api/deployment-info/",
      },
    },
    gateway: {
      list: "/agentcc/gateways/",
    },
  },
}));

vi.mock("src/routes/components", () => ({
  RouterLink: (props) => React.createElement("a", props),
}));

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  return render(
    <QueryClientProvider client={client}>
      <DeploymentHealthPage />
    </QueryClientProvider>,
  );
}

describe("DeploymentHealthPage", () => {
  beforeEach(() => {
    mockGet.mockReset();
  });

  it("renders healthy service statuses, deployment posture, and capability summary", async () => {
    mockGet.mockImplementation(async (url) => {
      if (url === "/health/")
        return { data: { result: "Server is up and running" } };
      if (url === "/health/auth/") return { data: { result: "auth-stack-ok" } };
      if (url === "/api/health/clickhouse/") {
        return { data: { status: "healthy", clickhouse_connected: true } };
      }
      if (url === "/agentcc/gateways/") {
        return { data: { result: [{ id: "gw-1", status: "healthy" }] } };
      }
      if (url === "/api/deployment-info/") {
        return { data: { result: { mode: "oss", host_update_status: true } } };
      }
      if (url === "/api/capabilities/") {
        return {
          data: {
            deployment_flavor: "oss",
            display_mode: "oss",
            license_state: "unlicensed",
            features: {
              gateway_requests: { display_name: "AI Gateway", allowed: true },
              error_feed: { display_name: "Error Feed", allowed: false },
            },
          },
        };
      }
      throw new Error(`Unexpected URL: ${url}`);
    });

    renderPage();

    expect(
      screen.getByRole("heading", { level: 1, name: "Deployment health" }),
    ).toBeInTheDocument();

    await waitFor(() => {
      expect(
        within(screen.getByTestId("health-service-core")).getByText("Healthy"),
      ).toBeInTheDocument();
      expect(
        within(screen.getByTestId("health-service-auth")).getByText("Healthy"),
      ).toBeInTheDocument();
      expect(
        within(screen.getByTestId("health-service-clickhouse")).getByText(
          "Healthy",
        ),
      ).toBeInTheDocument();
      expect(
        within(screen.getByTestId("health-service-gateway")).getByText(
          "Healthy",
        ),
      ).toBeInTheDocument();
    });

    expect(screen.getByTestId("deployment-health-mode")).toHaveTextContent(
      "Self-hosted (OSS)",
    );
    expect(screen.getByTestId("deployment-health-license")).toHaveTextContent(
      "unlicensed",
    );
    expect(
      screen.getByTestId("deployment-health-capability-summary"),
    ).toHaveTextContent("1 enabled · 1 not enabled");
    expect(
      screen.getByRole("link", { name: "Open host update report" }),
    ).toHaveAttribute("href", "/dashboard/settings/updates");
    expect(
      screen.queryByTestId("deployment-health-alert"),
    ).not.toBeInTheDocument();
  });

  it("flags unavailable dependencies and refreshes all health checks on click", async () => {
    let authHealthy = false;
    mockGet.mockImplementation(async (url) => {
      if (url === "/health/") return { data: { result: "ok" } };
      if (url === "/health/auth/") {
        if (!authHealthy) {
          throw new Error("auth-stack-unavailable");
        }
        return { data: { result: "auth-stack-ok" } };
      }
      if (url === "/api/health/clickhouse/") {
        return { data: { status: "disabled" } };
      }
      if (url === "/agentcc/gateways/") {
        return { data: { result: [{ id: "gw-1", status: "unreachable" }] } };
      }
      if (url === "/api/deployment-info/") {
        return {
          data: { result: { mode: "cloud", host_update_status: false } },
        };
      }
      if (url === "/api/capabilities/") {
        return {
          data: {
            deployment_flavor: "cloud",
            license_state: "cloud",
            features: {},
          },
        };
      }
      throw new Error(`Unexpected URL: ${url}`);
    });

    renderPage();

    const alert = await screen.findByTestId("deployment-health-alert");
    expect(alert).toHaveTextContent(/unavailable/i);
    expect(
      within(screen.getByTestId("health-service-auth")).getByText(
        "Unavailable",
      ),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("health-service-clickhouse")).getByText(
        "Disabled",
      ),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("health-service-gateway")).getByText(
        "Unavailable",
      ),
    ).toBeInTheDocument();

    authHealthy = true;
    fireEvent.click(screen.getByTestId("deployment-health-refresh"));

    await waitFor(() => {
      expect(
        within(screen.getByTestId("health-service-auth")).getByText("Healthy"),
      ).toBeInTheDocument();
    });
  });

  it("derives pure health summaries cleanly", () => {
    expect(deriveCoreHealth({ isPending: true }).state).toBe("checking");
    expect(deriveAuthHealth({ isError: true }).state).toBe("unavailable");
    expect(deriveClickHouseHealth({ data: { status: "degraded" } }).state).toBe(
      "degraded",
    );
    expect(
      deriveGatewayHealth({
        data: {
          result: [{ status: "healthy" }, { status: "unreachable" }],
        },
      }).state,
    ).toBe("degraded");
    expect(summarizeOverallState(["healthy", "disabled"])).toBe("healthy");
    expect(summarizeOverallState(["healthy", "degraded"])).toBe("degraded");
    expect(summarizeOverallState(["healthy", "unavailable"])).toBe(
      "unavailable",
    );
  });
});
