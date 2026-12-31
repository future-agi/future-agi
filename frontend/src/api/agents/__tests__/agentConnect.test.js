import { createElement } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import {
  SCAN_POLL_MS,
  mapScan,
  scanOpen,
  scanPollInterval,
  useConnectAvailability,
} from "../agentConnect";

const query = (status, data) => ({ state: { status, data } });

describe("scanPollInterval", () => {
  it.each(["pending", "running"])("keeps polling a %s scan", (status) => {
    expect(scanPollInterval(query("success", { status }))).toBe(SCAN_POLL_MS);
  });

  it("polls until the first answer arrives", () => {
    expect(scanOpen(undefined)).toBe(true);
    expect(scanPollInterval(query("pending", undefined))).toBe(SCAN_POLL_MS);
  });

  it.each(["completed", "failed", "error"])("stops on a %s scan", (status) => {
    expect(scanPollInterval(query("success", { status }))).toBe(false);
  });

  it("stops when the request itself errored", () => {
    expect(scanPollInterval(query("error", undefined))).toBe(false);
    expect(scanPollInterval(query("error", { status: "running" }))).toBe(false);
  });
});

describe("mapScan", () => {
  const agentRow = (extra) => ({
    name: "desk",
    entry: "desk.py",
    env_names: ["AGENTCC_API_KEY", "OPENAI_API_KEY"],
    ...extra,
  });

  it("reads the groups a found agent needs one of", () => {
    const scan = mapScan({
      id: "scan-1",
      status: "completed",
      agents: [
        agentRow({
          required_env_choices: [["AGENTCC_API_KEY", "OPENAI_API_KEY"]],
        }),
      ],
    });

    expect(scan.agents[0].requiredEnvChoices).toEqual([
      ["AGENTCC_API_KEY", "OPENAI_API_KEY"],
    ]);
  });

  it("reads no groups from an older scan", () => {
    const scan = mapScan({
      id: "scan-1",
      status: "completed",
      agents: [agentRow({})],
    });

    expect(scan.agents[0].requiredEnvChoices).toEqual([]);
  });

  it("maps agent instrumentation and defaults missing values to none", () => {
    const scan = mapScan({
      id: "scan-1",
      status: "found",
      agents: [
        agentRow({ instrumentation: "traceai" }),
        agentRow({ name: "otel", instrumentation: "opentelemetry" }),
        agentRow({ name: "legacy" }),
      ],
    });

    expect(scan.agents.map((a) => a.instrumentation)).toEqual([
      "traceai",
      "opentelemetry",
      "none",
    ]);
  });

  it("reads the entry files a found agent offers", () => {
    const options = [
      { path: "desk.py", reason: "picked" },
      { path: "server.py", reason: "start_command" },
    ];
    const scan = mapScan({
      id: "scan-1",
      status: "completed",
      agents: [agentRow({ entry_options: options })],
    });

    expect(scan.agents[0].entryOptions).toEqual(options);
  });

  it("reads no entry options from an older scan", () => {
    const scan = mapScan({
      id: "scan-1",
      status: "completed",
      agents: [agentRow({})],
    });

    expect(scan.agents[0].entryOptions).toEqual([]);
  });
});

describe("useConnectAvailability", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("uses a finite 30s staleTime instead of Infinity so newly enabled server flags refresh", async () => {
    const getSpy = vi.spyOn(axios, "get").mockResolvedValue({
      data: { reading_enabled: false },
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const wrapper = ({ children }) =>
      createElement(QueryClientProvider, { client }, children);

    const { result } = renderHook(() => useConnectAvailability(), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data.readingEnabled).toBe(false);
    expect(getSpy).toHaveBeenCalledTimes(1);

    const query = client
      .getQueryCache()
      .find({ queryKey: ["agents", "connect", "availability"] });
    expect(query.options.staleTime).toBe(30_000);
  });
});
