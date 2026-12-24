import React from "react";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { deploymentCreateRequest } from "../../code/deploymentRequests";
import {
  DeploymentEnvSecretsPane,
  DeploymentTracesPane,
} from "../detail/DeploymentLiveWorkspace";
import DeploymentOverview from "../detail/DeploymentOverview";
import {
  DEFAULT_SCALING,
  DEFAULT_TRACING,
  capacityRateSummary,
  formatSampleRate,
  scalingProblems,
  normalizeScaling,
  tracingProblems,
} from "../lib/scalingTracing";
import { settingsProblems } from "../lib/settingsForm";
import SettingsStep from "../new/SettingsStep";
import { DeployReview } from "../new/DeployStep";
import { detailView, fakeApi, renderDeployments } from "./helpers";
import { session, workspace } from "./session-mock";

const axiosMocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => axiosMocks.get(...args),
    post: (...args) => axiosMocks.post(...args),
  },
  endpoints: {
    project: {
      projectObserveList: "/tracer/project/list_projects/",
      projectExperimentList: "/tracer/project/",
    },
  },
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const MOCK_PROJECTS = [
  { id: "proj-prod", name: "Production Fleet", project_type: "observe" },
  { id: "proj-stg", name: "Staging", project_type: "observe" },
];

beforeEach(() => {
  axiosMocks.get.mockReset();
  axiosMocks.post.mockReset();
  axiosMocks.get.mockResolvedValue({
    data: { status: true, result: { projects: MOCK_PROJECTS } },
  });
  axiosMocks.post.mockImplementation(async (_url, body) => ({
    data: {
      status: true,
      result: {
        id: "proj-new-123",
        project_id: "proj-new-123",
        name: body.name,
        project_type: body.project_type || "observe",
        description: body.description || "",
      },
    },
  }));
});

afterEach(() => {
  vi.clearAllMocks();
});

function SettingsStepHarness() {
  const [value, setValue] = React.useState({
    name: "support-triage",
    rows: [],
    secretRefs: [],
    studio: true,
    scaling: { ...DEFAULT_SCALING },
    tracing: { ...DEFAULT_TRACING },
  });
  const checks = settingsProblems(value);
  return (
    <div data-testid="wizard-settings-under-test">
      <SettingsStep
        value={value}
        checks={checks}
        nameLocked={false}
        existing={null}
        onChange={setValue}
      />
    </div>
  );
}

describe("Scaling & Concurrency + Observe Tracing model", () => {
  it("computes capacity & rate summary and validates bounds", () => {
    expect(capacityRateSummary(DEFAULT_SCALING)).toBe(
      "0–5 replicas · $0.048/vCPU-h + $0.015/GiB-h active ($0 idle) · 1M edge reqs/mo free, then $0.40/1M",
    );
    expect(
      capacityRateSummary({
        minReplicas: 1,
        maxReplicas: 20,
        concurrencyPerReplica: 15,
        idleScaleToZeroSeconds: 300,
      }),
    ).toContain("1–20 replicas");
    expect(formatSampleRate(1)).toBe("100%");
    expect(formatSampleRate(0.1)).toBe("10%");
    expect(formatSampleRate(0.01)).toBe("1%");
    expect(formatSampleRate("errors_only")).toBe("Errors only");

    expect(
      scalingProblems({ ...DEFAULT_SCALING, maxReplicas: 30 }, { planCap: 25 })
        .maxReplicas,
    ).toMatch(/plan cap/i);
    expect(
      tracingProblems({ enabled: true, projectId: "", projectName: "" })
        .projectId,
    ).toMatch(/Select or create/i);
    expect(tracingProblems({ enabled: false, projectId: "" })).toEqual({});
  });

  it("serializes scaling as scale and tracing as observe in deploymentCreateRequest (ShowAsCode)", () => {
    const req = deploymentCreateRequest(
      {
        bundle: {
          sha256: "a".repeat(64),
          contentSha256: "b".repeat(64),
          size: 120,
          archive: new Uint8Array([1, 2, 3]),
        },
        settings: {
          name: "triage-bot",
          rows: [],
          secretRefs: [],
          studio: true,
          scaling: {
            minReplicas: 1,
            maxReplicas: 10,
            concurrencyPerReplica: 20,
            idleScaleToZeroSeconds: 300,
          },
          tracing: {
            enabled: true,
            projectId: "proj-prod",
            projectName: "Production Fleet",
            sampleRate: 0.01,
          },
        },
        checks: { ok: true, env: {} },
      },
      { canManage: true },
    );
    expect(req.json.scale).toEqual({ min: 1, max: 10 });
    expect(req.json.scaling).toBeUndefined();
    expect(req.json.tracing).toBeUndefined();
    expect(req.json.observe).toEqual({ enabled: true, captureContent: true });
    expect(req.json.env).toEqual({});
  });
});

