import React from "react";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  CHANNEL_SUBPROTOCOL,
  CLIENT_FRAME,
  SERVER_FRAME,
  decodeFrame,
  encodeFrame,
  encodeJsonFrame,
  encodeResizeFrame,
  openSandboxPtySession,
  resolveChannelWsUrl,
} from "../lib/channelClient";
import {
  OMEGA_SANDBOX_RATES,
  compareSandboxRates,
  estimateAccruedCost,
  formatUsd,
  hourlyComputeUsd,
} from "../lib/pricing";
import CreateSandboxDrawer from "../create/CreateSandboxDrawer";
import FilesTab from "../detail/FilesTab";
import {
  CAPS,
  CAPS_V2,
  PROVIDER,
  fakeApi,
  renderSandboxes,
  sandboxView,
} from "./helpers";
import { session, workspace } from "./session-mock";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useCapabilities: () => ({
    data: { display_mode: "oss", features: {} },
    isLoading: false,
    isError: false,
  }),
}));

const { default: SandboxDetailPage } = await import("../SandboxDetailPage");
const { default: SandboxesListPage } = await import("../SandboxesListPage");

const ID = "sbx_0123456789abcdef01234567";

beforeEach(() => {
  Object.assign(session, {
    state: "ready",
    code: null,
    title: null,
    message: null,
    retryAfter: null,
  });
});

describe("Transparent sandbox pricing & competitor savings", () => {
  it("matches sealed omega-ee rates and calculates exact savings vs Modal & E2B/Daytona", () => {
    expect(OMEGA_SANDBOX_RATES.cpuUsdPerVcpuHour).toBe(0.048);
    expect(OMEGA_SANDBOX_RATES.ramUsdPerGibHour).toBe(0.015);
    expect(hourlyComputeUsd(2, 4096)).toBeCloseTo(0.156, 6);

    const cmp = compareSandboxRates(2, 4096);
    expect(cmp.omegaHourly).toBeCloseTo(0.156, 6);
    expect(cmp.modalHourly).toBeCloseTo(0.238, 6);
    expect(cmp.e2bDaytonaHourly).toBeCloseTo(0.1656, 6);
    expect(cmp.savingsVsModalPct).toBeCloseTo(34.5, 1);
    expect(cmp.savingsVsE2bDaytonaPct).toBeCloseTo(5.8, 1);
    expect(formatUsd(0)).toBe("$0.00");
    expect(formatUsd(0.0004)).toBe("$0.0004");
  });

  it("enforces $0.00 charge on failed_infra outcomes and pauses billing while hibernated", () => {
    const failed = estimateAccruedCost(
      sandboxView({ outcome: "failed_infra", meter: { wallMs: 90_000 } }),
    );
    expect(failed.accruedUsd).toBe(0);
    expect(failed.failedInfraFree).toBe(true);
    expect(failed.accruing).toBe(false);

    const active = estimateAccruedCost(
      sandboxView({
        state: "active",
        limits: { cpus: 2, memoryMb: 4096, pidsLimit: 256 },
        meter: { execCount: 3, wallMs: 3_600_000 },
        updatedAt: new Date().toISOString(),
      }),
      Date.now(),
    );
    expect(active.accruing).toBe(true);
    expect(active.accruedUsd).toBeGreaterThanOrEqual(0.155);
  });
});

