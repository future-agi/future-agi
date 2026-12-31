import React, { forwardRef } from "react";
import { HelmetProvider } from "react-helmet-async";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import GatewayOverviewPage from "./GatewayOverviewPage";

const state = vi.hoisted(() => ({
  gateway: null,
  overview: { total_requests: 0 },
  hosted: true,
  deploymentModeConfirmed: true,
}));
vi.mock("@tanstack/react-query", async () => {
  const actual = await vi.importActual("@tanstack/react-query");
  return {
    ...actual,
    useMutation: () => ({ mutate: vi.fn(), isPending: false }),
  };
});
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function MockGrid(_props, _ref) {
    return <div data-testid="ag-grid" />;
  }),
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gateway: state.gateway,
    gatewayId: "default",
    hosted: state.hosted,
    deploymentModeConfirmed: state.deploymentModeConfirmed,
    isLoading: false,
    refreshGateways: vi.fn(),
  }),
}));
// One pushed provider measured healthy, so the Endpoint card builds its
// first-request example for the snippet checks below.
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: null }),
  useProviderHealth: () => ({
    data: {
      providers: [
        {
          id: "openai",
          name: "openai",
          healthy: true,
          pushed: true,
          status: "healthy",
          models: ["gpt-4o"],
          request_count: 391,
          error_rate: 0,
        },
      ],
    },
  }),
}));
vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: state.overview }),
}));
vi.mock("../keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({ data: [], isLoading: false }),
}));
vi.mock("../providers/hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({ data: null }),
}));
vi.mock("../onboarding/useRequestCount", () => ({
  useRequestCount: () => ({ data: 0, isLoading: false }),
}));
vi.mock("../models/hooks/useManagedModels", () => ({
  useManagedModelsStatus: () => ({
    data: { available: false, enabled: false },
    isLoading: false,
  }),
  useManagedCatalog: () => ({ data: undefined, isLoading: false }),
}));
vi.mock("../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("./GatewaySnippetKey", () => ({
  default: ({ children }) => children(""),
}));
vi.mock("../onboarding/GettingStarted", () => ({ default: () => null }));

function renderPage() {
  return render(
    <HelmetProvider>
      <GatewayOverviewPage />
    </HelmetProvider>,
  );
}

afterEach(() => {
  vi.unstubAllGlobals();
});

beforeEach(() => {
  state.hosted = true;
  state.deploymentModeConfirmed = true;
  state.gateway = {
    id: "default",
    name: "Gateway",
    baseUrl: "",
    status: "unconfigured",
  };
});

