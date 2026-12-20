import React, { Suspense, forwardRef } from "react";
import {
  afterEach,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Outlet, useLocation, useRoutes } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { dashboardRoutes } from "src/routes/sections/dashboard";
import { endpoints } from "src/utils/axios";

import {
  MANAGED_ON,
  answerFrom,
  demoResponses,
  renderModelsAt,
} from "../test-fixtures/harness";
import ModelDetailPage from "./ModelDetailPage";
import { buildModelQuickstartSnippets } from "./providerBrand";

const LOOPBACK_URL = "http://localhost:8090/v1";
const PUBLIC_URL = "https://gateway.example.test/v1";
const IN_CLUSTER_URL = "http://agentcc-gateway:8090/v1";
const PLACEHOLDER_URL = "https://YOUR_GATEWAY_URL/v1";

const gatewayState = vi.hoisted(() => ({
  baseUrl: "http://localhost:8090/v1",
  hosted: false,
  deploymentModeConfirmed: true,
  retryDeploymentMode: vi.fn(),
}));

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: api.get, post: api.post },
  };
});

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15, currentOrganizationId: "org-1" }),
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-1" }),
}));

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ user: { id: "user-1" } }),
}));

vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "default",
    gateway: {
      id: "default",
      name: "Default",
      baseUrl: gatewayState.baseUrl,
      delegatedPlaygroundAvailable: true,
    },
    hosted: gatewayState.hosted,
    deploymentModeConfirmed: gatewayState.deploymentModeConfirmed,
    retryDeploymentMode: gatewayState.retryDeploymentMode,
  }),
}));

vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function MockGrid() {
    return <div data-testid="ag-grid" />;
  }),
}));

vi.mock("react-apexcharts", () => ({ default: () => null }));

const theme = createTheme({ palette: palette("light"), typography });

const PROVIDERS_WITH_UNSLASHED = {
  status: true,
  result: {
    providers: [
      { id: "openai", name: "OpenAI", models: ["gpt-4o"], pushed: true },
      { id: "anthropic", name: "Anthropic", models: ["claude-haiku-5.5"], pushed: true },
    ],
  },
};

function setupMockResponses(overrides = {}) {
  api.get.mockImplementation(
    answerFrom(
      demoResponses(endpoints, {
        [endpoints.gateway.list]: {
          result: [
            {
              id: "default",
              name: "Default",
              base_url: gatewayState.baseUrl,
            },
          ],
        },
        [endpoints.gateway.config("default")]: { status: true, result: { routing: {} } },
        [endpoints.gateway.providers("default")]: PROVIDERS_WITH_UNSLASHED,
        ...overrides,
      }),
    ),
  );
}

function renderDashboardRoute(url) {
  const location = { pathname: null, search: null };
  const Probe = () => {
    ({ pathname: location.pathname, search: location.search } = useLocation());
    return null;
  };
  const [dashboard] = dashboardRoutes(null, null, { isCloud: true });
  const gateway = dashboard.children.find((c) => c.path === "gateway");
  const AppRoutes = () =>
    useRoutes([
      {
        path: "/dashboard",
        element: (
          <Suspense fallback={null}>
            <Outlet />
          </Suspense>
        ),
        children: [
          gateway,
          { path: "*", element: <div data-testid="outside-gateway" /> },
        ],
      },
    ]);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <ThemeProvider theme={theme}>
          <MemoryRouter initialEntries={[url]}>
            <Probe />
            <AppRoutes />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
  return { location };
}

function renderDetail(url = "/dashboard/gateway/models/openai/gpt-4o") {
  setupMockResponses();
  return renderModelsAt(url, <ModelDetailPage />);
}

async function readApiQuickstartSnippets() {
  const quickstart = await screen.findByTestId("model-quickstart-code");
  const codeByTab = {};
  for (const key of ["python", "typescript", "curl", "cli"]) {
    await userEvent.click(within(quickstart).getByTestId(`quickstart-tab-${key}`));
    codeByTab[key] = quickstart.querySelector("pre")?.textContent || "";
  }
  return { quickstart, codeByTab };
}

async function readModalSnippets() {
  await userEvent.click(screen.getByRole("tab", { name: "Try it" }));
  await userEvent.click(screen.getByTestId("view-api-request-btn"));
  const dialog = await screen.findByRole("dialog");
  const codeByTab = {};
  for (const label of ["cURL", "Python", "TypeScript"]) {
    await userEvent.click(within(dialog).getByRole("tab", { name: label }));
    codeByTab[label] = dialog.querySelector("pre")?.textContent || "";
  }
  return { dialog, codeByTab };
}

async function closeDialog(dialog) {
  await userEvent.click(within(dialog).getAllByRole("button", { name: "Close" })[0]);
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
}

