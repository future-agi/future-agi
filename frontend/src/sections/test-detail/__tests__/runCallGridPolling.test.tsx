import { describe, it, expect, vi, beforeEach } from "vitest";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: {
    testExecutions: {
      kpis: (id: string) => `/simulate/test-executions/${id}/kpis/`,
    },
  },
}));

const { default: axios } = await import("src/utils/axios");
const { kpisQueryOptions } = await import("src/hooks/useKpis");

describe("kpisQueryOptions abort signal forwarding", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("forwards the React Query AbortSignal to axios.get", async () => {
    const controller = new AbortController();
    (axios.get as ReturnType<typeof vi.fn>).mockResolvedValue({
      data: { total_calls: 15 },
    });

    const opts = kpisQueryOptions("exec-1");
    const result = await opts.queryFn({ signal: controller.signal });

    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/test-executions/exec-1/kpis/",
      { signal: controller.signal },
    );
    expect(result).toEqual({ total_calls: 15 });
  });

  it("calls axios.get cleanly when no signal is passed", async () => {
    (axios.get as ReturnType<typeof vi.fn>).mockResolvedValue({
      data: { total_calls: 10 },
    });

    const opts = kpisQueryOptions("exec-2");
    const result = await opts.queryFn();

    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/test-executions/exec-2/kpis/",
      undefined,
    );
    expect(result).toEqual({ total_calls: 10 });
  });
});
