import React from "react";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared/omegaClient";
import { OmegaError } from "src/sections/omega/shared/omegaStates";

import { createSandboxesApi, sandboxRoutes } from "../api/sandboxesApi";
import { SandboxesApiProvider } from "../api/SandboxesApiContext";
import SandboxInstrumentStrip from "../components/SandboxInstrumentStrip";
import AuthProxyPanel from "../detail/AuthProxyPanel";
import CodeInterpreterPanel from "../detail/CodeInterpreterPanel";
import LiveResizePanel from "../detail/LiveResizePanel";
import ImageRegistryView from "../images/ImageRegistryView";
import { SANDBOX_TABS } from "../lib/links";
import {
  CAPS_V2,
  PROVIDER,
  fakeApi,
  renderSandboxes,
  sandboxView,
} from "./helpers";
import { session } from "./session-mock";

const viewerState = {
  orgRole: "Owner",
  authRole: null,
  workspaceRole: "Owner",
};

vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({
    authenticated: true,
    user: { id: "user-1", organization_role: viewerState.orgRole },
    role: viewerState.authRole,
  }),
  useSafeAuthContext: () => ({
    authenticated: true,
    user: { id: "user-1", organization_role: viewerState.orgRole },
    role: viewerState.authRole,
  }),
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws-a",
    currentWorkspaceDisplayName: "Acme Labs",
    currentWorkspaceName: "acme-labs",
    currentWorkspaceRole: viewerState.workspaceRole,
  }),
}));

vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { default: SandboxesListPage } = await import("../SandboxesListPage");
const { default: SandboxDetailPage } = await import("../SandboxDetailPage");
const { default: SandboxSettingsPage } = await import(
  "../settings/SandboxSettingsPage"
);

const SCHEMA = "omega-workspace-sandboxes/v1";

