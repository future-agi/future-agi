import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import IntegrationsSection from "../IntegrationsSection";
import {
  HOSTED_UNAVAILABLE_TITLE,
  HOSTED_UNKNOWN_MESSAGE,
} from "../../mcp/hooks/hostedAvailability";

// The status is polled every 30 seconds. One check that fails while somebody
// fills in a form must not close the page, or the tab, the form is in.

const { api, gwStatus, gwConfig } = vi.hoisted(() => ({
  api: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
  gwStatus: { current: null },
  gwConfig: { current: null },
}));

vi.mock("ag-grid-react", () => import("./ag-grid-mock"));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-1", orgLevel: 8 }),
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "user-1" } }),
}));

vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "gw-1",
    gateway: { id: "gw-1", baseUrl: "https://gw.example.com" },
    hosted: true,
    deploymentModeConfirmed: true,
  }),
}));

// The hub panels read the context itself, not the hook above.
vi.mock("../../mcp/hooks/hostedAvailability", async (importOriginal) => ({
  ...(await importOriginal()),
  useOptionalGatewayContext: () => ({
    gatewayId: "gw-1",
    hosted: true,
    deploymentModeConfirmed: true,
  }),
}));

vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
  gatewayAdminRefusal: () => null,
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = /** @type {typeof import("src/utils/axios")} */ (
    await importOriginal()
  );
  return {
    ...actual,
    default: {
      ...actual.default,
      get: api.get,
      post: api.post,
      delete: api.delete,
    },
  };
});

const features = {
  catalog: true,
  credential_vault: true,
  virtual_servers: true,
};

// MCP runs in the Cloud gateway only while that gateway does not use the
// hosted profile, so its answer says self-hosted.
const MCP_ON = {
  enabled: true,
  servers: [],
  features,
  deployment_profile: "self-hosted",
  gateway_mcp_enabled: true,
};
// Django could not reach the gateway: without and with the hosted profile set
// for the backend.
const UNREACHABLE = {
  enabled: true,
  servers: [],
  features,
  reason: "gateway_unreachable",
};
const UNREACHABLE_HOSTED = {
  ...UNREACHABLE,
  enabled: false,
  deployment_profile: "hosted",
  gateway_mcp_enabled: false,
};
const REJECTED = new Error("Network Error");

const testTheme = createTheme({ palette: palette("light"), typography });
let client;

function renderHub(initialEntry) {
  return render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <ThemeProvider theme={testTheme}>
          <MemoryRouter initialEntries={[initialEntry]}>
            <IntegrationsSection />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

async function nextCheckAnswers(answer) {
  gwStatus.current = answer;
  await act(async () => {
    await client.refetchQueries({ queryKey: ["agentcc-mcp-status"] });
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  gwStatus.current = MCP_ON;
  gwConfig.current = { mcp: { enabled: true, servers: {} } };
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });

  api.get.mockImplementation(async (url) => {
    if (String(url).includes("/mcp-status/")) {
      if (gwStatus.current instanceof Error) throw gwStatus.current;
      return { data: { status: true, result: gwStatus.current } };
    }
    if (String(url).includes("/config/")) {
      return { data: { status: true, result: gwConfig.current } };
    }
    // futureagi/agentcc/views/siem.py
    if (String(url).includes("/siem/")) {
      return {
        data: {
          status: true,
          result: String(url).includes("/deliveries/")
            ? { deliveries: [] }
            : { export_available: true, can_manage: true, destinations: [] },
        },
      };
    }
    if (String(url).includes("/connector-catalog/")) {
      return {
        data: {
          status: true,
          result: { apps: [], total: 0, page: 1, per_page: 60 },
        },
      };
    }
    return { data: { status: true, result: [] } };
  });
});

afterEach(() => {
  cleanup();
  client.clear();
});