async function readApiTabSnippets() {
  const apiTab = await screen.findByRole("tab", { name: "API" });
  await userEvent.click(apiTab);
  await screen.findByText("Call this model");
  const requestSection = screen.getByRole("region", { name: "Call this model" });
  const langGroup = within(requestSection).getByRole("group", {
    name: "Request language",
  });
  const codeByLang = {};
  for (const label of ["cURL", "Python", "TypeScript"]) {
    await userEvent.click(
      within(langGroup).getByRole("button", { name: label }),
    );
    codeByLang[label] = requestSection.querySelector("pre")?.textContent || "";
  }
  const headersSection = screen.getByRole("region", {
    name: "Gateway headers",
  });
  const headersCode = headersSection.querySelector("pre")?.textContent || "";
  return { codeByLang, headersCode };
}

describe("Gateway model detail pages: routes, gatewayEndpoint(), and sk-agentcc- hints", () => {
  beforeEach(() => {
    vi.stubGlobal("location", new URL("http://localhost:3100/dashboard/gateway"));
    vi.stubGlobal("__FUTURE_AGI_CONFIG__", {});
    gatewayState.baseUrl = LOOPBACK_URL;
    gatewayState.hosted = false;
    gatewayState.deploymentModeConfirmed = true;
    gatewayState.retryDeploymentMode = vi.fn();
    api.get.mockReset();
    api.post.mockReset();
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("mounts models/:id in the gateway dashboard routes alongside models/:provider/:model", async () => {
    const [dashboard] = dashboardRoutes(null, null, { isCloud: true });
    const gateway = dashboard.children.find((c) => c.path === "gateway");
    const gatewayChildren = gateway.children.flatMap((c) =>
      c.children ? [c, ...c.children] : [c],
    );
    expect(gatewayChildren.some((c) => c.path === "models/:id")).toBe(true);

    setupMockResponses({
      [endpoints.gateway.managedModels]: {
        status: true,
        result: { ...MANAGED_ON, available: false, enabled: false },
      },
    });
    const { location } = renderDashboardRoute("/dashboard/gateway/models/gpt-4o");
    expect(
      await screen.findByRole("heading", { level: 1, name: "gpt-4o" }, { timeout: 15000 }),
    ).toBeInTheDocument();
    expect(location.pathname).toBe("/dashboard/gateway/models/gpt-4o");
  });

  it("shows model name and ID once on Overview and keeps QuickstartCodeCard on the API tab only", async () => {
    renderDetail();

    const heading = await screen.findByRole("heading", { level: 1, name: "GPT-4o" });
    expect(heading).toBeInTheDocument();
    expect(screen.getAllByText("GPT-4o")).toHaveLength(1);
    expect(screen.getAllByRole("button", { name: "Copy model ID" })).toHaveLength(1);

    const hero = screen.getByTestId("model-overview-hero");
    expect(within(hero).queryByRole("button", { name: "Copy model ID" })).toBeNull();
    expect(within(hero).queryByText("openai/gpt-4o")).toBeNull();
    expect(screen.queryByTestId("model-quickstart-code")).toBeNull();

    await userEvent.click(screen.getByRole("tab", { name: "Try it" }));
    expect(screen.queryByTestId("model-quickstart-code")).toBeNull();

    await userEvent.click(screen.getByRole("tab", { name: "API" }));
    expect(await screen.findByTestId("model-quickstart-code")).toBeInTheDocument();
  });

  it("resolves loopback console to http://localhost:8090/v1 across Try it and API tabs without hardcoded gateway.futureagi.com", async () => {
    renderDetail();
    await screen.findByTestId("model-overview-hero");
    expect(screen.queryByTestId("model-quickstart-code")).toBeNull();

    const { dialog, codeByTab: modalCodes } = await readModalSnippets();
    for (const [label, code] of Object.entries(modalCodes)) {
      expect(code, label).toContain(LOOPBACK_URL);
      expect(code, label).toContain("sk-agentcc-");
      expect(code, label).not.toContain("YOUR_GATEWAY_URL");
      expect(code, label).not.toContain("gateway.futureagi.com");
    }
    await closeDialog(dialog);

    const { codeByLang, headersCode } = await readApiTabSnippets();
    for (const [label, code] of Object.entries(codeByLang)) {
      expect(code, label).toContain(LOOPBACK_URL);
      expect(code, label).toContain("sk-agentcc-");
      expect(code, label).not.toContain("YOUR_GATEWAY_URL");
      expect(code, label).not.toContain("gateway.futureagi.com");
    }
    expect(headersCode).toContain(LOOPBACK_URL);
    expect(headersCode).toContain("sk-agentcc-");
    expect(screen.getByRole("button", { name: "Copy base URL" })).toBeInTheDocument();

    const { quickstart, codeByTab } = await readApiQuickstartSnippets();
    for (const [key, code] of Object.entries(codeByTab)) {
      if (key !== "cli") {
        expect(code, key).toContain(LOOPBACK_URL);
      }
      expect(code, key).toContain("sk-agentcc-");
      expect(code, key).not.toContain("YOUR_GATEWAY_URL");
      expect(code, key).not.toContain("gateway.futureagi.com");
    }
    expect(quickstart.textContent).not.toContain("YOUR_GATEWAY_URL");
    expect(document.body.textContent).not.toContain("gateway.futureagi.com");
  });

  it("passes configured public gateway URL through on Try it and API tabs", async () => {
    gatewayState.hosted = true;
    gatewayState.deploymentModeConfirmed = true;
    gatewayState.baseUrl = `${PUBLIC_URL}/`;
    renderDetail();
    await screen.findByTestId("model-overview-hero");
    expect(screen.queryByTestId("model-quickstart-code")).toBeNull();

    const { dialog, codeByTab: modalCodes } = await readModalSnippets();
    for (const [label, code] of Object.entries(modalCodes)) {
      expect(code, label).toContain(PUBLIC_URL);
      expect(code, label).toContain("sk-agentcc-");
    }
    await closeDialog(dialog);

    const { codeByLang, headersCode } = await readApiTabSnippets();
    for (const [label, code] of Object.entries(codeByLang)) {
      expect(code, label).toContain(PUBLIC_URL);
      expect(code, label).toContain("sk-agentcc-");
    }
    expect(headersCode).toContain(PUBLIC_URL);

    const { codeByTab } = await readApiQuickstartSnippets();
    for (const [key, code] of Object.entries(codeByTab)) {
      if (key !== "cli") {
        expect(code, key).toContain(PUBLIC_URL);
      }
      expect(code, key).toContain("sk-agentcc-");
      expect(code, key).not.toContain("gateway.futureagi.com");
    }
    expect(document.body.textContent).not.toContain("gateway.futureagi.com");
  });

  it.each([
    {
      label: "hosted deployment with loopback reported endpoint",
      hosted: true,
      deploymentModeConfirmed: true,
      baseUrl: LOOPBACK_URL,
      expectedReported: LOOPBACK_URL,
    },
    {
      label: "unconfirmed deployment with in-cluster reported endpoint",
      hosted: false,
      deploymentModeConfirmed: false,
      baseUrl: IN_CLUSTER_URL,
      expectedReported: IN_CLUSTER_URL,
    },
  ])(
    "shows placeholder plus reported endpoint and AGENTCC_GATEWAY_PUBLIC_URL hint when $label",
    async ({ hosted, deploymentModeConfirmed, baseUrl, expectedReported }) => {
      gatewayState.hosted = hosted;
      gatewayState.deploymentModeConfirmed = deploymentModeConfirmed;
      gatewayState.baseUrl = baseUrl;
      renderDetail();
      await screen.findByTestId("model-overview-hero");
      expect(screen.queryByTestId("model-quickstart-code")).toBeNull();

      const { dialog, codeByTab: modalCodes } = await readModalSnippets();
      for (const [label, code] of Object.entries(modalCodes)) {
        expect(code, label).toContain(PLACEHOLDER_URL);
        expect(code, label).toContain("sk-agentcc-");
      }
      const modalNote = within(dialog).getByTestId("view-api-endpoint-note");
      expect(modalNote).toHaveTextContent("AGENTCC_GATEWAY_PUBLIC_URL");
      expect(modalNote).toHaveTextContent(expectedReported);
      await closeDialog(dialog);

      const { codeByLang } = await readApiTabSnippets();
      for (const [label, code] of Object.entries(codeByLang)) {
        expect(code, label).toContain(PLACEHOLDER_URL);
        expect(code, label).toContain("sk-agentcc-");
      }
      const apiNote = screen.getByTestId("model-api-endpoint-note");
      expect(apiNote).toHaveTextContent("AGENTCC_GATEWAY_PUBLIC_URL");
      expect(apiNote).toHaveTextContent(expectedReported);

      const { codeByTab } = await readApiQuickstartSnippets();
      for (const [key, code] of Object.entries(codeByTab)) {
        if (key !== "cli") {
          expect(code, key).toContain(PLACEHOLDER_URL);
        }
        expect(code, key).toContain("sk-agentcc-");
        expect(code, key).not.toContain("gateway.futureagi.com");
      }
      const quickstartNote = screen.getByTestId("quickstart-endpoint-note");
      expect(quickstartNote).toHaveTextContent("AGENTCC_GATEWAY_PUBLIC_URL");
      expect(quickstartNote).toHaveTextContent(expectedReported);
      expect(document.body.textContent).not.toContain("gateway.futureagi.com");
    },
  );

  it("includes sk-agentcc- hint in every quickstart snippet including Omega CLI and zero gateway.futureagi.com", () => {
    const snippets = buildModelQuickstartSnippets({
      modelId: "openai/gpt-4o",
      baseUrl: PUBLIC_URL,
    });
    for (const [key, item] of Object.entries(snippets)) {
      expect(item.code, key).toContain("sk-agentcc-");
      expect(item.code, key).toContain("AGENTCC_API_KEY");
      expect(item.code, key).not.toContain("gateway.futureagi.com");
    }
  });
});
