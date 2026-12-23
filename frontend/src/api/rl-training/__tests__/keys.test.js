import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import { createElement } from "react";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn(), post: vi.fn() },
}));

const { default: axios } = await import("src/utils/axios");
const {
  useRlAttempts,
  useRlCompare,
  useRlHeldOutEvaluations,
  useRlTrainingRunDetail,
  useRlTrainingRuns,
  useStartRlHeldOutEvaluation,
} = await import("src/api/simulate-environments/rlTraining");
const { invalidateRlTraining } = await import("../keys");

// Everything the Training tab reads for one environment.
const useTrainingTab = (envId) => {
  useRlTrainingRuns(envId, { page: 1 });
  useRlTrainingRunDetail(envId, "run-1");
  useRlHeldOutEvaluations(envId);
  useRlCompare(envId, { runs: "run-1,run-2" });
  useRlAttempts(envId, { run: "run-1" });
  return useStartRlHeldOutEvaluation(envId);
};

const READS = [
  "/simulate/api/rl-ui/env-1/attempts/",
  "/simulate/api/rl-ui/env-1/compare/",
  "/simulate/api/rl-ui/env-1/held-out/",
  "/simulate/api/rl-ui/env-1/runs/",
  "/simulate/api/rl-ui/env-1/runs/run-1/",
];
const readUrls = () => axios.get.mock.calls.map(([url]) => url).sort();

const openTab = async () => {
  const client = new QueryClient();
  const tab = renderHook(() => useTrainingTab("env-1"), {
    wrapper: ({ children }) =>
      createElement(QueryClientProvider, { client }, children),
  });
  await waitFor(() => expect(readUrls()).toEqual(READS));
  await waitFor(() => expect(client.isFetching()).toBe(0));
  axios.get.mockClear();
  return { client, tab };
};

beforeEach(() => {
  axios.get.mockReset();
  axios.get.mockResolvedValue({ data: {} });
  axios.post.mockReset();
});

describe("RL training reads", () => {
  it("are all read again after a lock or unlock", async () => {
    const { client } = await openTab();

    act(() => invalidateRlTraining(client, "env-1"));

    await waitFor(() => expect(readUrls()).toEqual(READS));
  });

  it("stay as they are when another environment is locked", async () => {
    const { client } = await openTab();

    act(() => invalidateRlTraining(client, "env-2"));

    expect(client.isFetching()).toBe(0);
    expect(readUrls()).toEqual([]);
  });

  it("are read again once a held-out evaluation starts", async () => {
    const { tab } = await openTab();
    axios.post.mockResolvedValue({ data: {} });

    await act(() => tab.result.current.mutateAsync({ run: "run-1" }));

    await waitFor(() => expect(readUrls()).toEqual(READS));
  });
});
