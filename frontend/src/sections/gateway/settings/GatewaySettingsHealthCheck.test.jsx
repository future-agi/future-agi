import React from "react";
import { HelmetProvider } from "react-helmet-async";
import {
  afterAll,
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import {
  MutationCache,
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import { handleError } from "src/utils/queryErrorHandler";
import { GatewayProvider } from "../context/GatewayContext";
import GatewaySettingsSection from "./GatewaySettingsSection";
import { formatEventTime } from "../utils/eventTime";

// Keep the real button, mutation, Axios interceptors, gateway query/normalizer,
// and snackbar. Only unrelated Settings panels are omitted.
vi.mock("./EmailAlertsCard", () => ({ default: () => null }));
vi.mock("./OrgConfigSection", () => ({ default: () => null }));
vi.mock("./SiemExportPanel", () => ({ default: () => null }));
// Health check is Owner or Admin only (useGatewayAdmin): an Admin runs it.
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));

const server = setupServer();
const beforeCheck = "2026-04-11T10:00:00Z";
const afterCheck = "2026-04-11T10:05:00Z";
let lastHealthCheck;
let gatewayStatus;
let queryClient;
let completeCheck;
let healthRequests;

// Requests go through the real axios client, whose contract check would
// otherwise load the contract on the first request and delay it.
beforeAll(() => loadOpenApiContract());
beforeAll(() => server.listen({ onUnhandledRequest: "error" }));
afterAll(() => server.close());
afterEach(() => {
  cleanup();
  queryClient.clear();
  server.resetHandlers();
  vi.unstubAllEnvs();
});
beforeEach(() => {
  vi.stubEnv("VITE_API_CONTRACT_STRICT_RESPONSES", "true");
  healthRequests = 0;
  lastHealthCheck = beforeCheck;
  gatewayStatus = "healthy";
  // Wire the app's real query/mutation error handler (src/app.jsx) so duplicate
  // toasts from the global handler are visible to these tests.
  queryClient = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    mutationCache: new MutationCache({ onError: handleError }),
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  server.use(
    http.get("*/agentcc/gateways/", () =>
      HttpResponse.json({
        status: true,
        result: [
          {
            id: "default",
            name: "Test gateway",
            base_url: "http://localhost:8080/v1",
            status: gatewayStatus,
            provider_count: 0,
            model_count: 0,
            last_health_check: lastHealthCheck,
          },
        ],
      }),
    ),
    http.get("*/agentcc/gateways/default/config/", () =>
      HttpResponse.json({
        status: true,
        result: {
          providers: {},
          gateway: { status: "healthy" },
          server: {},
          logging: { request_logging: true, storage_mode: "raw_050" },
        },
      }),
    ),
    http.get("*/agentcc/managed-models/", () =>
      HttpResponse.json({ available: false }),
    ),
    http.get("*/api/deployment-info/", () =>
      HttpResponse.json({ deployment_mode: "oss" }),
    ),
    http.post(
      "*/agentcc/gateways/default/health_check/",
      async ({ request }) => {
        healthRequests += 1;
        expect(await request.json()).toEqual({});
        return new Promise((resolve) => {
          completeCheck = resolve;
        });
      },
    ),
  );
});

function renderSettings() {
  return render(
    <HelmetProvider>
      <QueryClientProvider client={queryClient}>
        <SnackbarProvider>
          <GatewayProvider>
            <GatewaySettingsSection />
          </GatewayProvider>
        </SnackbarProvider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

async function startCheck() {
  renderSettings();
  const user = userEvent.setup();
  // The page frame shows the button while the gateway list loads, disabled
  // until the gateway is known.
  const button = await screen.findByRole("button", { name: "Health check" });
  await waitFor(() => expect(button).toBeEnabled());
  await user.click(button);
  await waitFor(() => expect(healthRequests).toBe(1));
  expect(screen.getByRole("button", { name: "Checking…" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Checking…" }));
  expect(healthRequests).toBe(1);
}

describe("Settings health check", () => {
  it("sends a POST, shows pending feedback, then displays the refreshed server timestamp", async () => {
    await startCheck();
    lastHealthCheck = afterCheck;
    completeCheck(
      HttpResponse.json({
        status: true,
        result: {
          status: "healthy",
          last_health_check: afterCheck,
          health: { status: "ok" },
          providers: { providers: [] },
          provider_count: 0,
          model_count: 0,
        },
      }),
    );
    expect(await screen.findByText("Health check complete")).toBeVisible();
    expect(await screen.findByText(formatEventTime(afterCheck))).toBeVisible();
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Health check" }),
      ).toBeEnabled(),
    );
  });

  it("shows one sanitized error and refreshes the timestamp after an unreachable check", async () => {
    await startCheck();
    lastHealthCheck = afterCheck;
    gatewayStatus = "unreachable";
    const message = "The gateway could not be reached.";
    completeCheck(
      HttpResponse.json(
        {
          status: false,
          result: {
            status: "unreachable",
            error: message,
            last_health_check: afterCheck,
          },
          detail: message,
          details: { status: ["unreachable"], error: [message] },
        },
        { status: 400 },
      ),
    );
    expect(
      await screen.findByText(`Health check failed: ${message}`),
    ).toBeVisible();
    expect(await screen.findByText(formatEventTime(afterCheck))).toBeVisible();
    expect(screen.getByText("Unreachable")).toBeVisible();
    // The global MutationCache handler must not add its raw
    // "unreachable, <timestamp>, <error>" toast next to the hook's message.
    expect(screen.getAllByText(new RegExp(message))).toHaveLength(1);
    expect(screen.queryByText(/^unreachable, /)).not.toBeInTheDocument();
    expect(screen.queryByText("Health check complete")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Health check" })).toBeEnabled();
  });
});
