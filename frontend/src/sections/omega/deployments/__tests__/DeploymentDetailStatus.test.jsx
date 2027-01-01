import React from "react";
import PropTypes from "prop-types";
import { act, fireEvent, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { OmegaError } from "src/sections/omega/shared/omegaStates";

import DeploymentDetailPage from "../DeploymentDetailPage";
import { TestAgentPanel } from "../detail/TestAgent";
import { useTestRun } from "../detail/useTestRun";
import {
  MISSING_ENDPOINT_URL_COPY,
  deriveDeploymentStatus,
  formatReplicaSummary,
  normalizeReplicaCounts,
  resolveEndpointUrl,
} from "../lib/deploymentStatus";
import {
  ID,
  detailView,
  fakeApi,
  renderDeployments,
  revisionView,
} from "./helpers";
import { session, workspace } from "./session-mock";

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const at = () => `/dashboard/deployments/${ID}`;

function TestPanel({ deployment }) {
  const run = useTestRun(deployment.id, deployment.test);
  return <TestAgentPanel deployment={deployment} run={run} />;
}

TestPanel.propTypes = { deployment: PropTypes.object.isRequired };

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("deploymentStatus helpers (C0955)", () => {
  it("derives Unknown when status is absent and never fabricates *.agents.futureagi.com", () => {
    const info = deriveDeploymentStatus({
      id: ID,
      name: "triage-bot",
      status: undefined,
      url: null,
    });
    expect(info.label).toBe("Unknown");
    expect(info.role).toBe("neutral");
    expect(info.muiColor).toBe("default");
    expect(info.endpointUrl).toBe("");
    expect(info.canTest).toBe(false);
    expect(resolveEndpointUrl({ name: "triage-bot", url: null })).toBe("");
    expect(formatReplicaSummary(normalizeReplicaCounts({}))).toBe(
      "Replicas unknown",
    );
  });

  it("shows Healthy ONLY from a real health probe and never when scaled to 0 ready replicas", () => {
    const noProbe = deriveDeploymentStatus({
      status: "live",
      url: "https://example.com/dep",
      replicas: 2,
      readyReplicas: 2,
      health: null,
    });
    expect(noProbe.label).toBe("Live · Health unknown");
    expect(noProbe.label).not.toMatch(/Healthy/i);
    expect(noProbe.role).toBe("info");

    const okProbe = deriveDeploymentStatus(
      {
        status: "live",
        url: "https://example.com/dep",
        replicas: 2,
        readyReplicas: 2,
      },
      { health: { status: "ok", httpStatus: 200 } },
    );
    expect(okProbe.label).toBe("Live · Healthy");
    expect(okProbe.role).toBe("success");
    expect(okProbe.muiColor).toBe("success");
    expect(okProbe.canTest).toBe(true);

    const zeroReady = deriveDeploymentStatus(
      {
        status: "live",
        url: "https://example.com/dep",
        replicas: 2,
        readyReplicas: 0,
      },
      { health: { status: "ok", httpStatus: 200 } },
    );
    expect(zeroReady.label).toBe("Live · 0/2 ready");
    expect(zeroReady.label).not.toMatch(/Healthy/i);
    expect(zeroReady.role).toBe("warning");
    expect(zeroReady.canTest).toBe(false);

    const scaledToZero = deriveDeploymentStatus(
      {
        status: "live",
        url: "https://example.com/dep",
        replicas: 0,
        readyReplicas: 0,
      },
      { health: { status: "ok", httpStatus: 200 } },
    );
    expect(scaledToZero.label).toBe("Live · 0/0 ready");
    expect(scaledToZero.label).not.toMatch(/Healthy/i);
    expect(scaledToZero.role).toBe("neutral");
  });

  it("surfaces failing and degraded health probes on live revisions semantically", () => {
    const unhealthy = deriveDeploymentStatus(
      {
        status: "live",
        url: "https://example.com/dep",
        replicas: 2,
        readyReplicas: 2,
      },
      { health: { status: "unavailable", httpStatus: 503 } },
    );
    expect(unhealthy.label).toBe("Live · Unhealthy");
    expect(unhealthy.role).toBe("danger");
    expect(unhealthy.muiColor).toBe("error");

    const degraded = deriveDeploymentStatus({
      status: "live",
      url: "https://example.com/dep",
      health: { status: "degraded" },
    });
    expect(degraded.label).toBe("Live · Degraded");
    expect(degraded.role).toBe("warning");
    expect(degraded.muiColor).toBe("warning");
  });
});

describe("DeploymentDetailPage honest status, URL & Active chip (C0955)", () => {
  it("shows Unknown status, missing URL copy, no fabricated hostname, and disables Copy & Test when status and url are absent", async () => {
    const dep = detailView({
      name: "qa-ghost-agent",
      test: { available: true, needsToken: false },
      status: undefined,
      liveRevision: null,
      revisions: [],
      revision: 1,
      url: null,
      health: null,
      replicas: undefined,
      readyReplicas: undefined,
    });
    const api = fakeApi({
      get: vi.fn(async () => dep),
      health: vi.fn(async () => ({ health: null })),
      invokeEndpoint: vi.fn(),
    });

    renderDeployments(<DeploymentDetailPage />, { api, route: at() });

    const chip = await screen.findByTestId("deployment-live-status");
    expect(chip).toHaveTextContent("Unknown");
    expect(chip).not.toHaveTextContent(/Live|Healthy/i);
    expect(chip).toHaveAttribute("data-status-role", "neutral");

    expect(screen.getByTestId("deployment-replicas")).toHaveTextContent(
      "Replicas unknown",
    );
    expect(screen.getByTestId("deployment-endpoint-url")).toHaveTextContent(
      MISSING_ENDPOINT_URL_COPY,
    );
    expect(document.body.textContent).not.toContain("agents.futureagi.com");

    expect(screen.getByTestId("deployment-copy-url")).toBeDisabled();
    expect(screen.getByTestId("deployment-test-endpoint-btn")).toBeDisabled();
    expect(screen.getByTestId("deployment-invoke-submit")).toBeDisabled();
  });

  it("shows Building with null URL: missing-URL copy, and Copy/Test disabled", async () => {
    const dep = detailView({
      name: "building-agent",
      test: { available: true, needsToken: false },
      status: "building",
      liveRevision: null,
      revision: 1,
      revisions: [revisionView(1, { status: "building", liveAt: undefined })],
      url: null,
      health: null,
    });
    const api = fakeApi({
      get: vi.fn(async () => dep),
      health: vi.fn(async () => ({ health: null })),
    });

    renderDeployments(<DeploymentDetailPage />, { api, route: at() });

    const chip = await screen.findByTestId("deployment-live-status");
    expect(chip).toHaveTextContent("Building");
    expect(chip).toHaveAttribute("data-status-role", "info");
    expect(screen.getByTestId("deployment-endpoint-url")).toHaveTextContent(
      MISSING_ENDPOINT_URL_COPY,
    );
    expect(screen.getByTestId("deployment-copy-url")).toBeDisabled();
    expect(screen.getByTestId("deployment-test-endpoint-btn")).toBeDisabled();
  });

  it("shows Live · Healthy with success chip ONLY when a real health probe confirms ok/healthy", async () => {
    const dep = detailView({
      name: "healthy-agent",
      test: { available: true, needsToken: false },
      status: "live",
      url: "https://dep.example.com",
      replicas: 2,
      readyReplicas: 2,
      health: { status: "ok", httpStatus: 200 },
    });
    const api = fakeApi({
      get: vi.fn(async () => dep),
      health: vi.fn(async () => ({
        health: { status: "ok", httpStatus: 200 },
        liveRevision: 2,
      })),
    });

    renderDeployments(<DeploymentDetailPage />, { api, route: at() });

    const chip = await screen.findByTestId("deployment-live-status");
    expect(chip).toHaveTextContent("Live · Healthy");
    expect(chip).toHaveAttribute("data-status-role", "success");
    expect(screen.getByTestId("deployment-replicas")).toHaveTextContent(
      "2/2 ready",
    );
    expect(screen.getByTestId("deployment-endpoint-url")).toHaveTextContent(
      "https://dep.example.com",
    );
    expect(screen.getByTestId("deployment-copy-url")).toBeEnabled();
    expect(screen.getByTestId("deployment-test-endpoint-btn")).toBeEnabled();
  });

  it("colors the header danger for a live revision with a failing health probe", async () => {
    const dep = detailView({
      name: "failing-probe-agent",
      test: { available: true, needsToken: false },
      status: "live",
      url: "https://dep.example.com",
      replicas: 2,
      readyReplicas: 2,
      health: { status: "unavailable", httpStatus: 503 },
    });
    const api = fakeApi({
      get: vi.fn(async () => dep),
      health: vi.fn(async () => ({
        health: { status: "unavailable", httpStatus: 503 },
        liveRevision: 2,
      })),
    });

    renderDeployments(<DeploymentDetailPage />, { api, route: at() });

    const chip = await screen.findByTestId("deployment-live-status");
    expect(chip).toHaveTextContent("Live · Unhealthy");
    expect(chip).not.toHaveTextContent(/Healthy$/);
    expect(chip).toHaveAttribute("data-status-role", "danger");
  });

  it("cannot run a test of a deployment with nothing live", async () => {
    const invokeEndpoint = vi.fn();
    renderDeployments(
      <TestPanel
        deployment={detailView({
          name: "no-url-agent",
          status: "failed",
          liveRevision: null,
          url: null,
          health: null,
          test: { available: true, needsToken: false },
        })}
      />,
      { api: fakeApi({ invokeEndpoint }) },
    );

    const submit = screen.getByTestId("deployment-invoke-submit");
    expect(submit).toBeDisabled();
    fireEvent.submit(screen.getByTestId("deployment-test-form"));
    expect(invokeEndpoint).not.toHaveBeenCalled();
  });

  it("shows the expired sign-in banner with Reload page when refresh fails on an open deployment", async () => {
    let expired = false;
    const dep = detailView({ status: "live", liveRevision: 2 });
    const api = fakeApi({
      get: vi.fn(async () => {
        if (expired) {
          throw new OmegaError({
            state: "unavailable",
            status: null,
            code: "network_error",
            signInExpired: true,
          });
        }
        return dep;
      }),
    });
    const { queryClient } = renderDeployments(<DeploymentDetailPage />, {
      api,
      route: at(),
    });
    expect(
      await screen.findByTestId("deployment-live-status"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("deployment-detail-sign-in-expired"),
    ).toBeNull();

    expired = true;
    await act(async () => {
      await queryClient.refetchQueries();
    });

    const banner = await screen.findByTestId(
      "deployment-detail-sign-in-expired",
    );
    expect(banner).toHaveTextContent("Your sign-in to this site has expired");
    expect(banner).toHaveTextContent("Reload the page to sign in again");
    expect(
      within(banner).getByRole("button", { name: "Reload page" }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("deployment-live-status")).toBeInTheDocument();
  });
});