describe("Create Wizard Step 2 — Scaling & Observe Tracing", () => {
  it("switches between scale to zero and always on, without prices or invented numbers", async () => {
    renderDeployments(<SettingsStepHarness />);

    const card = screen.getByTestId("scaling-controls-section");
    expect(card).toHaveTextContent("Scales to zero");
    expect(card).toHaveTextContent("The next call starts it again");
    expect(screen.queryByTestId("scaling-concurrency")).toBeNull();
    expect(screen.queryByTestId("scaling-idle-seconds")).toBeNull();

    await userEvent.click(screen.getByTestId("scaling-mode-warm"));
    expect(screen.getByTestId("scaling-mode-badge")).toHaveTextContent(
      "Always on",
    );
    expect(screen.getByTestId("scaling-min-replicas")).toHaveValue(1);

    expect(
      screen.getByTestId("wizard-settings-under-test"),
    ).not.toHaveTextContent(/\$|\/mo|LangSmith|Mastra|per replica|\d+ ?s\b/);
  });

  it("offers tracing without a project or a rate: where traces go, and what they hold", async () => {
    renderDeployments(<SettingsStepHarness />);

    const field = screen.getByTestId("tracing-field");
    expect(field).toHaveTextContent("deploy/support-triage");
    expect(screen.getByTestId("tracing-enable-switch")).not.toBeChecked();
    expect(screen.queryByTestId("tracing-content-checkbox")).toBeNull();

    await userEvent.click(screen.getByTestId("tracing-enable-switch"));
    const content = screen.getByTestId("tracing-content-checkbox");
    expect(content).toBeChecked();
    await userEvent.click(content);
    expect(content).not.toBeChecked();

    expect(screen.queryByTestId("tracing-project-select")).toBeNull();
    expect(screen.queryByTestId("tracing-sample-10%")).toBeNull();
    expect(axiosMocks.get).not.toHaveBeenCalledWith(
      "/tracer/project/list_projects/",
      expect.anything(),
    );
  });

  it("summarizes scaling and tracing in DeployReview", () => {
    renderDeployments(
      <DeployReview
        bundle={{
          manifest: { name: "triage" },
          files: ["a.py"],
          size: 1024,
          sha256: "a".repeat(64),
        }}
        settings={{
          name: "triage",
          secretRefs: [],
          studio: true,
          scaling: {
            minReplicas: 0,
            maxReplicas: 8,
            concurrencyPerReplica: 10,
            idleScaleToZeroSeconds: 300,
          },
          tracing: {
            enabled: true,
            projectId: "proj-prod",
            projectName: "Production Fleet",
            sampleRate: 0.1,
          },
        }}
        checks={{ env: {}, keepEnv: [] }}
      />,
    );
    const review = screen.getByTestId("deploy-review");
    expect(review).toHaveTextContent("0–8 replicas");
    expect(review).toHaveTextContent("scales to zero");
    // The traces go to the deployment's own project, whatever was stored.
    expect(review).toHaveTextContent(
      "On → deploy/triage · with inputs and outputs",
    );
    expect(review).not.toHaveTextContent(/\$|Production Fleet|Sample/);
  });
});