function sseResponse(events, status = 200) {
  const payload = events
    .map(({ event, data }) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`)
    .join("");
  const encoder = new TextEncoder();
  const stream = new ReadableStream({
    start(controller) {
      controller.enqueue(encoder.encode(payload));
      controller.close();
    },
  });
  return new Response(stream, {
    status,
    headers: { "content-type": "text/event-stream" },
  });
}

function jsonResponse(status, body) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function createWiredApi(fetchImpl) {
  const client = createOmegaClient({
    basePath: "/omega/api",
    fetchImpl,
    mintAssertion: async () => ({
      token: "omega_delegate_test.a.b",
      expiresAt: Date.now() + 45_000,
    }),
    sleep: vi.fn(async () => {}),
  });
  return createSandboxesApi({
    omegaJson: client.omegaJson,
    omegaFetch: client.omegaFetch,
  });
}

beforeEach(() => {
  Object.assign(session, {
    state: "ready",
    code: null,
    title: null,
    message: null,
    retryAfter: null,
  });
  Object.assign(viewerState, {
    orgRole: "Owner",
    authRole: null,
    workspaceRole: "Owner",
  });
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText: vi.fn(async () => undefined) },
  });
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("OME-1384: Honest Sandboxes KPI strip (no fabricated totals, cold start, or microVM claims)", () => {
  it("hides the KPI strip completely on an empty sandbox list", async () => {
    const api = fakeApi({
      list: vi.fn(async () => ({
        sandboxes: [],
        caps: CAPS_V2,
        provider: PROVIDER,
      })),
    });

    renderSandboxes(<SandboxesListPage />, { api });
    await screen.findByTestId("sandboxes-empty");
    expect(screen.queryByTestId("sandbox-instrument-strip")).toBeNull();
  });

  it("never claims '< 1s' or 'microVM', excludes failed sandboxes from Stopped, uses provider.isolationStatement, omits missing cold-start, and ignores GPU substrings in image names", () => {
    const sandboxes = [
      {
        id: "sbx_active_no_limits",
        state: "active",
        image: "nvidia/cuda-a10g-runtime:12.4",
        profile: "a10g-preview",
      },
      {
        id: "sbx_paused",
        state: "active",
        pausedAt: "2026-12-10T10:00:00Z",
        limits: { cpus: 8, memoryMb: 16384, gpu: "A10G" },
      },
      {
        id: "sbx_failed",
        state: "failed",
        limits: { cpus: 4, memoryMb: 8192 },
      },
      {
        id: "sbx_destroyed",
        state: "destroyed",
        limits: { cpus: 16, memoryMb: 32768, gpu: "H100" },
      },
    ];

    render(
      <SandboxInstrumentStrip
        sandboxes={sandboxes}
        provider={PROVIDER}
        caps={CAPS_V2}
      />,
    );

    const strip = screen.getByTestId("sandbox-instrument-strip");
    expect(strip.textContent).not.toMatch(/<\s*1s/i);
    expect(strip.textContent).not.toMatch(/microVM/i);
    expect(strip.textContent).not.toMatch(/Sub-second snapshot boot/i);

    // Running excludes paused, failed & destroyed (1 active); Stopped excludes failed & destroyed (1 paused).
    expect(screen.getByTestId("sandbox-kpi-running")).toHaveTextContent("1");
    expect(screen.getByTestId("sandbox-kpi-running")).toHaveTextContent(
      PROVIDER.isolationStatement,
    );
    expect(screen.getByTestId("sandbox-kpi-stopped")).toHaveTextContent("1");

    // No explicit limits on the running sandbox -> honest em-dash (never invented 1 vCPU / 2 GiB).
    expect(screen.getByTestId("sandbox-kpi-compute")).toHaveTextContent("—");
    expect(screen.getByTestId("sandbox-kpi-compute")).toHaveTextContent(
      "Limits not reported",
    );
    expect(screen.getByTestId("sandbox-kpi-compute").textContent).not.toMatch(
      /GPU/i,
    );

    // Cold-start card is omitted when startup telemetry is not reported.
    expect(screen.queryByTestId("sandbox-kpi-cold-start")).toBeNull();
  });

  it("marks mixed known/unknown running limits as partial, prefers limits.gpu, and displays measured cold start with its observed time window", () => {
    const recentIso = new Date(Date.now() - 10 * 60 * 1000).toISOString();
    const sandboxes = [
      {
        id: "sbx_1",
        state: "active",
        createdAt: recentIso,
        limits: { cpus: 2, memoryMb: 4096, gpu: 2 },
        gpu: "A10G",
        startupMs: 800,
      },
      {
        id: "sbx_2",
        state: "active",
        createdAt: recentIso,
        // Missing CPU/RAM limits on purpose to verify partial coverage is never presented as complete total
        startupMs: 1600,
      },
    ];

    render(
      <SandboxInstrumentStrip
        sandboxes={sandboxes}
        provider={PROVIDER}
        caps={CAPS_V2}
      />,
    );

    expect(screen.getByTestId("sandbox-kpi-compute")).toHaveTextContent(
      "2+ vCPU · 4+ GiB · 2× GPU",
    );
    expect(screen.getByTestId("sandbox-kpi-compute")).toHaveTextContent(
      "Partial (1/2 reported)",
    );
    expect(screen.getByTestId("sandbox-kpi-cold-start")).toHaveTextContent(
      "1.2 s",
    );
    expect(screen.getByTestId("sandbox-kpi-cold-start")).toHaveTextContent(
      "Last 1h · 2 sandboxes",
    );
  });
});

describe("OME-1385: Omit null/undefined/unchanged gpu on resize and update", () => {
  it("strips gpu: null / undefined / empty in sandboxesApi.resize and sandboxesApi.update", async () => {
    const bodies = [];
    const fetchImpl = vi.fn(async (_url, init) => {
      bodies.push(JSON.parse(init.body));
      return jsonResponse(200, { sandbox: sandboxView() });
    });
    const api = createWiredApi(fetchImpl);

    await api.resize("sbx_1", { cpu: 4, memoryMb: 8192, gpu: null });
    await api.resize("sbx_1", { cpu: 2, memoryMb: 4096, gpu: "none" });
    await api.resize("sbx_1", { cpu: 2, memoryMb: 4096, gpu: "A10G" });
    await api.update("sbx_1", { name: "renamed", gpu: null });

    expect(bodies[0]).toEqual({ cpu: 4, memoryMb: 8192 });
    expect("gpu" in bodies[0]).toBe(false);
    expect(bodies[1]).toEqual({ cpu: 2, memoryMb: 4096 });
    expect("gpu" in bodies[1]).toBe(false);
    expect(bodies[2]).toEqual({ cpu: 2, memoryMb: 4096, gpu: "A10G" });
    expect(bodies[3]).toEqual({ name: "renamed" });
    expect("gpu" in bodies[3]).toBe(false);
  });

  it("LiveResizePanel omits gpu when unchanged or CPU-only, and sends gpu only when explicitly changed to a GPU tier", async () => {
    const resize = vi.fn().mockResolvedValue({
      sandbox: { limits: { cpus: 4, memoryMb: 4096 }, gpu: null },
    });
    const cpuSandbox = {
      id: "sbx_cpu_only",
      name: "cpu-box",
      state: "active",
      limits: { cpus: 2, memoryMb: 4096 },
    };

    render(
      <SandboxesApiProvider api={{ resize }}>
        <LiveResizePanel sandbox={cpuSandbox} />
      </SandboxesApiProvider>,
    );

    // CLI preview must not show `--gpu none`
    expect(screen.queryByText(/--gpu none/i)).toBeNull();

    fireEvent.mouseDown(screen.getByLabelText("Memory"));
    fireEvent.click(screen.getByRole("option", { name: "8 GiB" }));
    fireEvent.click(screen.getByTestId("resize-apply-button"));
    await waitFor(() => expect(resize).toHaveBeenCalledTimes(1));
    expect(resize).toHaveBeenLastCalledWith("sbx_cpu_only", {
      memoryMb: 8192,
    });
    expect("gpu" in resize.mock.calls[0][1]).toBe(false);

    // Now select an explicit GPU tier (A10G) and submit again
    fireEvent.change(screen.getByTestId("resize-gpu-select"), {
      target: { value: "A10G" },
    });
    fireEvent.click(screen.getByTestId("resize-apply-button"));
    await waitFor(() => expect(resize).toHaveBeenCalledTimes(2));
    expect(resize).toHaveBeenLastCalledWith("sbx_cpu_only", {
      gpu: "A10G",
    });
  });

  it("hides GPU tiers on non-GPU hosts, offers all 9 tiers (including H200/B200) on GPU hosts, removes unverified claims, supports GPU detach, and maps 422 quota_exceeded", async () => {
    const cpuSandbox = {
      id: "sbx_non_gpu",
      name: "cpu-box",
      state: "active",
      limits: { cpus: 2, memoryMb: 4096 },
    };

    // 1. Non-GPU host caps -> GPU select not offered, no unverified claims, omega CLI preview
    const nonGpuView = render(
      <SandboxesApiProvider api={{ resize: vi.fn().mockResolvedValue({}) }}>
        <LiveResizePanel sandbox={cpuSandbox} caps={CAPS_V2} />
      </SandboxesApiProvider>,
    );
    const panel = screen.getByTestId("sandbox-live-resize");
    expect(screen.queryByTestId("resize-gpu-select")).toBeNull();
    expect(screen.getByTestId("resize-gpu-unavailable")).toBeInTheDocument();
    expect(panel.textContent).not.toMatch(/100% intact|exact transition second|zero double-billing/i);

    // Response with no server limits -> receipt does NOT fabricate requested limits or client billed rate
    fireEvent.mouseDown(screen.getByLabelText("Memory"));
    fireEvent.click(screen.getByRole("option", { name: "2 GiB" }));
    expect(panel.textContent).toContain(
      "omega sandbox resize sbx_non_gpu --memory 2048",
    );
    fireEvent.click(screen.getByTestId("resize-apply-button"));
    const ackReceipt = await screen.findByTestId("resize-receipt");
    expect(ackReceipt).toHaveTextContent(/acknowledged/i);
    expect(ackReceipt).not.toHaveTextContent(/zero double-billing/i);
    nonGpuView.unmount();

    // 2. GPU-capable host caps -> H200 and B200 offered, GPU detach sends gpu: null with allowGpuDetach: true, 422 quota_exceeded mapped
    const bodies = [];
    const fetchImpl = vi
      .fn()
      .mockImplementationOnce(async (_url, init) => {
        bodies.push(JSON.parse(init.body));
        return jsonResponse(200, {
          sandbox: { limits: { cpus: 2, memoryMb: 4096 }, gpu: null },
        });
      })
      .mockImplementationOnce(async () =>
        jsonResponse(422, {
          error: { code: "quota_exceeded", message: "Max 8 GPUs on Team plan." },
        }),
      );
    const wiredApi = createWiredApi(fetchImpl);
    const gpuSandbox = {
      id: "sbx_gpu_detach",
      name: "gpu-box",
      state: "active",
      gpu: "A10G",
      limits: { cpus: 2, memoryMb: 4096 },
    };

    render(
      <SandboxesApiProvider api={wiredApi}>
        <LiveResizePanel
          sandbox={gpuSandbox}
          caps={{ ...CAPS_V2, gpuSupported: true }}
        />
      </SandboxesApiProvider>,
    );

    // Detach GPU -> sends explicit gpu: null via allowGpuDetach
    fireEvent.change(screen.getByTestId("resize-gpu-select"), {
      target: { value: "none" },
    });
    fireEvent.click(screen.getByTestId("resize-apply-button"));
    await waitFor(() => expect(bodies).toHaveLength(1));
    expect(bodies[0]).toEqual({ gpu: null });

    // Select H200 or B200 (both present) and hit 422 quota_exceeded
    fireEvent.change(screen.getByTestId("resize-gpu-select"), {
      target: { value: "B200" },
    });
    expect(screen.getByTestId("resize-gpu-select")).toHaveValue("B200");
    fireEvent.change(screen.getByTestId("resize-gpu-select"), {
      target: { value: "H200" },
    });
    expect(screen.getByTestId("resize-gpu-select")).toHaveValue("H200");
    fireEvent.click(screen.getByTestId("resize-apply-button"));
    const quotaAlert = await screen.findByTestId("resize-error");
    expect(quotaAlert).toHaveTextContent(/Plan quota exceeded/i);
  });
});

describe("OME-1386: Align sandboxesApi and SandboxDetailPage strictly with real EE routes", () => {
  it("exposes no non-existent start/stop/restart/logs/execCommand/createFile endpoints", () => {
    const api = createSandboxesApi({
      omegaJson: vi.fn(),
      omegaFetch: vi.fn(),
    });
    expect(sandboxRoutes.logs).toBeUndefined();
    expect(api.start).toBeUndefined();
    expect(api.stop).toBeUndefined();
    expect(api.restart).toBeUndefined();
    expect(api.logs).toBeUndefined();
    expect(api.execCommand).toBeUndefined();
    expect(api.createFile).toBeUndefined();
    expect(SANDBOX_TABS).toEqual([
      "overview",
      "files",
      "run",
      "snapshots",
      "activity",
    ]);
  });

  it("renders real EE tabs and lifecycle actions (Hibernate/Pause/Activity) without calling /start, /stop, /restart, or /logs", async () => {
    const sbx = sandboxView({
      id: "sbx_real_routes",
      state: "active",
      actions: { pause: true },
    });
    const api = fakeApi({
      get: vi.fn(async () => sbx),
      activity: vi.fn(async () => [
        {
          id: "evt_1",
          action: "sandbox.create",
          at: "2026-12-10T12:00:00Z",
          outcome: "ok",
        },
      ]),
    });

    renderSandboxes(<SandboxDetailPage />, {
      api,
      route: `/dashboard/sandboxes/${sbx.id}`,
    });

    expect(await screen.findByTestId("tab-overview")).toBeInTheDocument();
    expect(screen.getByTestId("tab-files")).toBeInTheDocument();
    expect(screen.getByTestId("tab-run")).toBeInTheDocument();
    expect(screen.getByTestId("tab-snapshots")).toBeInTheDocument();
    expect(screen.getByTestId("tab-activity")).toBeInTheDocument();
    expect(screen.getByTestId("sandbox-hibernate")).toBeInTheDocument();
    expect(screen.getByTestId("sandbox-pause")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("tab-activity"));
    await waitFor(() => expect(api.activity).toHaveBeenCalledWith(sbx.id));
  });

  it("drives real Hibernate -> Resume state transitions and renders matching activity entries", async () => {
    let currentState = "active";
    const events = [
      {
        verb: "create",
        at: "2026-12-10T12:00:00Z",
        outcome: "ok",
        actor: "owner",
      },
    ];
    const api = fakeApi({
      get: vi.fn(async () =>
        sandboxView({ id: "sbx_live_lifecycle", state: currentState }),
      ),
      hibernate: vi.fn(async () => {
        currentState = "hibernated";
        events.unshift({
          verb: "hibernate",
          at: "2026-12-10T12:05:00Z",
          outcome: "ok",
          actor: "owner",
        });
        return sandboxView({ id: "sbx_live_lifecycle", state: "hibernated" });
      }),
      resume: vi.fn(async () => {
        currentState = "active";
        events.unshift({
          verb: "resume",
          at: "2026-12-10T12:06:00Z",
          outcome: "ok",
          actor: "owner",
        });
        return sandboxView({ id: "sbx_live_lifecycle", state: "active" });
      }),
      activity: vi.fn(async () => [...events]),
    });

    renderSandboxes(<SandboxDetailPage />, {
      api,
      route: "/dashboard/sandboxes/sbx_live_lifecycle",
    });

    expect(await screen.findByTestId("sandbox-hibernate")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("sandbox-hibernate"));
    await waitFor(() => expect(api.hibernate).toHaveBeenCalledWith("sbx_live_lifecycle"));
    expect(await screen.findByTestId("sandbox-resume")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("sandbox-resume"));
    await waitFor(() => expect(api.resume).toHaveBeenCalledWith("sbx_live_lifecycle"));
    expect(await screen.findByTestId("sandbox-hibernate")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("tab-activity"));
    await waitFor(() => expect(api.activity).toHaveBeenCalledWith("sbx_live_lifecycle"));
    const rows = await screen.findAllByTestId("activity-row");
    const verbs = rows.map((row) => row.getAttribute("data-verb"));
    expect(verbs).toContain("hibernate");
    expect(verbs).toContain("resume");
    expect(verbs).toContain("create");
  });
});

describe("OME-1383: Real SSE/JSON Code runner parsing & honest AuthProxy enforcement status", () => {
  it("sandboxesApi.runCode parses real EE text/event-stream events and throws OmegaError on pre-stream JSON refusal", async () => {
    const fetchImpl = vi
      .fn()
      .mockResolvedValueOnce(
        sseResponse([
          { event: "started", data: { executionCount: 1 } },
          { event: "stdout", data: { chunk: "hello from sse\n" } },
          { event: "result", data: { text: "42" } },
          { event: "end", data: { exitCode: 0, durationMs: 18 } },
        ]),
      )
      .mockResolvedValueOnce(
        jsonResponse(409, {
          error: {
            code: "code_interpreter_unavailable",
            message: "Requires the python-data template.",
          },
        }),
      );

    const api = createWiredApi(fetchImpl);
    const ok = await api.runCode("sbx_1", { code: "print('hello from sse')", language: "python" });
    expect(ok).toMatchObject({
      stdout: "hello from sse\n",
      exitCode: 0,
      durationMs: 18,
      executionCount: 1,
      results: [{ text: "42" }],
    });

    await expect(
      api.runCode("sbx_1", { code: "1+1", language: "python" }),
    ).rejects.toMatchObject({
      status: 409,
      code: "code_interpreter_unavailable",
    });
  });

  it("CodeInterpreterPanel renders rich results, falls back to SSE api.exec on 409 code_interpreter_unavailable, and uses api.exec for bash", async () => {
    const sandbox = sandboxView({ id: "sbx_code_1", state: "active" });
    const runCode = vi
      .fn()
      .mockResolvedValueOnce({
        stdout: "sum computed\n",
        stderr: "",
        results: [{ text: "100" }],
        exitCode: 0,
        durationMs: 15,
        executionCount: 1,
      })
      .mockRejectedValueOnce(
        new OmegaError({
          state: "error",
          status: 409,
          code: "code_interpreter_unavailable",
          message: "No Python kernel on base template",
        }),
      );

    const exec = vi.fn((_id, _body, { onEvent }) => ({
      close: vi.fn(),
      done: Promise.resolve().then(() => {
        onEvent?.({ event: "stdout", json: { data: "fallback exec ok\n" } });
        onEvent?.({ event: "exit", json: { exitCode: 0, durationMs: 22 } });
        return { ok: true, ended: true };
      }),
    }));

    render(
      <SandboxesApiProvider api={{ runCode, exec }}>
        <CodeInterpreterPanel sandbox={sandbox} />
      </SandboxesApiProvider>,
    );

    // 1. Direct Python runCode success + rich result
    fireEvent.click(screen.getByTestId("code-interpreter-run"));
    expect(await screen.findByText(/sum computed/)).toBeInTheDocument();
    expect(screen.getByText("100")).toBeInTheDocument();

    // 2. Fallback to SSE api.exec when /code returns 409 code_interpreter_unavailable
    fireEvent.click(screen.getByTestId("code-interpreter-run"));
    expect(await screen.findByText(/fallback exec ok/)).toBeInTheDocument();
    expect(exec).toHaveBeenCalledTimes(1);
    expect(exec.mock.calls[0][1].command).toMatch(/^python3 -c /);

    // 3. Switching language to Bash calls api.exec directly (never /code)
    fireEvent.change(screen.getByTestId("code-interpreter-language"), {
      target: { value: "bash" },
    });
    fireEvent.change(screen.getByLabelText("Code interpreter cell"), {
      target: { value: "echo hello-bash" },
    });
    fireEvent.click(screen.getByTestId("code-interpreter-run"));
    await waitFor(() => expect(exec).toHaveBeenCalledTimes(2));
    expect(exec.mock.calls[1][1].command).toBe("bash -c 'echo hello-bash'");
    expect(runCode).toHaveBeenCalledTimes(2);
  });

  it("sandboxesApi.runCode never reports exit 0 when the stream closes without an end frame", async () => {
    const fetchImpl = vi.fn().mockResolvedValueOnce(
      sseResponse([
        { event: "started", data: { executionCount: 3 } },
        { event: "stdout", data: { chunk: "partial\n" } },
      ]),
    );
    const api = createWiredApi(fetchImpl);
    const res = await api.runCode("sbx_1", { code: "print(1)", language: "python" });
    expect(res.stdout).toBe("partial\n");
    expect(res.exitCode).toBeNull();
    expect(res.incomplete).toBe(true);
    expect(res.failure).toMatch(/before the sandbox reported an exit status/i);
  });

  it("CodeInterpreterPanel shows no exit status (not exit 0) for a cut /code or exec stream", async () => {
    const sandbox = sandboxView({ id: "sbx_code_cut", state: "active" });
    const runCode = vi.fn().mockResolvedValueOnce({
      stdout: "partial\n",
      stderr: "",
      results: [],
      error: null,
      exitCode: null,
      incomplete: true,
      failure: "The run stream ended before the sandbox reported an exit status, so the result is unknown.",
    });
    const exec = vi.fn((_id, _body, { onEvent }) => ({
      close: vi.fn(),
      done: Promise.resolve().then(() => {
        onEvent?.({ event: "stdout", json: { data: "bash partial\n" } });
        return { ok: true, ended: true };
      }),
    }));

    render(
      <SandboxesApiProvider api={{ runCode, exec }}>
        <CodeInterpreterPanel sandbox={sandbox} />
      </SandboxesApiProvider>,
    );

    fireEvent.click(screen.getByTestId("code-interpreter-run"));
    expect(await screen.findByText(/^partial/)).toBeInTheDocument();
    let statuses = screen.getAllByTestId("code-cell-status");
    expect(statuses[0]).toHaveTextContent("no exit status");
    expect(statuses[0]).not.toHaveTextContent(/exit 0/);

    fireEvent.change(screen.getByTestId("code-interpreter-language"), {
      target: { value: "bash" },
    });
    fireEvent.click(screen.getByTestId("code-interpreter-run"));
    expect(await screen.findByText(/bash partial/)).toBeInTheDocument();
    expect(exec.mock.calls[0][1].command).toMatch(/^bash -c '/);
    statuses = screen.getAllByTestId("code-cell-status");
    expect(statuses).toHaveLength(2);
    statuses.forEach((s) => expect(s).toHaveTextContent("no exit status"));
  });

  it("AuthProxyPanel says that saved rules are not applied and never falsely claims server-enforced unless enforced: true", async () => {
    const sandbox = sandboxView({ id: "sbx_proxy_1" });
    const api = {
      getAuthProxy: vi.fn().mockResolvedValue([
        {
          id: "rule_1",
          host: "api.github.com",
          headerName: "Authorization",
          scheme: "Bearer",
          secretRef: "secret://github",
        },
      ]),
      updateAuthProxy: vi.fn().mockResolvedValue([]),
    };

    render(
      <SandboxesApiProvider api={api}>
        <AuthProxyPanel sandbox={sandbox} />
      </SandboxesApiProvider>,
    );

    const notice = await screen.findByTestId("auth-proxy-enforcement-status");
    expect(notice).toHaveTextContent(/not enforced on live container egress/i);
    expect(notice).toHaveTextContent(/stay after a restart/i);
    expect(screen.getByTestId("sandbox-auth-proxy").textContent).not.toMatch(
      /server-enforced/i,
    );
  });
});

describe("OME-1387: ImageRegistryView passes chosen image into CreateSandboxDrawer and removes fake warm-pool mutators", () => {
  it("ImageRegistryView omits fake -1/+1 warm-pool mutators and passes the selected image to onLaunchWithImage", async () => {
    const onLaunchWithImage = vi.fn();
    const img = {
      id: "python-data",
      name: "python-data",
      tag: "1.0.0",
      baseImage: "omega-sandbox/python-data:1.0.0",
      status: "ready",
      warmPoolTarget: 0,
      warmPoolReady: 0,
      dockerfile: "",
    };
    const api = {
      listImages: vi.fn().mockResolvedValue([img]),
      buildImage: vi.fn(),
    };

    render(
      <SandboxesApiProvider api={api}>
        <ImageRegistryView onLaunchWithImage={onLaunchWithImage} />
      </SandboxesApiProvider>,
    );

    expect(await screen.findByTestId("launch-with-image")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "+1" })).toBeNull();
    expect(screen.queryByRole("button", { name: "-1" })).toBeNull();

    fireEvent.click(screen.getByTestId("launch-with-image"));
    expect(onLaunchWithImage).toHaveBeenCalledExactlyOnceWith(img);
  });

  it("launching an image from SandboxesListPage Image Registry preselects that image in CreateSandboxDrawer and submits it to api.create", async () => {
    const create = vi.fn(async (body) =>
      sandboxView({ id: "sbx_from_img", image: body.image || body.template }),
    );
    const api = fakeApi({
      list: vi.fn(async () => ({
        sandboxes: [],
        caps: CAPS_V2,
        provider: PROVIDER,
      })),
      listImages: vi.fn(async () => [
        {
          id: "alpine:3.20",
          name: "alpine",
          tag: "3.20",
          baseImage: "alpine:3.20",
          status: "ready",
          dockerfile: "",
        },
      ]),
      create,
    });

    renderSandboxes(<SandboxesListPage />, { api });
    await screen.findByTestId("sandboxes-empty");

    fireEvent.click(screen.getByTestId("surface-tab-images"));
    expect(await screen.findByTestId("launch-with-image")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("launch-with-image"));
    const drawer = await screen.findByTestId("create-sandbox-drawer");
    expect(within(drawer).getByTestId("create-image")).toHaveValue("alpine:3.20");

    fireEvent.click(within(drawer).getByTestId("create-submit"));
    await waitFor(() => expect(create).toHaveBeenCalledTimes(1));
    expect(create.mock.calls[0][0]).toMatchObject({ image: "alpine:3.20" });
    expect(create.mock.calls[0][0].template).toBeUndefined();
  });

  it("gates Build custom image on host caps, omits virtual warm-pool counts, and preserves custom img_* ids on Launch", async () => {
    const create = vi.fn(async (body) =>
      sandboxView({ id: "sbx_custom_img", image: body.image }),
    );
    const api = fakeApi({
      list: vi.fn(async () => ({
        sandboxes: [],
        caps: CAPS_V2,
        provider: PROVIDER,
      })),
      listImages: vi.fn(async () => [
        {
          id: "img_custom_qa_1",
          name: "qa-custom",
          tag: "v1",
          status: "ready",
          warmPoolReady: 4,
          warmPoolTarget: 4,
          warmPoolSource: "virtual",
          warmPoolAvailable: false,
          dockerfile: "FROM alpine:3.20",
        },
      ]),
      create,
    });

    renderSandboxes(<SandboxesListPage />, { api });
    await screen.findByTestId("sandboxes-empty");
    fireEvent.click(screen.getByTestId("surface-tab-images"));
    expect(await screen.findByTestId("launch-with-image")).toBeInTheDocument();

    // Builder hidden when caps does not advertise imageBuilder; virtual warm pool hidden
    expect(screen.queryByTestId("toggle-image-builder")).toBeNull();
    expect(screen.getByTestId("image-builder-unavailable")).toBeInTheDocument();
    expect(screen.queryByTestId("image-warm-pool-status")).toBeNull();

    // Launch custom img_* not in caps.templates or caps.images -> preserved instead of falling back to base
    fireEvent.click(screen.getByTestId("launch-with-image"));
    const drawer = await screen.findByTestId("create-sandbox-drawer");
    expect(within(drawer).getByTestId("create-image")).toHaveValue("img_custom_qa_1");

    fireEvent.click(within(drawer).getByTestId("create-submit"));
    await waitFor(() => expect(create).toHaveBeenCalledTimes(1));
    expect(create.mock.calls[0][0]).toMatchObject({ image: "img_custom_qa_1" });
    expect(create.mock.calls[0][0].template).toBeUndefined();
  });
});

describe("OME-1390: Surface real EE refusal causes and give Owners deployment-admin guidance (not workspace-admin)", () => {
  it.each([
    [
      "disabled_config",
      "Sandboxes are off on this deployment. An operator enables them with OMEGA_WORKSPACE_SANDBOXES=1 and a container sandbox binding.",
      "Sandboxes are turned off in this deployment's configuration (OMEGA_WORKSPACE_SANDBOXES is off).",
    ],
    [
      "no_container_binding",
      "Sandboxes need this deployment's container sandbox binding (OMEGA_CONTAINER_SANDBOX=1); none is bound.",
      "No container sandbox runtime is bound on this deployment (OMEGA_CONTAINER_SANDBOX=1).",
    ],
    [
      "remote_not_ready",
      "Sandboxes are not available on this deployment right now: its sandbox machine is not ready. Try again later. The reason is in the server log for an operator.",
      "This deployment's sandbox host is not ready yet.",
    ],
  ])(
    "displays EE's real %s refusal reason and gives an Owner deployment-admin guidance even when caps.settings.canEdit is false",
    async (_label, eeReason, expectedShown) => {
      viewerState.orgRole = "Owner";
      viewerState.workspaceRole = "Owner";

      const api = createWiredApi(async () =>
        jsonResponse(200, {
          schemaVersion: SCHEMA,
          sandboxes: [],
          caps: {
            ...CAPS_V2,
            sizes: [],
            templates: [],
            settings: { canEdit: false },
            createRefusal: {
              field: "deployment",
              code: "sandboxes_unavailable",
              reason: eeReason,
            },
          },
        }),
      );

      renderSandboxes(<SandboxesListPage />, { api });
      const panel = await screen.findByTestId("sandboxes-recovery");
      expect(panel).toHaveAttribute("data-cause", "REASON");
      expect(panel).toHaveTextContent(expectedShown);
      expect(panel).not.toHaveTextContent("No reason was confirmed.");
      expect(
        within(panel).getByRole("button", {
          name: "Copy request for your deployment admin",
        }),
      ).toBeVisible();
      expect(
        within(panel).queryByRole("button", {
          name: "Copy request for your workspace admin",
        }),
      ).toBeNull();
    },
  );

  it("shows workspace-admin guidance for a Member and deployment-admin guidance for an Owner on 503 product_withheld", async () => {
    const withheld = () =>
      jsonResponse(503, {
        schemaVersion: SCHEMA,
        error: {
          code: "sandboxes_unavailable",
          message: "Sandboxes are not enabled on this deployment.",
          cause: "product_withheld",
        },
      });

    // Member -> workspace admin
    viewerState.orgRole = "Member";
    viewerState.workspaceRole = "Member";
    const memberView = renderSandboxes(<SandboxesListPage />, {
      api: createWiredApi(async () => withheld()),
    });
    const memberPanel = await screen.findByTestId("sandboxes-recovery");
    expect(memberPanel).toHaveAttribute("data-cause", "REASON");
    expect(memberPanel).toHaveTextContent("product_withheld");
    expect(
      within(memberPanel).getByRole("button", {
        name: "Copy request for your workspace admin",
      }),
    ).toBeVisible();
    memberView.unmount();

    // Owner -> deployment admin
    viewerState.orgRole = "Owner";
    viewerState.workspaceRole = "owner";
    renderSandboxes(<SandboxesListPage />, {
      api: createWiredApi(async () => withheld()),
    });
    const ownerPanel = await screen.findByTestId("sandboxes-recovery");
    expect(ownerPanel).toHaveAttribute("data-cause", "REASON");
    expect(ownerPanel).toHaveTextContent("product_withheld");
    expect(ownerPanel).toHaveTextContent("hosted_sandboxes");
    expect(
      within(ownerPanel).getByRole("button", {
        name: "Copy request for your deployment admin",
      }),
    ).toBeVisible();
    expect(
      within(ownerPanel).queryByRole("button", {
        name: "Copy request for your workspace admin",
      }),
    ).toBeNull();
  });

  it("handles EE's exact remote-only createRefusal (with canEdit:false) for BOTH Owner and Member on List AND Detail pages", async () => {
    const REMOTE_ONLY =
      "Sandboxes are not available on this deployment: it runs sandboxes on its sandbox machine only, and builds no local container engine.";
    const remoteOnlyListResponse = () =>
      jsonResponse(200, {
        schemaVersion: SCHEMA,
        sandboxes: [],
        caps: {
          ...CAPS_V2,
          sizes: [],
          templates: [],
          settings: { canEdit: false },
          createRefusal: {
            field: "deployment",
            code: "sandboxes_unavailable",
            reason: REMOTE_ONLY,
          },
        },
      });
    const remoteOnlyDetailError = () =>
      jsonResponse(409, {
        schemaVersion: SCHEMA,
        error: {
          code: "sandboxes_unavailable",
          message: REMOTE_ONLY,
        },
      });

    // 1. Owner on List: real cause, Open setup guide, deployment-admin copy (not workspace-admin), Show what will be copied + clipboard text include real cause
    viewerState.orgRole = "Owner";
    viewerState.workspaceRole = "Owner";
    const ownerList = renderSandboxes(<SandboxesListPage />, {
      api: createWiredApi(async () => remoteOnlyListResponse()),
    });
    const ownerListPanel = await screen.findByTestId("sandboxes-recovery");
    expect(ownerListPanel).toHaveAttribute("data-cause", "REASON");
    expect(ownerListPanel).toHaveTextContent(/dedicated sandbox machine only/i);
    expect(
      within(ownerListPanel).getByTestId("recovery-action-open-setup-guide"),
    ).toBeVisible();
    const ownerCopyBtn = within(ownerListPanel).getByRole("button", {
      name: "Copy request for your deployment admin",
    });
    expect(
      within(ownerListPanel).queryByRole("button", {
        name: "Copy request for your workspace admin",
      }),
    ).toBeNull();
    fireEvent.click(
      within(ownerListPanel).getByText("Show what will be copied"),
    );
    expect(ownerListPanel).toHaveTextContent(/connect a sandbox machine/i);
    fireEvent.click(ownerCopyBtn);
    await waitFor(() =>
      expect(navigator.clipboard.writeText).toHaveBeenCalledWith(
        expect.stringMatching(/dedicated sandbox machine only/i),
      ),
    );
    ownerList.unmount();

    // 2. Member on List: real cause, NO Open setup guide, workspace-admin copy
    viewerState.orgRole = "Member";
    viewerState.workspaceRole = "Member";
    const memberList = renderSandboxes(<SandboxesListPage />, {
      api: createWiredApi(async () => remoteOnlyListResponse()),
    });
    const memberListPanel = await screen.findByTestId("sandboxes-recovery");
    expect(memberListPanel).toHaveAttribute("data-cause", "REASON");
    expect(memberListPanel).toHaveTextContent(/dedicated sandbox machine only/i);
    expect(
      within(memberListPanel).queryByTestId("recovery-action-open-setup-guide"),
    ).toBeNull();
    expect(
      within(memberListPanel).getByRole("button", {
        name: "Copy request for your workspace admin",
      }),
    ).toBeVisible();
    memberList.unmount();

    // 3. Owner on Detail (even when list caps has canEdit: false): real cause, deployment-admin handoff + setup guide (NOT workspace-admin)
    viewerState.orgRole = "Owner";
    viewerState.workspaceRole = "Owner";
    const ownerDetailApi = createWiredApi(async (url) =>
      String(url).endsWith("/workspace/sandboxes")
        ? remoteOnlyListResponse()
        : remoteOnlyDetailError(),
    );
    const ownerDetail = renderSandboxes(<SandboxDetailPage />, {
      api: ownerDetailApi,
      route: "/dashboard/sandboxes/sbx_0123456789abcdef01234567",
    });
    const ownerDetailState = await screen.findByTestId("sandbox-error-state");
    expect(ownerDetailState).toHaveTextContent(/dedicated sandbox machine only/i);
    expect(
      within(ownerDetailState).getByRole("button", {
        name: "Copy details for your deployment admin",
      }),
    ).toBeVisible();
    expect(
      within(ownerDetailState).queryByRole("button", {
        name: "Copy request for your workspace admin",
      }),
    ).toBeNull();
    expect(
      within(ownerDetailState).getByRole("link", { name: "Open setup guide" }),
    ).toBeVisible();
    ownerDetail.unmount();

    // 4. Member on Detail: real cause, workspace-admin request flow
    viewerState.orgRole = "Member";
    viewerState.workspaceRole = "Member";
    const memberDetailApi = createWiredApi(async (url) =>
      String(url).endsWith("/workspace/sandboxes")
        ? remoteOnlyListResponse()
        : remoteOnlyDetailError(),
    );
    renderSandboxes(<SandboxDetailPage />, {
      api: memberDetailApi,
      route: "/dashboard/sandboxes/sbx_0123456789abcdef01234567",
    });
    const memberDetailState = await screen.findByTestId("sandbox-error-state");
    expect(memberDetailState).toHaveTextContent(/dedicated sandbox machine only/i);
    expect(
      within(memberDetailState).getByRole("button", {
        name: "Copy request for your workspace admin",
      }),
    ).toBeVisible();
  });

  it("SandboxSettingsPage shows Owner admin guidance even when EE unavailableSandboxCaps sends canEdit: false", async () => {
    viewerState.orgRole = "Owner";
    viewerState.workspaceRole = "Owner";

    const api = fakeApi({
      settings: vi.fn(async () => ({
        schemaVersion: SCHEMA,
        settings: {},
        operator: {
          templates: [],
          defaultTemplate: null,
          images: [],
          sizes: [],
          defaultSize: "small",
          allowNetwork: false,
          maxActivePerWorkspace: 10,
          idleTtlSeconds: 1800,
          customLimits: false,
        },
        canEdit: false,
        caps: {
          ...CAPS_V2,
          sizes: [],
          templates: [],
          settings: { canEdit: false },
          createRefusal: {
            field: "deployment",
            code: "sandboxes_unavailable",
            reason: "Sandboxes are not enabled on this deployment.",
          },
        },
      })),
    });

    renderSandboxes(<SandboxSettingsPage />, { api });
    const state = await screen.findByTestId("sandboxes-unavailable");
    expect(state).toHaveTextContent("No sandbox host is connected.");
    expect(
      within(state).queryByRole("button", {
        name: "Copy request for your workspace admin",
      }),
    ).toBeNull();
    expect(
      within(state).getByRole("link", { name: "Set up a sandbox host" }),
    ).toBeInTheDocument();
  });
});
