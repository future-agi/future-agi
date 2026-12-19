import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient } from "@tanstack/react-query";

const api = vi.hoisted(() => ({
  configs: vi.fn(),
  config: vi.fn(),
  run: vi.fn(),
}));

vi.mock("../insightsApi", async (importOriginal) => ({
  ...(await importOriginal()),
  fetchConfigs: (...args) => api.configs(...args),
  fetchConfig: (...args) => api.config(...args),
  fetchRun: (...args) => api.run(...args),
}));
// The tab's code: loading it is not under test.
vi.mock("../InsightsView", () => ({ default: () => null }));

import { insightsKeys } from "../insightsApi";
import { prefetchReports } from "../insightsPrefetch";

const LIST = [
  { id: "c1", latest_run: { id: "r1" } },
  { id: "c2", latest_run: { id: "r2" } },
];

const client = () =>
  new QueryClient({ defaultOptions: { queries: { retry: false } } });

const deferred = () => {
  let resolve;
  const promise = new Promise((done) => {
    resolve = done;
  });
  return { promise, resolve };
};

const ids = (mock) => mock.mock.calls.map(([id]) => id);

afterEach(() => {
  vi.clearAllMocks();
});

describe("prefetchReports", () => {
  it("reads the list, the newest report and its latest run", async () => {
    api.configs.mockResolvedValue(LIST);
    api.config.mockResolvedValue({ id: "c1" });
    api.run.mockResolvedValue({ id: "r1" });
    const queryClient = client();
    const listed = await prefetchReports(queryClient, "p1");
    expect(listed).toEqual(LIST[0]);
    // Quietly: the page says a plan's refusal, not a toast from here.
    expect(api.configs).toHaveBeenCalledWith("p1", expect.anything(), {
      upgradeRefusalHandled: true,
    });
    await vi.waitFor(() => expect(ids(api.run)).toEqual(["r1"]));
    expect(ids(api.config)).toEqual(["c1"]);
    // The keys the page reads, so it finds them in the cache.
    expect(queryClient.getQueryData(insightsKeys.configs("p1"))).toEqual(LIST);
    await vi.waitFor(() =>
      expect(queryClient.getQueryData(insightsKeys.run("r1"))).toEqual({
        id: "r1",
      }),
    );
  });

  it("starts the named report beside the list, and its run from the list", async () => {
    const list = deferred();
    api.configs.mockReturnValue(list.promise);
    api.config.mockResolvedValue({ id: "c2" });
    api.run.mockResolvedValue({ id: "r2" });
    const done = prefetchReports(client(), "p1", { reportId: "c2" });
    // Before the list answers.
    await vi.waitFor(() => expect(ids(api.config)).toEqual(["c2"]));
    expect(api.run).not.toHaveBeenCalled();
    list.resolve(LIST);
    expect(await done).toEqual(LIST[1]);
    await vi.waitFor(() => expect(ids(api.run)).toEqual(["r2"]));
    expect(ids(api.config)).toEqual(["c2"]);
  });

  it("reads a named run at once and not the latest", async () => {
    api.configs.mockResolvedValue(LIST);
    api.config.mockResolvedValue({ id: "c1" });
    api.run.mockResolvedValue({ id: "r0" });
    await prefetchReports(client(), "p1", { reportId: "c1", runId: "r0" });
    await vi.waitFor(() => expect(ids(api.config)).toEqual(["c1"]));
    expect(ids(api.run)).toEqual(["r0"]);
  });

  it("reads only the list for a new report", async () => {
    api.configs.mockResolvedValue(LIST);
    expect(await prefetchReports(client(), "p1", { isNew: true })).toBeNull();
    expect(api.configs).toHaveBeenCalledTimes(1);
    expect(api.config).not.toHaveBeenCalled();
    expect(api.run).not.toHaveBeenCalled();
  });

  it("never rejects when a read fails, and reads nothing without a project", async () => {
    api.configs.mockRejectedValue(new Error("offline"));
    await expect(prefetchReports(client(), "p1")).resolves.toBeNull();
    expect(api.config).not.toHaveBeenCalled();
    api.configs.mockClear();
    await expect(prefetchReports(client(), "")).resolves.toBeNull();
    await expect(prefetchReports(null, "p1")).resolves.toBeNull();
    expect(api.configs).not.toHaveBeenCalled();
  });
});
