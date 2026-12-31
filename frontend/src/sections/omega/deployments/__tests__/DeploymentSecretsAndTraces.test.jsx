import React from "react";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { serializeFilterListForApi } from "src/api/contracts/filter-contract";
import {
  buildObserveLink,
  deploymentObserveFilters,
} from "src/sections/omega/shared/observeLinks";

import DeploymentDetailPage from "../DeploymentDetailPage";
import {
  DeploymentEnvSecretsPane,
  DeploymentTracesPane,
} from "../detail/DeploymentLiveWorkspace";
import DeploymentOverview from "../detail/DeploymentOverview";
import { deploymentPath } from "../lib/links";
import { ID, detailView, fakeApi, renderDeployments } from "./helpers";
import { session, workspace } from "./session-mock";

const tracerState = vi.hoisted(() => ({
  getTracesFn: () => "/tracer/trace/list_traces_of_session/",
  readQuery: vi.fn(),
  axiosGet: vi.fn(),
  axiosPost: vi.fn(),
}));

const auth = vi.hoisted(() => ({ role: "Owner" }));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => auth,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));
vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => tracerState.axiosGet(...args),
    post: (...args) => tracerState.axiosPost(...args),
  },
  readQuery: (...args) => tracerState.readQuery(...args),
  endpoints: {
    project: {
      projectObserveList: "/tracer/project/list_projects/",
      projectExperimentList: "/tracer/project/",
      get getTracesForObserveProject() {
        return tracerState.getTracesFn;
      },
    },
  },
}));

/** What the server sends once a deployment has its own Observe project. */
const LINKED = {
  enabled: true,
  captureContent: true,
  appliesFromRevision: null,
  relay: "on",
  link: "linked",
  linkError: null,
  projectId: "proj-prod",
  projectName: "Production Fleet",
};

const MOCK_PROJECTS = [
  { id: "proj-prod", name: "Production Fleet", project_type: "observe" },
];

beforeEach(() => {
  auth.role = "Owner";
  Object.assign(session, { state: "ready", code: null, message: null });
  tracerState.getTracesFn = () => "/tracer/trace/list_traces_of_session/";
  tracerState.readQuery.mockReset();
  tracerState.axiosGet.mockReset();
  tracerState.axiosPost.mockReset();
  tracerState.axiosGet.mockResolvedValue({
    data: { status: true, result: { projects: MOCK_PROJECTS } },
  });
  tracerState.readQuery.mockResolvedValue({
    data: { status: true, result: { metadata: { total_rows: 0 }, table: [] } },
  });
});

afterEach(() => {
  vi.clearAllMocks();
});

