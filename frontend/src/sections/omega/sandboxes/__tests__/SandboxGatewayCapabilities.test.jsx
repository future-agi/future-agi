import { isSandboxRouteEnabled } from "../lib/routeCapabilities";
import { pollIntervalUnlessGatewayRefused } from "../api/queries";
import { sandboxRoutes } from "../api/sandboxesApi";
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { SandboxesApiProvider } from "../api/SandboxesApiContext";
import { createSandboxesApi } from "../api/sandboxesApi";
import AuthProxyPanel from "../detail/AuthProxyPanel";
import CodeInterpreterPanel from "../detail/CodeInterpreterPanel";
import InteractiveTerminal from "../detail/InteractiveTerminal";
import ImageRegistryView from "../images/ImageRegistryView";
import CreateSandboxForm from "../create/CreateSandboxForm";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws_1" }),
}));

function wrap(ui, api) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <SandboxesApiProvider api={api}>{ui}</SandboxesApiProvider>
    </QueryClientProvider>,
  );
}

const SAMPLE_SANDBOX = {
  id: "sbx_123",
  name: "dev-box",
  state: "active",
  readOnly: false,
  limits: { cpus: 1, memoryMb: 2048 },
  meter: { execCount: 0 },
};

describe("Sandbox panels respect embedded gateway route refusals and capabilities", () => {
  it("hides AuthProxyPanel form and skips fetch when authProxy capability is disabled", () => {
    const api = { getAuthProxy: vi.fn(), updateAuthProxy: vi.fn() };
    wrap(
      <AuthProxyPanel
        sandbox={SAMPLE_SANDBOX}
        caps={{ features: { authProxy: false } }}
      />,
      api,
    );
    expect(api.getAuthProxy).not.toHaveBeenCalled();
    expect(screen.getByTestId("auth-proxy-unavailable").textContent).toMatch(
      /not offered through this deployment's gateway/i,
    );
    expect(screen.queryByRole("button", { name: /add rule/i })).toBeNull();
  });

  it("handles 403 route_not_in_manifest on AuthProxyPanel without rendering form controls", async () => {
    const refusal = Object.assign(new Error("route refused"), {
      status: 403,
      code: "route_not_in_manifest",
    });
    const api = { getAuthProxy: vi.fn().mockRejectedValue(refusal) };
    wrap(<AuthProxyPanel sandbox={SAMPLE_SANDBOX} />, api);
    await waitFor(() =>
      expect(screen.getByTestId("auth-proxy-unavailable").textContent).toMatch(
        /not offered through this deployment's gateway/i,
      ),
    );
    expect(screen.queryByRole("button", { name: /add rule/i })).toBeNull();
  });

  it("hides ImageRegistryView build/refresh on 403 route_not_in_manifest and skips fetch when caps disable images", async () => {
    const apiDisabled = { listImages: vi.fn(), buildImage: vi.fn() };
    const { unmount } = wrap(
      <ImageRegistryView caps={{ features: { images: false } }} />,
      apiDisabled,
    );
    expect(apiDisabled.listImages).not.toHaveBeenCalled();
    expect(screen.getByTestId("image-registry-unavailable").textContent).toMatch(
      /not offered through this deployment's gateway/i,
    );
    expect(screen.queryByTestId("toggle-image-builder")).toBeNull();
    unmount();

    const refusal = Object.assign(new Error("route refused"), {
      status: 403,
      code: "route_not_in_manifest",
    });
    const apiRefused = {
      listImages: vi.fn().mockRejectedValue(refusal),
      buildImage: vi.fn(),
    };
    wrap(<ImageRegistryView caps={{ imageBuilder: true }} />, apiRefused);
    await waitFor(() =>
      expect(screen.getByTestId("image-registry-unavailable").textContent).toMatch(
        /not offered through this deployment's gateway/i,
      ),
    );
    expect(screen.queryByTestId("toggle-image-builder")).toBeNull();
  });

  it("falls back to exec when Python /code returns 403 route_not_in_manifest and disables panel when caps disable codeRunner", async () => {
    const apiDisabled = { runCode: vi.fn(), exec: vi.fn() };
    const { unmount } = wrap(
      <CodeInterpreterPanel
        sandbox={SAMPLE_SANDBOX}
        caps={{ features: { codeRunner: false } }}
      />,
      apiDisabled,
    );
    expect(screen.getByTestId("code-interpreter-unavailable").textContent).toMatch(
      /not offered through this deployment's gateway/i,
    );
    unmount();

    const refusal = Object.assign(new Error("route refused"), {
      status: 403,
      code: "route_not_in_manifest",
    });
    const apiFallback = {
      runCode: vi.fn().mockRejectedValue(refusal),
      exec: vi.fn((_id, _body, { onEvent }) => {
        onEvent({ event: "stdout", data: { data: "42\n" } });
        onEvent({ event: "exit", data: { exitCode: 0, durationMs: 12 } });
        return { done: Promise.resolve({ ok: true }) };
      }),
    };
    wrap(<CodeInterpreterPanel sandbox={SAMPLE_SANDBOX} />, apiFallback);
    fireEvent.click(screen.getByRole("button", { name: /run cell/i }));
    await waitFor(() => expect(apiFallback.exec).toHaveBeenCalledTimes(1));
    expect(screen.getByText(/42/)).toBeTruthy();
  });

  it("hides Open live session and geometry picker when PTY is disabled or refused by gateway", async () => {
    const apiDisabled = { channelToken: vi.fn(), exec: vi.fn() };
    const { unmount } = wrap(
      <InteractiveTerminal
        sandbox={SAMPLE_SANDBOX}
        caps={{ features: { pty: false } }}
      />,
      apiDisabled,
    );
    expect(screen.queryByTestId("terminal-pty-connect")).toBeNull();
    expect(screen.queryByTestId("terminal-geometry")).toBeNull();
    unmount();

    const refusal = Object.assign(new Error("route refused"), {
      status: 403,
      code: "route_not_in_manifest",
    });
    const apiRefused = {
      channelToken: vi.fn().mockRejectedValue(refusal),
      exec: vi.fn(),
    };
    wrap(
      <InteractiveTerminal sandbox={SAMPLE_SANDBOX} caps={{ pty: true }} />,
      apiRefused,
    );
    fireEvent.click(screen.getByTestId("terminal-pty-connect"));
    await waitFor(() =>
      expect(screen.queryByTestId("terminal-pty-connect")).toBeNull(),
    );
    expect(screen.queryByTestId("terminal-geometry")).toBeNull();
  });

  it("hides persistent volume toggle when volumes capability is disabled", () => {
    const caps = {
      canCreate: true,
      features: { volumes: false },
      images: ["omega-sandbox/base:1.0.0"],
      templates: [
        {
          id: "base",
          name: "Base",
          image: "omega-sandbox/base:1.0.0",
          available: true,
        },
      ],
      sizes: [
        {
          id: "small",
          label: "Small",
          cpus: 1,
          memoryMb: 1024,
          available: true,
        },
      ],
      networkModes: ["none"],
      idleTtlSeconds: { min: 300, default: 1800, max: 3600 },
      limits: {
        min: { cpus: 0.5, memoryMb: 512, pidsLimit: 64 },
        default: { cpus: 1, memoryMb: 1024, pidsLimit: 256 },
        max: { cpus: 2, memoryMb: 4096, pidsLimit: 512 },
      },
    };
    const form = {
      name: "",
      template: "base",
      image: "omega-sandbox/base:1.0.0",
      size: "small",
      network: "none",
      idleTtlSeconds: 1800,
    };
    render(
      <CreateSandboxForm
        caps={caps}
        form={form}
        errors={{}}
        environments={{ data: [] }}
        onChange={vi.fn()}
      />,
    );
    expect(screen.queryByTestId("create-volume")).toBeNull();
  });

  it("does not fabricate GPU templates, sizes, or 20-sandbox caps on non-prototype builds", async () => {
    const partialPayload = {
      sandboxes: [],
      caps: { canCreate: true },
    };
    const omegaJson = vi.fn().mockResolvedValue(partialPayload);
    const api = createSandboxesApi({ omegaJson });
    const res = await api.list();
    expect(res.caps).toEqual({ canCreate: true });
    expect(res.caps.maxActiveSandboxes).toBeUndefined();
    expect(res.caps.templates).toBeUndefined();
    expect(res.caps.sizes).toBeUndefined();
    expect(res.caps.settings).toBeUndefined();
  });


  it("stops polling immediately once a route answers 403 route_not_in_manifest", () => {
    const interval = pollIntervalUnlessGatewayRefused(5_000, true);
    expect(interval({ state: { error: null } })).toBe(5_000);
    expect(
      interval({
        state: { error: { status: 403, code: "route_not_in_manifest" } },
      }),
    ).toBe(false);
    expect(
      interval({
        state: {
          error: {
            status: 403,
            code: "host_delegation_scope_denied",
            reason: "route_not_in_manifest",
          },
        },
      }),
    ).toBe(false);
    expect(
      pollIntervalUnlessGatewayRefused(5_000, false)({ state: { error: null } }),
    ).toBe(false);
  });

  it("accounts for every sandboxesApi route as either embedded-admitted or capability-gated", () => {
    const capabilityGatedOnly = new Set(["volumes"]);
    const routeKeys = Object.keys(sandboxRoutes);
    expect(routeKeys.length).toBeGreaterThan(10);
    for (const key of routeKeys) {
      expect(typeof sandboxRoutes[key]).toBe("function");
      if (capabilityGatedOnly.has(key)) {
        expect(isSandboxRouteEnabled({ features: { [key]: false } }, key)).toBe(false);
      }
    }
  });
});
