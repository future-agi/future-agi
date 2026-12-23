import type { ReactNode } from "react";
import {
  onlineManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { AxiosError, type InternalAxiosRequestConfig } from "axios";
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";

import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import axiosInstance from "src/utils/axios";
import { useTestMCPTool } from "../hooks/useMCPConfig";
import { didNotRun } from "./toolRun";

// The API client is the real one, so what it does with an answer (its error
// shape, and that it sends a run once) is part of the test.
const adapter = vi.fn();
const realAdapter = axiosInstance.defaults.adapter;

const answers =
  (status: number, data: unknown) => (config: InternalAxiosRequestConfig) => {
    const response = { status, data, statusText: "", headers: {}, config };
    if (status < 400) return Promise.resolve(response);
    return Promise.reject(
      new AxiosError(`${status}`, "ERR", config, {}, response),
    );
  };
const refusal = (code: string) => ({
  status: false,
  code,
  message: "The tool did not run.",
  result: "The tool did not run.",
});

async function run() {
  const client = new QueryClient();
  const { result } = renderHook(() => useTestMCPTool(), {
    wrapper: ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
  act(() =>
    result.current.mutate({ gatewayId: "default", name: "a", arguments: {} }),
  );
  await waitFor(() =>
    expect(["success", "error"]).toContain(result.current.status),
  );
  return result.current;
}

// The client checks requests against it, and the first load takes seconds.
beforeAll(async () => {
  await loadOpenApiContract();
}, 60_000);
beforeEach(() => {
  adapter.mockReset();
  axiosInstance.defaults.adapter = adapter;
});
afterEach(() => {
  axiosInstance.defaults.adapter = realAdapter;
  onlineManager.setOnline(true);
});

describe("a run's failed request", () => {
  it.each([
    ["a member", 403, refusal("permission_denied")],
    ["an unknown tool", 404, refusal("mcp_tool_not_found")],
    ["a gateway that is away", 503, refusal("gateway_unreachable")],
  ])("means that nothing ran for %s", async (_, status, body) => {
    adapter.mockImplementation(answers(status, body));
    const { error } = await run();
    expect(didNotRun(error)).toBe(true);
    expect(error).toMatchObject({ code: body.code, message: body.message });
    expect(adapter).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["a lost connection", null],
    ["a proxy's 502", answers(502, "<html>Bad gateway</html>")],
    ["a proxy's 503", answers(503, "<html>Unavailable</html>")],
    ["a proxy's 504", answers(504, "")],
    ["a server error", answers(500, refusal("internal_error"))],
  ])("leaves it open after %s, and is not sent again", async (_, answer) => {
    adapter.mockImplementation(
      answer ??
        ((config: InternalAxiosRequestConfig) =>
          Promise.reject(
            new AxiosError("Network Error", "ERR_NETWORK", config, {}),
          )),
    );
    const { error } = await run();
    expect(error).toBeTruthy();
    expect(didNotRun(error)).toBe(false);
    expect(adapter).toHaveBeenCalledTimes(1);
  });

  it("ends at once while the browser is offline, and is not sent later", async () => {
    adapter.mockImplementation((config: InternalAxiosRequestConfig) =>
      Promise.reject(new AxiosError("Network Error", "ERR_NETWORK", config)),
    );
    onlineManager.setOnline(false);
    const { error } = await run();
    expect(didNotRun(error)).toBe(false);
    onlineManager.setOnline(true);
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(adapter).toHaveBeenCalledTimes(1);
  });

  it("gives the caller a good run's answer", async () => {
    const answer = { content: [], is_error: false };
    adapter.mockImplementation(answers(200, { status: true, result: answer }));
    const { data } = await run();
    expect(data).toEqual(answer);
    expect(adapter).toHaveBeenCalledTimes(1);
  });
});