describe("omega.channel.v1 binary PTY protocol client", () => {
  it("encodes and decodes binary frames including 0x06 TIOCSWINSZ resize", () => {
    const resize = encodeResizeFrame(1, 120, 32);
    const decoded = decodeFrame(resize);
    expect(decoded.type).toBe(CLIENT_FRAME.resize);
    expect(decoded.stream).toBe(1);
    const view = new DataView(
      decoded.payload.buffer,
      decoded.payload.byteOffset,
      4,
    );
    expect(view.getUint16(0, false)).toBe(120);
    expect(view.getUint16(2, false)).toBe(32);
  });

  it("rewrites internal loopback channel URLs onto same-origin proxy path", () => {
    const rewritten = resolveChannelWsUrl(
      "ws://127.0.0.1:4101/workspace/sandboxes/sbx_1/channel",
      "sbx_1",
      {
        locationObj: { protocol: "http:", host: "127.0.0.1:4300" },
      },
    );
    expect(rewritten).toBe(
      "ws://127.0.0.1:4300/omega/api/workspace/sandboxes/sbx_1/channel",
    );

    const external = resolveChannelWsUrl(
      "wss://api.omega.example/workspace/sandboxes/sbx_1/channel",
      "sbx_1",
      {
        locationObj: { protocol: "https:", host: "app.futureagi.com" },
      },
    );
    expect(external).toBe(
      "wss://api.omega.example/workspace/sandboxes/sbx_1/channel",
    );
  });

  it("completes hello -> exec(pty) -> started -> stdin/stdout -> resize -> exit", async () => {
    const sentFrames = [];
    const listeners = {};
    class MockWebSocket {
      constructor(url, protocols) {
        this.url = url;
        this.protocols = protocols;
        this.readyState = 1;
        this.binaryType = "arraybuffer";
        MockWebSocket.last = this;
      }

      addEventListener(type, fn) {
        listeners[type] = listeners[type] || [];
        listeners[type].push(fn);
      }

      send(data) {
        sentFrames.push(decodeFrame(data));
      }

      close() {
        this.readyState = 3;
      }
    }

    const emit = (type, event = {}) =>
      (listeners[type] || []).forEach((fn) => fn(event));

    const api = {
      channelToken: vi.fn(async () => ({
        token: "sct_test",
        url: "wss://sandbox.example/workspace/sandboxes/sbx_1/channel",
        transport: {
          kind: "websocket-subprotocol",
          protocols: [CHANNEL_SUBPROTOCOL, "omega.token.sct_test"],
        },
      })),
    };

    const chunks = [];
    const onExit = vi.fn();
    const sessionPromise = openSandboxPtySession({
      api,
      sandboxId: "sbx_1",
      cols: 96,
      rows: 24,
      onData: (text) => chunks.push(text),
      onExit,
      WebSocketImpl: MockWebSocket,
    });

    await waitFor(() => expect(MockWebSocket.last).toBeDefined());
    emit("open");
    emit("message", {
      data: encodeJsonFrame(SERVER_FRAME.hello, 0, {
        protocol: CHANNEL_SUBPROTOCOL,
        stdinWindowBytes: 32768,
      }).buffer,
    });
    expect(sentFrames[0].type).toBe(CLIENT_FRAME.exec);
    const execBody = JSON.parse(new TextDecoder().decode(sentFrames[0].payload));
    expect(execBody.pty).toEqual({
      cols: 96,
      rows: 24,
      term: "xterm-256color",
    });

    emit("message", {
      data: encodeJsonFrame(SERVER_FRAME.started, 1, { execId: "exec_pty_1" })
        .buffer,
    });

    const controller = await sessionPromise;
    controller.sendInput("echo hi\n");
    expect(sentFrames.some((f) => f.type === CLIENT_FRAME.stdin)).toBe(true);

    controller.sendResize(120, 32);
    expect(sentFrames.some((f) => f.type === CLIENT_FRAME.resize)).toBe(true);

    emit("message", {
      data: encodeFrame(
        SERVER_FRAME.stdout,
        1,
        new TextEncoder().encode("hi\n"),
      ).buffer,
    });
    expect(chunks.join("")).toContain("hi");
    expect(sentFrames.some((f) => f.type === CLIENT_FRAME.window)).toBe(true);

    emit("message", {
      data: encodeJsonFrame(SERVER_FRAME.exit, 1, { exitCode: 0 }).buffer,
    });
    expect(onExit).toHaveBeenCalledWith({ exitCode: 0 });
  });
});

