import React, { forwardRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { endpoints } from "src/utils/axios";
import { validateContractedRequestConfig } from "src/api/contracts/openapi-contract";

import { AUTO_LOGS } from "../test-fixtures/autoLogs";
import {
  MANAGED_ON,
  answerFrom,
  contractFailures,
  demoResponses,
  renderModelsAt,
} from "../test-fixtures/harness";
import AutoRoutingPage from "./AutoRoutingPage";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: api.get, post: api.post },
  };
});
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
// Saving auto routing is Owner or Admin only (useGatewayAdmin); these cases
// act as an Owner.
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));
// What the platform reports for the gateway, and whether this is a hosted
// deployment (GatewayContext's `hosted`): a hosted page calls auto at the
// gateway's own URL, a self-hosted one at the placeholder.
const gw = vi.hoisted(() => ({
  baseUrl: "http://localhost:28490/v1",
  hosted: false,
  deploymentModeConfirmed: true,
  retryDeploymentMode: vi.fn(),
}));
vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "default",
    gateway: { id: "default", baseUrl: gw.baseUrl },
    hosted: gw.hosted,
    deploymentModeConfirmed: gw.deploymentModeConfirmed,
    retryDeploymentMode: gw.retryDeploymentMode,
  }),
}));
const grid = vi.hoisted(() => ({ props: null }));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function MockGrid(props, _ref) {
    grid.props = props;
    return <div data-testid="ag-grid" />;
  }),
}));

const URL = "/dashboard/gateway/models/auto";

// R-LIT classified (UI copy): the note shown beside a request built on the
// placeholder when no confirmed public URL is known.
const NO_URL_NOTE =
  "The gateway's public URL isn't available from the console right now, so these requests use the placeholder https://YOUR_GATEWAY_URL/v1. Replace it with your gateway's address before you run them, or reload the page to try again.";

const responses = (overrides = {}) =>
  demoResponses(endpoints, {
    [endpoints.gateway.config("default")]: {
      status: true,
      result: { routing: { auto: { preference: "balanced" } } },
    },
    [endpoints.gateway.requestLogs]: AUTO_LOGS,
    ...overrides,
  });

const open = (r = responses()) => {
  api.get.mockImplementation(answerFrom(r));
  return renderModelsAt(URL, <AutoRoutingPage />);
};

// Every request the page sent must pass the API contract.
afterEach(async () => {
  vi.unstubAllGlobals();
  expect(await contractFailures(api)).toEqual([]);
});

beforeEach(() => {
  api.get.mockReset();
  grid.props = null;
  gw.baseUrl = "http://localhost:28490/v1";
  gw.hosted = false;
  gw.deploymentModeConfirmed = true;
  gw.retryDeploymentMode.mockReset();
});