describe("Connectors & MCP on Cloud while a status check fails", () => {
  it("keeps a new SIEM destination and its text when a status request is lost", async () => {
    gwStatus.current = {
      ...MCP_ON,
      features: { ...features, siem_export: true },
    };
    renderHub("/dashboard/gateway/connectors?hub=calls");
    fireEvent.click(await screen.findByRole("button", { name: "SIEM export" }));
    fireEvent.change(await screen.findByLabelText("Webhook URL"), {
      target: { value: "https://siem.example.test/hooks" },
    });

    await nextCheckAnswers(REJECTED);
    // Longer than the drawer takes to close.
    await act(() => new Promise((resolve) => setTimeout(resolve, 600)));

    expect(screen.getByLabelText("Webhook URL")).toHaveValue(
      "https://siem.example.test/hooks",
    );
  });

  it.each([
    ["the gateway cannot be reached", UNREACHABLE],
    ["the hosted backend fails closed", UNREACHABLE_HOSTED],
    ["the request itself is lost", REJECTED],
  ])("keeps the Add server dialog and its text when %s", async (_, answer) => {
    renderHub("/dashboard/gateway/connectors?hub=mcp&sub=servers");
    fireEvent.click(await screen.findByRole("button", { name: "Add server" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByLabelText(/Server ID/), {
      target: { value: "billing" },
    });

    // Twice: what the last good answer said outlives a second failure.
    await nextCheckAnswers(answer);
    await nextCheckAnswers(answer);

    // The page says that the check failed, and stays.
    expect(
      await screen.findByText(
        answer === REJECTED
          ? "MCP status could not be loaded"
          : "The gateway could not be reached",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(HOSTED_UNAVAILABLE_TITLE)).toBeNull();
    expect(
      within(screen.getByRole("dialog")).getByLabelText(/Server ID/),
    ).toHaveValue("billing");
  });

  it("keeps a new virtual server and its text when a status request is lost", async () => {
    renderHub("/dashboard/gateway/connectors?hub=mcp&sub=virtual");
    fireEvent.click(
      await screen.findByRole("button", { name: "New virtual server" }),
    );
    fireEvent.change(await screen.findByLabelText("Title"), {
      target: { value: "Ops" },
    });

    await nextCheckAnswers(REJECTED);

    // The drawer and the page both say so once the failure has arrived.
    expect(
      (await screen.findAllByText("MCP status could not be loaded")).length,
    ).toBeGreaterThan(0);
    expect(screen.getByTestId("hub-subtab-virtual")).toBeInTheDocument();
    expect(screen.getByLabelText("Title")).toHaveValue("Ops");
  });

  it("keeps a typed credential when a status request is lost, and holds Save", async () => {
    gwConfig.current = {
      mcp: { enabled: true, servers: { crm: { url: "https://crm.test/mcp" } } },
    };
    renderHub("/dashboard/gateway/connectors?hub=security&sub=credentials");
    fireEvent.click(
      await screen.findByRole("button", { name: "Add credential" }),
    );
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByLabelText("Label"), {
      target: { value: "Production key" },
    });

    fireEvent.change(within(dialog).getByLabelText(/^Token/), {
      target: { value: "synthetic-token" },
    });

    await nextCheckAnswers(REJECTED);

    // Said in the dialog itself, beside the Save it holds.
    await screen.findByText("MCP status could not be loaded");
    const stillOpen = screen.getByRole("dialog");
    expect(
      within(stillOpen).getByText("MCP status could not be loaded"),
    ).toBeInTheDocument();
    expect(within(stillOpen).getByLabelText("Label")).toHaveValue(
      "Production key",
    );
    expect(within(stillOpen).getByLabelText(/^Token/)).toHaveValue(
      "synthetic-token",
    );
  });

  it.each([
    ["the gateway cannot be reached", UNREACHABLE],
    ["the hosted backend fails closed", UNREACHABLE_HOSTED],
    ["the request itself is lost", REJECTED],
  ])("stays closed when the first check fails: %s", async (_, answer) => {
    gwStatus.current = answer;
    renderHub("/dashboard/gateway/connectors?hub=mcp&sub=servers");

    expect(await screen.findByText(HOSTED_UNKNOWN_MESSAGE)).toBeInTheDocument();
    expect(screen.queryByTestId("hub-panel-mcp")).toBeNull();

    await nextCheckAnswers(answer);
    expect(screen.getByText(HOSTED_UNKNOWN_MESSAGE)).toBeInTheDocument();
  });

  it("closes when the gateway itself says that MCP is off, and a failed check does not reopen it", async () => {
    renderHub("/dashboard/gateway/connectors?hub=mcp&sub=servers");
    await screen.findByTestId("hub-panel-mcp");

    await nextCheckAnswers({
      enabled: false,
      servers: [],
      features,
      reason: "gateway_mcp_disabled",
      deployment_profile: "hosted",
      gateway_mcp_enabled: false,
    });
    await waitFor(() =>
      expect(screen.getByText(HOSTED_UNAVAILABLE_TITLE)).toBeInTheDocument(),
    );

    await nextCheckAnswers(UNREACHABLE);
    expect(screen.getByText(HOSTED_UNAVAILABLE_TITLE)).toBeInTheDocument();
    expect(screen.queryByTestId("hub-panel-mcp")).toBeNull();
  });
});