describe("Sandboxes 10x Leap UI integration", () => {
  it("shows transparent fleet pricing & savings on SandboxesListPage", async () => {
    const api = fakeApi({
      list: vi.fn(async () => ({
        sandboxes: [
          sandboxView({
            limits: { cpus: 2, memoryMb: 4096, pidsLimit: 256 },
          }),
        ],
        caps: CAPS_V2,
        provider: PROVIDER,
      })),
    });
    renderSandboxes(<SandboxesListPage />, { api });
    expect(
      await screen.findByTestId("sandboxes-fleet-pricing"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("fleet-hourly-rate")).toHaveTextContent(
      "$0.156/hr",
    );
  });

  it("shows live pricing badge & persistent volume toggle in CreateSandboxDrawer", async () => {
    const api = fakeApi();
    renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={CAPS}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
      { api },
    );
    expect(screen.getByTestId("create-rate-badge")).toBeInTheDocument();
    expect(screen.getByTestId("create-rate-savings")).toHaveTextContent(
      /Save .* vs Modal/,
    );

    fireEvent.click(screen.getByTestId("create-volume-toggle"));
    expect(screen.getByTestId("create-volume-mount")).toHaveValue(
      "/workspace/data",
    );
    fireEvent.click(screen.getByTestId("create-submit"));
    await waitFor(() => expect(api.create).toHaveBeenCalledTimes(1));
    expect(api.create.mock.calls[0][0].volumes).toEqual([
      { mountPath: "/workspace/data", mode: "rw" },
    ]);
  });

  it("renders InteractiveTerminal inside RunTab and streams command output", async () => {
    const api = fakeApi({
      exec: vi.fn((_id, input, { onEvent }) => {
        onEvent?.({ event: "started", data: { execId: "ex_1" } });
        onEvent?.({
          event: "stdout",
          data: { chunk: `ran: ${input.command}\n` },
        });
        onEvent?.({ event: "exit", data: { exitCode: 0, durationMs: 12 } });
        return { close: vi.fn(), done: Promise.resolve({ ok: true }) };
      }),
    });
    renderSandboxes(<SandboxDetailPage />, {
      api,
      route: `/dashboard/sandboxes/${ID}/run`,
    });
    const input = await screen.findByTestId("terminal-input");
    fireEvent.change(input, { target: { value: "uname -a" } });
    fireEvent.click(screen.getByTestId("terminal-send"));
    await waitFor(() =>
      expect(screen.getByTestId("terminal-output")).toHaveTextContent(
        "ran: uname -a",
      ),
    );
  });

  it("renders isolation posture, live metrics, accrued cost, preview ports, and one-click Fork", async () => {
    const api = fakeApi({
      list: vi.fn(async () => ({
        sandboxes: [sandboxView()],
        caps: { ...CAPS, services: { supported: true } },
        provider: PROVIDER,
      })),
      metrics: vi.fn(async () => ({
        sampledAt: new Date().toISOString(),
        cpu: { usedPercent: 18.5, limitCpus: 1 },
        memory: { usedBytes: 128 * 1024 * 1024, limitBytes: 512 * 1024 * 1024 },
        disk: { usedBytes: 24 * 1024 * 1024, limitBytes: 1024 * 1024 * 1024 },
      })),
      services: vi.fn(async () => [
        {
          id: "web",
          status: "running",
          ports: [{ containerPort: 3000, protocol: "http" }],
        },
      ]),
      mintPreviewToken: vi.fn(async () => ({
        url: "https://web-preview.sandbox.example/p/tok",
      })),
      fork: vi.fn(async () =>
        sandboxView({ id: "sbx_forked0000000000000000", name: "data-cleanup-fork" }),
      ),
    });

    renderSandboxes(<SandboxDetailPage />, {
      api,
      route: `/dashboard/sandboxes/${ID}`,
    });

    expect(
      await screen.findByTestId("overview-isolation-posture"),
    ).toBeInTheDocument();
    expect(await screen.findByTestId("metrics-cpu")).toHaveTextContent("18.5%");
    expect(screen.getByTestId("sandbox-accrued-cost")).toBeInTheDocument();

    const mintBtn = await screen.findByTestId("mint-preview-web");
    fireEvent.click(mintBtn);
    expect(await screen.findByText("Open preview")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("sandbox-fork"));
    await waitFor(() =>
      expect(api.fork).toHaveBeenCalledWith(
        ID,
        expect.objectContaining({ name: "data-cleanup-fork" }),
        expect.objectContaining({ idempotencyKey: expect.any(String) }),
      ),
    );
    await waitFor(() =>
      expect(screen.getByTestId("location").textContent).toBe(
        "/dashboard/sandboxes/sbx_forked0000000000000000",
      ),
    );
  });

  it("shows live files.watch indicator and detects created files on sync", async () => {
    let entries = [{ name: "README.md", size: 42, mode: "-rw-r--r--" }];
    const api = fakeApi({
      listFiles: vi.fn(async () => ({ path: "", entries })),
    });
    renderSandboxes(<FilesTab sandbox={sandboxView()} />, { api });
    expect(await screen.findByTestId("files-watch-bar")).toHaveTextContent(
      "files.watch live · 1 item",
    );

    entries = [
      ...entries,
      { name: "hello.txt", size: 12, mode: "-rw-r--r--" },
    ];
    await act(async () => {
      fireEvent.click(screen.getByTestId("files-refresh"));
    });
    await waitFor(() =>
      expect(screen.getByTestId("files-watch-bar")).toHaveTextContent(
        "files.watch · Created hello.txt",
      ),
    );
  });
});