describe("auto routing page", () => {
  it("is its own Future AGI page", async () => {
    open();
    const title = await screen.findByRole("heading", {
      level: 1,
      name: "Auto routing",
    });
    expect(window.getComputedStyle(title).fontSize).toBe("14px");
  });

  // The page reads the latest requests (GET /agentcc/request-logs/, within
  // the API contract, whose query keys the app's contract layer checks) and
  // keeps the auto-routed ones itself.
  it("reads the latest requests within the API contract", async () => {
    open();
    await waitFor(() =>
      expect(
        api.get.mock.calls.find(
          ([url]) => url === endpoints.gateway.requestLogs,
        ),
      ).toBeTruthy(),
    );
    const [url, config] = api.get.mock.calls.find(
      ([u]) => u === endpoints.gateway.requestLogs,
    );
    expect(config.params).toEqual({ limit: 200, ordering: "-started_at" });
    expect(
      validateContractedRequestConfig({ method: "get", url, ...config }).ok,
    ).toBe(true);
  });

  it("keeps only the auto-routed requests and says how many it looked at", async () => {
    open(
      responses({
        [endpoints.gateway.requestLogs]: {
          count: 603,
          results: [
            {
              id: "plain",
              request_id: "r0",
              model: "gpt-4o-mini",
              metadata: {},
            },
            ...AUTO_LOGS.results,
          ],
        },
      }),
    );
    await waitFor(() => expect(grid.props?.rowData).toHaveLength(4));
    expect(
      screen.getByText(/4 of your latest 5 requests were sent as model "auto"/),
    ).toBeInTheDocument();
  });

  // The ranking sentence matches routing/auto.go ChooseAuto: the score starts
  // from how well the price tier fits the task and the preference. It
  // promises no health handling (the latency and error figures are shared per
  // provider id, and a candidate whose calls all failed takes no deduction).
  it("explains what auto does", async () => {
    open();
    const how = await screen.findByRole("region", {
      name: "How auto routes a request",
    });
    expect(how).toHaveTextContent(
      "Auto ranks the models your providers serve by how well their price tier fits the task and your preference.",
    );
    expect(how).toHaveTextContent(
      /next two models in the ranking become fallbacks/,
    );
    expect(how).toHaveTextContent(
      "plus current models from major vendors in the Future AGI catalogue while Future AGI credits are on",
    );
    expect(how).not.toHaveTextContent(/5%|Recent calls|failing/);
    expect(how).not.toHaveTextContent(/preview/i);
  });

  it("shows the selected request outcome and links to that exact request with its historical date", async () => {
    const requestId = "request / with&symbols";
    open(
      responses({
        [endpoints.gateway.requestLogs]: {
          count: 1,
          results: [
            {
              ...AUTO_LOGS.results[0],
              request_id: requestId,
              status_code: 503,
              is_error: true,
            },
          ],
        },
      }),
    );
    const candidates = await screen.findByRole("region", {
      name: "Candidates",
    });
    expect(candidates).toHaveTextContent("Request error · HTTP 503");
    expect(candidates).not.toHaveTextContent("No error reported");
    const href = within(candidates)
      .getByRole("link", { name: "Open request in Logs" })
      .getAttribute("href");
    const target = new globalThis.URL(href, "https://console.example.test");
    expect(target.pathname).toBe("/dashboard/gateway/logs");
    expect(target.searchParams.get("request_id")).toBe(requestId);
    expect(target.searchParams.get("started_after")).toBe(
      "2026-10-20T00:00:00.000Z",
    );
    expect(target.searchParams.get("started_before")).toBe(
      "2026-10-21T00:00:00.000Z",
    );
    expect(target.searchParams.has("is_error")).toBe(false);
  });

  it("can refresh a successful sample and retains it with an honest failed-refresh warning", async () => {
    const r = responses();
    open(r);
    const candidates = await screen.findByRole("region", {
      name: "Candidates",
    });
    expect(candidates).toHaveTextContent("HTTP 200 · No error reported");
    expect(screen.getByText(/Updated \d+ (s|min|h) ago/)).toBeInTheDocument();
    expect(screen.getByText(/latest 200 requests only/)).toBeInTheDocument();
    const before = api.get.mock.calls.filter(
      ([url]) => url === endpoints.gateway.requestLogs,
    ).length;
    r[endpoints.gateway.requestLogs] = new Error("Refresh failed");
    await userEvent.click(
      screen.getByRole("button", { name: "Refresh decisions" }),
    );
    await screen.findByText(/Could not refresh decisions/);
    expect(
      api.get.mock.calls.filter(
        ([url]) => url === endpoints.gateway.requestLogs,
      ),
    ).toHaveLength(before + 1);
    expect(
      screen.getByRole("region", { name: "Candidates" }),
    ).toBeInTheDocument();
    r[endpoints.gateway.requestLogs] = { count: 0, results: [] };
    await userEvent.click(
      screen.getByRole("button", { name: "Refresh decisions" }),
    );
    await screen.findByText("No auto-routed requests yet");
    expect(
      screen.queryByText(/Could not refresh decisions/),
    ).not.toBeInTheDocument();
  });

  it("does not invent a successful outcome or a request link when neither was reported", async () => {
    open(
      responses({
        [endpoints.gateway.requestLogs]: {
          count: 1,
          results: [
            {
              ...AUTO_LOGS.results[0],
              request_id: "",
              status_code: null,
              is_error: false,
            },
          ],
        },
      }),
    );
    const candidates = await screen.findByRole("region", {
      name: "Candidates",
    });
    expect(candidates).toHaveTextContent("Outcome not reported");
    expect(
      within(candidates).queryByRole("link", { name: "Open request in Logs" }),
    ).not.toBeInTheDocument();
  });

  it("shows the models auto chose most often", async () => {
    open();
    const share = await screen.findByRole("region", {
      name: "Chosen most often",
    });
    await waitFor(() =>
      expect(share).toHaveTextContent("mistralai/ministral-8b-2512"),
    );
    expect(share).toHaveTextContent("75%");
    expect(share).toHaveTextContent(/last 4 auto-routed requests/);
  });

  it("lists recent decisions and shows the candidates of the selected one", async () => {
    open();
    await waitFor(() => expect(grid.props?.rowData).toHaveLength(4));
    const candidates = await screen.findByRole("region", {
      name: "Candidates",
    });
    // The latest decision is selected first.
    expect(
      within(candidates).getByRole("table", { name: "Ranked candidates" }),
    ).toHaveTextContent("mistralai/ministral-14b-2512");
    expect(candidates).toHaveTextContent("Top 5 of 64 considered");
    // Ten models set aside for one reason read as one line, not ten.
    const setAside = within(candidates).getByRole("table", {
      name: "Set aside",
    });
    expect(setAside.rows).toHaveLength(1);
    expect(setAside.rows[0]).toHaveTextContent(
      "Your organization's Future AGI model policy does not allow it",
    );
    expect(setAside.rows[0]).toHaveTextContent("10 models");
    expect(setAside.rows[0]).toHaveTextContent("amazon/nova-2-lite-v1");
    expect(setAside.rows[0]).toHaveTextContent("deepseek/deepseek-v4.1-flash");
    act(() => grid.props.onRowClicked({ data: grid.props.rowData[1] }));
    await waitFor(() =>
      expect(
        within(candidates).getByRole("table", { name: "Ranked candidates" })
          .rows[1],
      ).toHaveTextContent("mistralai/ministral-8b-2512"),
    );
  });

  // A ranked candidate opens its model page (Overview, Try it, API) where it
  // has one: the catalog's page here. One neither the catalog nor any of the
  // org's providers has is shown without a link.
  it("links each ranked candidate that has a model page to it", async () => {
    open();
    const candidates = await screen.findByRole("region", {
      name: "Candidates",
    });
    const ranked = within(candidates).getByRole("table", {
      name: "Ranked candidates",
    });
    await waitFor(() =>
      expect(
        within(ranked).getByRole("link", {
          name: "anthropic/claude-haiku-5.5",
        }),
      ).toHaveAttribute(
        "href",
        "/dashboard/gateway/models/anthropic/claude-haiku-5.5",
      ),
    );
    expect(
      within(ranked).getByText("mistralai/ministral-14b-2512"),
    ).toBeTruthy();
    expect(
      within(ranked).queryByRole("link", {
        name: "mistralai/ministral-14b-2512",
      }),
    ).toBeNull();
  });

  // With managed models off there is no catalog: an own-key candidate (the
  // model its provider lists, and that provider) opens
  // /models/<provider>/<model>, and a model no provider of the org serves
  // has no link.
  it("links own-key candidates to their pages where no managed models are offered", async () => {
    const decision = {
      model: "gpt-4o-mini",
      provider: "openai",
      task_tier: "simple",
      preference: "balanced",
      considered: 4,
      ranked: [
        { model: "gpt-4o-mini", provider: "openai", tier: 0.1, score: 0.9 },
        { model: "gpt-4o", provider: "flaky-upstream", tier: 0.2, score: 0.8 },
        { model: "llama-3", provider: "openai", tier: 0.2, score: 0.7 },
        {
          model: "anthropic/claude-haiku-5.5",
          provider: "openrouter",
          tier: 0.1,
          score: 0.6,
        },
      ],
      rejected: [],
      fallbacks: [],
    };
    open(
      responses({
        [endpoints.gateway.managedModels]: {
          status: true,
          result: { available: false, enabled: false },
        },
        [endpoints.gateway.requestLogs]: {
          count: 1,
          results: [
            {
              id: "own-1",
              request_id: "01OWNKEYAUTO",
              model: "gpt-4o-mini",
              provider: "openai",
              started_at: "2026-10-24T10:00:00Z",
              latency_ms: 12,
              cost: "0.000001",
              status_code: 200,
              is_error: false,
              metadata: {
                auto_model: "gpt-4o-mini",
                auto_requested: "auto",
                auto_task_tier: "simple",
                auto_preference: "balanced",
                auto_considered: "4",
                auto_decision: JSON.stringify(decision),
                billing_mode: "byok",
              },
            },
          ],
        },
      }),
    );
    const candidates = await screen.findByRole("region", {
      name: "Candidates",
    });
    const ranked = within(candidates).getByRole("table", {
      name: "Ranked candidates",
    });
    await waitFor(() =>
      expect(
        within(ranked).getByRole("link", { name: "gpt-4o-mini" }),
      ).toHaveAttribute("href", "/dashboard/gateway/models/openai/gpt-4o-mini"),
    );
    expect(
      within(ranked).getByRole("link", { name: "gpt-4o" }),
    ).toHaveAttribute(
      "href",
      "/dashboard/gateway/models/flaky-upstream/gpt-4o",
    );
    expect(within(ranked).queryByRole("link", { name: "llama-3" })).toBeNull();
    expect(
      within(ranked).queryByRole("link", {
        name: "anthropic/claude-haiku-5.5",
      }),
    ).toBeNull();
    expect(within(ranked).getAllByRole("link")).toHaveLength(2);
  });

  it("says when no request has used auto yet", async () => {
    open(
      responses({
        [endpoints.gateway.requestLogs]: { count: 0, results: [] },
      }),
    );
    expect(
      await screen.findByText("No auto-routed requests yet"),
    ).toBeInTheDocument();
    expect(screen.getAllByText(/"model": "auto"/).length).toBeGreaterThan(0);
  });

  it("doesn't ask for a request when logging is off, since none would show up", async () => {
    open(
      responses({
        [endpoints.gateway.config("default")]: {
          status: true,
          result: { logging: { request_logging: false } },
        },
        [endpoints.gateway.requestLogs]: { count: 0, results: [] },
      }),
    );
    expect(
      await screen.findByText("No auto decisions to show"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("request-logging-off-banner")).toBeVisible();
    expect(screen.queryByText("No auto-routed requests yet")).toBeNull();
    expect(
      screen.queryByRole("button", { name: "See the example request" }),
    ).toBeNull();
  });

  it("shows a retryable error when the logs cannot load", async () => {
    open(
      responses({
        [endpoints.gateway.requestLogs]: new Error("timeout"),
      }),
    );
    expect(
      await screen.findByText("Couldn't load recent auto decisions"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Try again" }),
    ).toBeInTheDocument();
  });

  // Without the managed catalog the candidate field offers only
  // the org's providers. The page says so once, above Settings, with Try again,
  // and raises no app-wide toast (the status read is errorHandled).
  it("says once, with Try again, when the managed catalog cannot be read", async () => {
    const r = responses({
      [endpoints.gateway.managedModels]: new Error("Request failed (500)"),
    });
    open(r);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Couldn't load the Future AGI catalogue");
    expect(alert).toHaveTextContent(/your providers' models only/);
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    r[endpoints.gateway.managedModels] = { status: true, result: MANAGED_ON };
    await userEvent.click(
      within(alert).getByRole("button", { name: "Try again" }),
    );
    await waitFor(() =>
      expect(
        screen.queryByText(/Couldn't load the Future AGI catalogue/),
      ).toBeNull(),
    );
  });

  it("says the same when the status answers but the catalog does not", async () => {
    open(
      responses({
        [endpoints.gateway.managedModelsCatalog]: new Error("timeout"),
      }),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't load the Future AGI catalogue",
    );
  });

  it("keeps the settings: preference, candidates and price caps", async () => {
    open();
    expect(
      await screen.findByRole("button", { name: /^Balanced/ }),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Candidate models")).toBeInTheDocument();
    expect(screen.getByLabelText("Max input price")).toBeInTheDocument();
  });

  it("shows how to call auto, with the preference header", async () => {
    open();
    expect(
      (await screen.findAllByText(/"model": "auto"/)).length,
    ).toBeGreaterThan(0);
    expect(
      screen.getAllByText(/x-agentcc-auto-preference/).length,
    ).toBeGreaterThan(0);
    await userEvent.click(screen.getByRole("button", { name: "Python" }));
    expect(screen.getByText(/model="auto"/)).toBeInTheDocument();
  });

  // R-LIT synthetic: a visibly fake public gateway URL (RFC 2606 .test host),
  // the value AGENTCC_GATEWAY_PUBLIC_URL would give a hosted deployment.
  it("calls auto at a hosted deployment's configured public URL in every language, never the placeholder or localhost", async () => {
    gw.hosted = true;
    gw.baseUrl = "https://gateway.example.test/v1";
    open();
    const call = (
      await screen.findByRole("heading", { name: "Call auto" })
    ).closest("section");
    for (const language of ["cURL", "Python", "TypeScript"]) {
      await userEvent.click(
        within(call).getByRole("button", { name: language }),
      );
      expect(call.textContent, language).toContain(
        "https://gateway.example.test/v1",
      );
      expect(call.textContent, language).not.toMatch(
        /YOUR_GATEWAY_URL|localhost/i,
      );
    }
  });

  // R-LIT classified (UI copy): the placeholder is literal text the reader
  // replaces, pinned as written; the reported address is the local default.
  it("calls auto at the placeholder on a self-hosted deployment, not the address the platform reports", async () => {
    // A remote browser: on a loopback page (jsdom's default) a loopback
    // gateway address is shown as reported (gatewayEndpoint.loopback.test.js).
    // R-LIT synthetic: RFC 2606 .test host.
    vi.stubGlobal(
      "location",
      new globalThis.URL(
        "https://console.example.test/dashboard/gateway/models/auto",
      ),
    );
    open();
    const call = (
      await screen.findByRole("heading", { name: "Call auto" })
    ).closest("section");
    for (const language of ["cURL", "Python", "TypeScript"]) {
      await userEvent.click(
        within(call).getByRole("button", { name: language }),
      );
      expect(call.textContent, language).toContain(
        "https://YOUR_GATEWAY_URL/v1",
      );
      expect(call.textContent, language).not.toMatch(/localhost/i);
    }
    // The placeholder says what to put in its place, as everywhere else.
    expect(call.textContent).toContain(NO_URL_NOTE);
  });

  it("gives a hosted deployment with no public URL the note and a request on the marked placeholder", async () => {
    gw.hosted = true;
    gw.baseUrl = "";
    open();
    const call = (
      await screen.findByRole("heading", { name: "Call auto" })
    ).closest("section");
    expect(call.textContent).toContain(NO_URL_NOTE);
    expect(call.querySelector("pre")?.textContent).toContain(
      "https://YOUR_GATEWAY_URL/v1",
    );
    expect(call.textContent).not.toMatch(/localhost/i);
  });

  // R-LIT synthetic: platform default and loopback URLs; placeholder is UI copy.
  it.each([
    "http://localhost:8090/v1",
    "http://127.0.0.1:8090/v1",
    "http://[::1]:8090/v1",
    "https://YOUR_GATEWAY_URL/v1",
  ])(
    "builds hosted Auto requests on the marked placeholder, never at %s",
    async (baseUrl) => {
      gw.hosted = true;
      gw.baseUrl = baseUrl;
      open();
      const call = (
        await screen.findByRole("heading", { name: "Call auto" })
      ).closest("section");
      expect(call.textContent).toContain(NO_URL_NOTE);
      const code = call.querySelector("pre")?.textContent || "";
      expect(code).toContain("https://YOUR_GATEWAY_URL/v1");
      // No loopback address anywhere in the section, not just in the code.
      expect(call.textContent).not.toMatch(/localhost|127\.0\.0\.1|\[::1\]/i);
    },
  );

  it("offers a deployment-mode retry and a request on the marked placeholder while mode is unconfirmed", async () => {
    gw.deploymentModeConfirmed = false;
    gw.baseUrl = "https://gateway.example.test/v1";
    open();
    const call = (
      await screen.findByRole("heading", { name: "Call auto" })
    ).closest("section");
    expect(call.textContent).toContain(NO_URL_NOTE);
    expect(call.querySelector("pre")?.textContent).toContain(
      "https://YOUR_GATEWAY_URL/v1",
    );
    expect(call.textContent).not.toContain("https://gateway.example.test/v1");
    await userEvent.click(
      within(call).getByRole("button", { name: "Try again" }),
    );
    expect(gw.retryDeploymentMode).toHaveBeenCalledTimes(1);
  });
});