describe("gateway public endpoint on the live overview page", () => {
  it("shows an explicit missing state without a copy action, any request on the marked placeholder", () => {
    renderPage();
    const endpoint = screen.getByTestId("overview-endpoint");
    // The Endpoint row shows the marked placeholder; the note says why.
    expect(
      within(endpoint).getByText("https://YOUR_GATEWAY_URL/v1", {
        selector: "code",
      }),
    ).toBeInTheDocument();
    // Labelled as an example, never passed off as the gateway's address.
    expect(within(endpoint).getByText("Example:")).toBeInTheDocument();
    expect(screen.queryByText("Gateway URL not configured")).toBeNull();
    expect(
      screen.queryByRole("button", { name: /copy endpoint/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText("Send your first request"),
    ).not.toBeInTheDocument();
    // QuickstartCode renders the real pre; a request shown here is built on
    // the marked placeholder, and the note says to replace it.
    const code = endpoint.querySelector("pre");
    if (code) expect(code).toHaveTextContent("https://YOUR_GATEWAY_URL/v1");
    expect(endpoint.textContent).toContain(
      "isn't available from the console right now",
    );
    expect(document.body.textContent).not.toContain("localhost");
    expect(document.body.textContent).not.toContain(
      "https://gateway.futureagi.com/v1",
    );
  });

  // Both original configured-address cases. A hosted public address is the
  // endpoint, with its copy action. A self-hosted deployment's local address
  // is the address the console knows (a standalone stack's console is on the
  // same machine), so the Endpoint row shows it with its copy action, said to
  // be as reported by the gateway; it used to show the placeholder instead.
  // Both recipes are built on the Endpoint row's address: the request example
  // (the healthy provider's model is chosen) and the model-discovery recipe.
  it.each([
    {
      url: "https://gateway.example.com/v1",
      hosted: true,
      snippetUrl: "https://gateway.example.com/v1",
      endpointUrl: "https://gateway.example.com/v1",
      copy: true,
    },
    {
      url: "http://localhost:8090/v1",
      hosted: false,
      snippetUrl: "http://localhost:8090/v1",
      endpointUrl: "http://localhost:8090/v1",
      copy: true,
    },
  ])(
    "keeps the configured endpoint and mode-appropriate snippet for $url",
    ({ url, hosted, snippetUrl, endpointUrl, copy }) => {
      state.hosted = hosted;
      state.gateway = { ...state.gateway, baseUrl: url, status: "healthy" };
      renderPage();
      const endpoint = screen.getByTestId("overview-endpoint");
      expect(
        within(endpoint).getByText(endpointUrl, { selector: "code" }),
      ).toBeInTheDocument();
      const request = endpoint.querySelector("pre");
      expect(request).not.toBeNull();
      expect(request).toHaveTextContent(snippetUrl);
      fireEvent.click(
        within(endpoint).getByRole("button", { name: "Discover models" }),
      );
      const discovery = endpoint.querySelector("pre");
      expect(discovery).not.toBeNull();
      expect(discovery).toHaveTextContent(snippetUrl);
      const copyButton = within(endpoint).queryByRole("button", {
        name: /copy endpoint/i,
      });
      if (copy) expect(copyButton).toBeInTheDocument();
      else expect(copyButton).toBeNull();
      expect(
        screen.queryByText("Gateway URL not configured"),
      ).not.toBeInTheDocument();
      expect(within(endpoint).queryByText("Example:")).toBeNull();
      expect(endpoint.textContent).not.toContain("YOUR_GATEWAY_URL");
    },
  );

  // The console knows this address only from the gateway's own report, so the
  // row says so; the Copy action copies exactly what the row shows.
  it("shows a self-hosted gateway's reported address as the endpoint, with a working Copy action", async () => {
    const user = userEvent.setup();
    state.hosted = false;
    state.gateway = {
      ...state.gateway,
      baseUrl: "http://localhost:8090/v1/",
      status: "healthy",
    };
    renderPage();
    const endpoint = screen.getByTestId("overview-endpoint");
    expect(
      within(endpoint).getByText("http://localhost:8090/v1", {
        selector: "code",
      }),
    ).toBeInTheDocument();
    expect(
      within(endpoint).getByText(/^As reported by the gateway\./),
    ).toBeInTheDocument();
    expect(within(endpoint).queryByText("Example:")).toBeNull();
    await user.click(
      within(endpoint).getByRole("button", { name: "Copy endpoint" }),
    );
    expect(await navigator.clipboard.readText()).toBe(
      "http://localhost:8090/v1",
    );
  });

  it("does not treat a hosted localhost address as a configured public endpoint", () => {
    state.gateway = {
      ...state.gateway,
      baseUrl: "http://localhost:8090/v1",
      status: "healthy",
    };
    renderPage();
    const endpoint = screen.getByTestId("overview-endpoint");
    expect(
      within(endpoint).getByText("https://YOUR_GATEWAY_URL/v1", {
        selector: "code",
      }),
    ).toBeInTheDocument();
    expect(within(endpoint).getByText("Example:")).toBeInTheDocument();
    expect(
      within(endpoint).queryByRole("button", { name: /copy endpoint/i }),
    ).not.toBeInTheDocument();
    const code = endpoint.querySelector("pre");
    if (code) expect(code).toHaveTextContent("https://YOUR_GATEWAY_URL/v1");
    expect(endpoint.textContent).not.toMatch(/localhost/);
  });

  it("withholds the endpoint until the deployment mode is confirmed; any request uses the marked placeholder", () => {
    state.deploymentModeConfirmed = false;
    state.gateway = {
      ...state.gateway,
      baseUrl: "https://gateway.example.com/v1",
      status: "healthy",
    };
    renderPage();
    const endpoint = screen.getByTestId("overview-endpoint");
    expect(within(endpoint).getByText("Example:")).toBeInTheDocument();
    expect(
      within(endpoint).queryByRole("button", { name: /copy endpoint/i }),
    ).not.toBeInTheDocument();
    const code = endpoint.querySelector("pre");
    if (code) expect(code).toHaveTextContent("https://YOUR_GATEWAY_URL/v1");
    expect(endpoint.textContent).not.toContain(state.gateway.baseUrl);
  });

  // The address the browser reaches: with no public gateway URL configured,
  // the backend reports its own loopback default (http://localhost:8090), the
  // gateway's address inside the install. The Endpoint row shows the page's
  // host name with the gateway's published port instead.
  describe("the address the browser reaches", () => {
    it("shows a configured public gateway URL verbatim, without its trailing slash", () => {
      vi.stubGlobal("location", new URL("http://localhost:3100/dashboard"));
      vi.stubGlobal("__FUTURE_AGI_CONFIG__", { AGENTCC_GATEWAY_PORT: "28090" });
      state.hosted = false;
      state.gateway = {
        ...state.gateway,
        baseUrl: "https://gateway.example.com/v1/",
        status: "healthy",
      };
      renderPage();
      const endpoint = screen.getByTestId("overview-endpoint");
      expect(
        within(endpoint).getByText("https://gateway.example.com/v1", {
          selector: "code",
        }),
      ).toBeInTheDocument();
      expect(endpoint.querySelector("pre")).toHaveTextContent(
        "https://gateway.example.com/v1",
      );
      expect(endpoint.textContent).not.toMatch(/localhost|28090/);
      expect(
        within(endpoint).queryByText(/this page's address/),
      ).not.toBeInTheDocument();
    });

    it("derives the endpoint from the page address and the gateway's published port when none is configured", async () => {
      const user = userEvent.setup();
      vi.stubGlobal(
        "location",
        new URL("http://localhost:3100/dashboard/gateway/overview"),
      );
      vi.stubGlobal("__FUTURE_AGI_CONFIG__", { AGENTCC_GATEWAY_PORT: "28090" });
      state.hosted = false;
      state.gateway = {
        ...state.gateway,
        baseUrl: "http://localhost:8090/v1",
        status: "healthy",
      };
      renderPage();
      const endpoint = screen.getByTestId("overview-endpoint");
      expect(
        within(endpoint).getByText("http://localhost:28090/v1", {
          selector: "code",
        }),
      ).toBeInTheDocument();
      expect(endpoint.querySelector("pre")).toHaveTextContent(
        "http://localhost:28090/v1",
      );
      expect(
        within(endpoint).getByText(/this page's address/),
      ).toBeInTheDocument();
      expect(
        within(endpoint).queryByText(/^As reported by the gateway\./),
      ).not.toBeInTheDocument();
      expect(document.body.textContent).not.toMatch(/:8090\b/);
      await user.click(
        within(endpoint).getByRole("button", { name: "Copy endpoint" }),
      );
      expect(await navigator.clipboard.readText()).toBe(
        "http://localhost:28090/v1",
      );
    });

    it("uses the page's host name, so a browser on another machine is given an address it can reach", () => {
      vi.stubGlobal("location", new URL("https://192.0.2.15:3100/dashboard"));
      vi.stubGlobal("__FUTURE_AGI_CONFIG__", { AGENTCC_GATEWAY_PORT: "28090" });
      state.hosted = false;
      state.gateway = {
        ...state.gateway,
        baseUrl: "http://localhost:8090/v1",
        status: "healthy",
      };
      renderPage();
      const endpoint = screen.getByTestId("overview-endpoint");
      expect(
        within(endpoint).getByText("https://192.0.2.15:28090/v1", {
          selector: "code",
        }),
      ).toBeInTheDocument();
      expect(endpoint.textContent).not.toMatch(/localhost|:8090\b/);
    });
  });
});

describe("Overview figures of the last 24 hours", () => {
  afterEach(() => {
    state.overview = { total_requests: 0 };
  });
  const kpis = () => screen.getByTestId("overview-kpis");

  // The API gives cache_hit_rate and no cache_hits.
  it("says how many requests the cache answered", () => {
    state.overview = {
      total_requests: { value: 40 },
      cache_hit_rate: { value: 25 },
    };
    renderPage();
    expect(kpis()).toHaveTextContent("10 cached");
  });

  it("shows no figure for a value that is not a number", () => {
    state.overview = {
      total_requests: { value: 40 },
      avg_latency_ms: { value: "n/a" },
      error_rate: { value: "NaN" },
      cache_hit_rate: { value: "?" },
    };
    renderPage();
    expect(kpis()).not.toHaveTextContent("NaN");
  });
});