describe("Deployment Detail — Traces & Runs + Overview + Settings", () => {
  it("shows Start tracing enablement card when tracing is OFF and calls updateTracing", async () => {
    const dep = detailView({
      tracing: { enabled: false, projectId: "", projectName: "", sampleRate: 1 },
    });
    const api = fakeApi({
      updateTracing: vi.fn(async (_id, payload) => ({
        ...dep,
        tracing: payload,
      })),
    });

    renderDeployments(<DeploymentTracesPane deployment={dep} />, { api });

    expect(
      screen.getByText("Tracing is off for this deployment"),
    ).toBeInTheDocument();

    // Auto-selects first Observe project once loaded
    await waitFor(() =>
      expect(screen.getByTestId("tracing-project-select")).toHaveValue(
        "proj-prod",
      ),
    );
    await userEvent.click(screen.getByTestId("tracing-sample-10%"));
    await userEvent.click(screen.getByTestId("start-tracing-btn"));

    await waitFor(() =>
      expect(api.updateTracing).toHaveBeenCalledWith(dep.id, {
        enabled: true,
        projectId: "proj-prod",
        projectName: "Production Fleet",
        sampleRate: 0.1,
      }),
    );
  });

  it("shows active Tracing status bar with Open in Observe link and Pause tracing when ON", async () => {
    const dep = detailView({
      tracing: {
        enabled: true,
        projectId: "proj-prod",
        projectName: "Production Fleet",
        sampleRate: 0.01,
      },
      logs: [
        {
          ts: new Date().toISOString(),
          status: 200,
          revision: "rev_04",
          latency_ms: 142,
          message: "POST /v1/invoke 200 OK",
        },
      ],
    });
    const api = fakeApi({
      logsList: vi.fn(async () => dep.logs),
      updateTracing: vi.fn(async (_id, payload) => ({
        ...dep,
        tracing: payload,
      })),
    });

    renderDeployments(<DeploymentTracesPane deployment={dep} />, { api });

    expect(screen.getByTestId("tracing-active-pill")).toHaveTextContent(
      "Tracing active → Production Fleet",
    );
    expect(screen.getByTestId("tracing-sample-pill")).toHaveTextContent(
      "Sample: 1%",
    );
    const observeLink = screen.getByTestId("open-in-observe-link");
    expect(observeLink.getAttribute("href")).toContain(
      "/dashboard/observe/proj-prod/llm-tracing",
    );

    await userEvent.click(screen.getByTestId("pause-tracing-btn"));
    await waitFor(() =>
      expect(api.updateTracing).toHaveBeenCalledWith(
        dep.id,
        expect.objectContaining({ enabled: false }),
      ),
    );
  });

  it("renders Scaling and Tracing cards in Settings tab and saves keyed scale bounds", async () => {
    const dep = detailView({
      scale: { min: 0, max: 5, generation: 1 },
      tracing: {
        enabled: true,
        projectId: "proj-prod",
        projectName: "Production Fleet",
        sampleRate: 1,
      },
    });
    const api = fakeApi({
      updateScaling: vi.fn(async (_id, payload) => ({
        ...dep,
        scale: {
          min: payload.min,
          max: payload.max,
          generation: payload.expectedGeneration + 1,
        },
      })),
      updateTracing: vi.fn(async (_id, payload) => ({
        ...dep,
        tracing: payload,
      })),
    });

    renderDeployments(
      <DeploymentEnvSecretsPane deployment={dep} plan="business" />,
      { api },
    );

    expect(screen.getByTestId("settings-scaling-card")).toBeInTheDocument();
    expect(screen.getByTestId("settings-tracing-card")).toBeInTheDocument();
    // Auto-injected OTLP env vars shown in Environment Variables card
    expect(screen.getAllByText("FI_TRACING_ENABLED").length).toBeGreaterThanOrEqual(1);
    expect(screen.queryByTestId("scaling-concurrency")).toBeNull();
    expect(screen.queryByTestId("scaling-idle-seconds")).toBeNull();

    // Business tier allows up to 50 replicas: edit maxReplicas -> 12 and save
    fireEvent.change(screen.getByTestId("scaling-max-replicas"), {
      target: { value: "12" },
    });
    await userEvent.click(screen.getByTestId("scaling-save-btn"));
    await waitFor(() =>
      expect(api.updateScaling).toHaveBeenCalledWith(
        dep.id,
        { min: 0, max: 12, expectedGeneration: 1 },
        { idempotencyKey: expect.stringMatching(/^fa-dep-scaling-/) },
      ),
    );
  });

  it("reads EE's scale {min, max, generation} in Settings and saves with that generation", async () => {
    expect(normalizeScaling({ min: 2, max: 7, generation: 3 })).toMatchObject({
      minReplicas: 2,
      maxReplicas: 7,
      generation: 3,
    });
    // The FA form shape still wins when both are present.
    expect(
      normalizeScaling({ minReplicas: 1, maxReplicas: 4, min: 2, max: 7 }),
    ).toMatchObject({ minReplicas: 1, maxReplicas: 4 });

    const { scaling: _omit, ...base } = detailView({});
    const dep = { ...base, scale: { min: 2, max: 7, generation: 3 } };
    const api = fakeApi({
      updateScaling: vi.fn(async () => dep),
      updateTracing: vi.fn(async () => dep),
    });

    renderDeployments(<DeploymentEnvSecretsPane deployment={dep} />, { api });

    expect(screen.getByTestId("scaling-min-replicas")).toHaveValue(2);
    expect(screen.getByTestId("scaling-max-replicas")).toHaveValue(7);
    // EE's scaling route takes {min, max, expectedGeneration} only, so the
    // Settings card does not offer per-replica inputs it would drop.
    expect(screen.queryByTestId("scaling-concurrency")).toBeNull();

    fireEvent.change(screen.getByTestId("scaling-max-replicas"), {
      target: { value: "6" },
    });
    await userEvent.click(screen.getByTestId("scaling-save-btn"));
    await waitFor(() =>
      expect(api.updateScaling).toHaveBeenCalledWith(
        dep.id,
        { min: 2, max: 6, expectedGeneration: 3 },
        { idempotencyKey: expect.stringMatching(/^fa-dep-scaling-/) },
      ),
    );
  });

  it("shows only the scaling limits the server holds on the Overview tab", () => {
    const dep = detailView({
      scale: { min: 0, max: 10, generation: 3 },
      scaling: {
        minReplicas: 0,
        maxReplicas: 10,
        concurrencyPerReplica: 15,
        idleScaleToZeroSeconds: 300,
      },
      tracing: {
        enabled: true,
        projectId: "proj-prod",
        projectName: "Production Fleet",
        sampleRate: 0.1,
      },
    });
    const { unmount } = renderDeployments(
      <DeploymentOverview deployment={dep} />,
    );
    const card = screen.getByTestId("deployment-overview-scaling-card");
    expect(card).toHaveTextContent("0 to 10 replicas.");
    // Calls per replica, idle time and sampling rate are not in the server's
    // answer, so no page may show them as facts.
    expect(document.body).not.toHaveTextContent(/150|10%|idle/i);
    unmount();

    // A server without scaling sends no limits: no card, no invented default.
    renderDeployments(<DeploymentOverview deployment={detailView()} />);
    expect(screen.queryByTestId("deployment-overview-scaling-card")).toBeNull();
  });
});
