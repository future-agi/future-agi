// Regression test for OME-1856: fetchAllWorkspaces export and pagination.
import { beforeEach, describe, expect, it, vi } from "vitest";

const get = vi.hoisted(() => vi.fn());
vi.mock("src/utils/axios", () => ({
  default: { get },
  endpoints: {
    workspaces: {
      list: "/model-hub/workspaces/",
    },
  },
}));

const { fetchAllWorkspaces } = await import("../list");

beforeEach(() => {
  get.mockReset();
});

describe("fetchAllWorkspaces (OME-1856)", () => {
  it("reads every page of the workspace list until next is null", async () => {
    get
      .mockResolvedValueOnce({
        data: {
          results: [{ id: "ws-1", name: "Alpha" }],
          next: "/model-hub/workspaces/?page=2",
        },
      })
      .mockResolvedValueOnce({
        data: {
          results: [{ id: "ws-2", name: "Beta" }],
          next: null,
        },
      });

    const workspaces = await fetchAllWorkspaces();

    expect(workspaces).toEqual([
      { id: "ws-1", name: "Alpha" },
      { id: "ws-2", name: "Beta" },
    ]);
    expect(get).toHaveBeenCalledTimes(2);
    expect(get).toHaveBeenNthCalledWith(1, "/model-hub/workspaces/", {
      params: { page: 1, limit: 100 },
    });
    expect(get).toHaveBeenNthCalledWith(2, "/model-hub/workspaces/", {
      params: { page: 2, limit: 100 },
    });
  });
});