describe("Real deployment secrets, env state, and Observe traces", () => {
  it("Settings with no refs renders clean empty states and drops invented fallbacks and Mounted chip", async () => {
    const dep = detailView({
      region: undefined,
      strategy: undefined,
      healthProbe: undefined,
      canaryPct: undefined,
      env: undefined,
      revisions: detailView().revisions.map((item) => ({ ...item, env: {} })),
      secretRefs: [],
      observe: { enabled: false, captureContent: false, link: "off" },
    });
    const api = fakeApi({
      credentials: vi.fn(async () => []),
    });

    renderDeployments(<DeploymentEnvSecretsPane deployment={dep} />, { api });

    const pane = screen.getByTestId("deployment-env-pane");
    expect(screen.getByTestId("env-empty-state")).toHaveTextContent(
      "No environment variables configured.",
    );
    expect(screen.getByTestId("secrets-empty-state")).toHaveTextContent(
      "No vault secrets bound to this deployment.",
    );
    for (const invented of [
      "OMEGA_RUNTIME",
      "DEPLOY_REGION",
      "us-central1",
      "ROLLOUT_STRATEGY",
      "zero-downtime",
      "CANARY_TRAFFIC_PCT",
      "/healthz",
      "FUTUREAGI_GATEWAY_KEY",
      "OPENAI_API_KEY",
      "ANTHROPIC_API_KEY",
      "Mounted",
    ]) {
      expect(pane).not.toHaveTextContent(invented);
    }
    expect(api.credentials).not.toHaveBeenCalled();
  });

  it("Settings flags secret names missing from the vault via useSecrets and never shows Mounted", async () => {
    const dep = detailView({
      env: { LOG_LEVEL: "info" },
      secretRefs: ["OPENAI_API_KEY", "MISSING_GATEWAY_KEY", "REVOKED_KEY"],
    });
    const api = fakeApi({
      credentials: vi.fn(async () => [
        { id: "cred-1", name: "OPENAI_API_KEY", status: "active" },
        { id: "cred-2", name: "REVOKED_KEY", status: "revoked" },
      ]),
    });

    renderDeployments(<DeploymentEnvSecretsPane deployment={dep} />, { api });

    await waitFor(() => expect(api.credentials).toHaveBeenCalledTimes(1));

    expect(await screen.findByTestId("secret-in-vault-OPENAI_API_KEY")).toHaveTextContent(
      "In vault",
    );
    expect(
      await screen.findByTestId("secret-missing-MISSING_GATEWAY_KEY"),
    ).toHaveTextContent("Missing from vault");
    expect(
      await screen.findByTestId("secret-missing-REVOKED_KEY"),
    ).toHaveTextContent("Missing from vault");
    expect(screen.getByTestId("deployment-env-pane")).not.toHaveTextContent(
      "Mounted",
    );
    expect(screen.getByTestId("deployment-env-pane")).toHaveTextContent("LOG_LEVEL");
    expect(
      screen.getByText("info").closest("[data-sentry-block].ph-no-capture"),
    ).not.toBeNull();
  });

  it("Traces & Runs populates 5 real Observe runs linked via buildObserveLink filtered by deployment id", async () => {
    const dep = detailView({
      id: ID,
      name: "greeter",
      liveRevision: 4,
      observe: LINKED,
    });
    const traces = Array.from({ length: 5 }, (_, idx) => ({
      trace_id: `trace-${idx + 1}`,
      project_id: "proj-prod",
      trace_name: `POST /v1/invoke #${idx + 1}`,
      start_time: new Date(Date.now() - idx * 1000).toISOString(),
      status: "OK",
      latency: 110 + idx * 15,
      "omega.deployment.revision": String(idx + 1),
    }));
    tracerState.readQuery.mockResolvedValue({
      data: {
        status: true,
        result: { metadata: { total_rows: 5 }, table: traces },
      },
    });
    const api = fakeApi();

    renderDeployments(<DeploymentTracesPane deployment={dep} />, { api });

    await waitFor(() => expect(tracerState.readQuery).toHaveBeenCalled());
    const [url, config] = tracerState.readQuery.mock.calls[0];
    expect(url).toBe("/tracer/trace/list_traces_of_session/");
    expect(config.params.project_id).toBe("proj-prod");
    expect(JSON.parse(config.params.filters)).toEqual(
      serializeFilterListForApi(deploymentObserveFilters({ deploymentId: dep.id })),
    );

    const rows = await screen.findAllByTestId(/^trace-row-\d+$/);
    expect(rows).toHaveLength(5);

    traces.forEach((trace, idx) => {
      const link = screen.getByTestId(`trace-row-link-${idx}`);
      const expectedHref = buildObserveLink({
        projectId: "proj-prod",
        deploymentId: dep.id,
        deploymentName: dep.name,
        traceId: trace.trace_id,
        revision: String(idx + 1),
        returnTo: deploymentPath(dep.id, "runs"),
      });
      expect(link.getAttribute("href")).toBe(expectedHref);
    });
  });

  it("Traces & Runs displays Unknown (never HTTP 200) when status is null", async () => {
    const dep = detailView({
      observe: LINKED,
    });
    tracerState.readQuery.mockResolvedValue({
      data: {
        status: true,
        result: {
          metadata: { total_rows: 2 },
          table: [
            {
              trace_id: "trace-null-status",
              project_id: "proj-prod",
              trace_name: "run-without-status",
              start_time: new Date().toISOString(),
              status: null,
              latency: 95,
              "omega.deployment.revision": "2",
            },
            {
              trace_id: "trace-blank-status",
              project_id: "proj-prod",
              trace_name: "run-blank-status",
              start_time: new Date().toISOString(),
              status: "  ",
              latency: 105,
              "omega.deployment.revision": "2",
            },
          ],
        },
      },
    });

    renderDeployments(<DeploymentTracesPane deployment={dep} />, {
      api: fakeApi(),
    });

    expect(await screen.findByTestId("trace-status-0")).toHaveTextContent("Unknown");
    expect(await screen.findByTestId("trace-status-1")).toHaveTextContent("Unknown");
    expect(screen.getByTestId("deployment-traces-pane")).not.toHaveTextContent(
      "HTTP 200",
    );
  });

  it("Traces & Runs displays a dash (never rev_04 or deployment.liveRevision) when trace revision is null", async () => {
    const dep = detailView({
      liveRevision: 4,
      revision: 4,
      observe: LINKED,
    });
    tracerState.readQuery.mockResolvedValue({
      data: {
        status: true,
        result: {
          metadata: { total_rows: 1 },
          table: [
            {
              trace_id: "trace-no-rev",
              project_id: "proj-prod",
              trace_name: "agent-run",
              start_time: new Date().toISOString(),
              status: "OK",
              latency: 140,
              "omega.deployment.revision": null,
              revision: null,
            },
          ],
        },
      },
    });

    renderDeployments(<DeploymentTracesPane deployment={dep} />, {
      api: fakeApi(),
    });

    const revCell = await screen.findByTestId("trace-revision-0");
    expect(revCell).toHaveTextContent("—");
    expect(revCell).not.toHaveTextContent("rev_04");
    expect(revCell).not.toHaveTextContent("4");
    expect(screen.getByTestId("deployment-traces-pane")).not.toHaveTextContent(
      "rev_04",
    );
  });

  it("POST / invoke log lines alone produce 0 rows when Observe has no traces", async () => {
    const dep = detailView({
      liveRevision: 4,
      observe: LINKED,
      logs: [
        {
          ts: new Date().toISOString(),
          message: "POST /v1/invoke HTTP/1.1",
        },
        {
          ts: new Date().toISOString(),
          message: "invoke handler finished",
          status: 200,
          revision: "rev_04",
        },
      ],
    });
    const api = fakeApi();
    tracerState.readQuery.mockResolvedValue({
      data: { status: true, result: { metadata: { total_rows: 0 }, table: [] } },
    });

    renderDeployments(<DeploymentTracesPane deployment={dep} />, { api });

    await waitFor(() => expect(tracerState.readQuery).toHaveBeenCalledTimes(1));
    expect(await screen.findByTestId("traces-empty-state")).toBeInTheDocument();
    expect(screen.queryAllByTestId(/^trace-row-\d+$/)).toHaveLength(0);
    expect(screen.getByTestId("deployment-traces-pane")).not.toHaveTextContent(
      "HTTP 200",
    );
    expect(screen.getByTestId("deployment-traces-pane")).not.toHaveTextContent(
      "rev_04",
    );
  });

  it("does not say that there are no traces when nobody could read them, and reads them again on request", async () => {
    tracerState.readQuery.mockRejectedValue(new Error("Observe is away."));
    renderDeployments(
      <DeploymentTracesPane deployment={detailView({ observe: LINKED })} />,
      { api: fakeApi() },
    );
    expect(await screen.findByTestId("traces-error-alert")).toHaveTextContent(
      "Observe is away.",
    );
    expect(screen.getByTestId("traces-unknown-state")).toHaveTextContent(
      "The traces of this agent could not be read.",
    );
    expect(screen.queryByTestId("traces-empty-state")).toBeNull();

    tracerState.readQuery.mockResolvedValue({
      data: { status: true, result: { metadata: { total_rows: 0 }, table: [] } },
    });
    await userEvent.click(screen.getByTestId("traces-retry"));
    expect(await screen.findByTestId("traces-empty-state")).toBeInTheDocument();
    expect(screen.queryByTestId("traces-error-alert")).toBeNull();
    expect(screen.queryByTestId("traces-unknown-state")).toBeNull();
  });

  it("Traces & Runs degrades gracefully without crashing when Observe trace endpoint is unavailable", async () => {
    const dep = detailView({
      observe: LINKED,
    });
    tracerState.getTracesFn = undefined;

    renderDeployments(<DeploymentTracesPane deployment={dep} />, {
      api: fakeApi(),
    });

    expect(
      await screen.findByTestId("traces-unsupported-state"),
    ).toBeInTheDocument();
    expect(tracerState.readQuery).not.toHaveBeenCalled();

    tracerState.getTracesFn = () => "/tracer/trace/list_traces_of_session/";
    tracerState.readQuery.mockRejectedValueOnce({ statusCode: 404 });

    renderDeployments(<DeploymentTracesPane deployment={dep} />, {
      api: fakeApi(),
    });

    await waitFor(() => expect(tracerState.readQuery).toHaveBeenCalledTimes(1));
    expect(screen.getAllByTestId("traces-unsupported-state").length).toBeGreaterThanOrEqual(
      1,
    );
  });

  it("Header and Overview omit invented region, /healthz, and zero-downtime fallbacks when absent", async () => {
    const dep = detailView({
      region: undefined,
      strategy: undefined,
      healthProbe: undefined,
      liveRevision: 2,
      revision: 2,
    });
    const api = fakeApi({
      get: vi.fn(async () => dep),
    });

    renderDeployments(<DeploymentDetailPage />, {
      api,
      route: `/dashboard/deployments/${ID}`,
    });

    const page = await screen.findByTestId("omega-tab-deployment-detail");
    const grid = await within(page).findByTestId("deployment-metrics-grid");
    expect(page).not.toHaveTextContent("us-central1");
    expect(grid).not.toHaveTextContent("/healthz");
    expect(grid).not.toHaveTextContent("zero-downtime");

    renderDeployments(<DeploymentOverview deployment={dep} />);
    expect(screen.getAllByTestId("deployment-metrics-grid")[1]).not.toHaveTextContent(
      "/healthz",
    );
  });
});
