import { beforeEach, describe, expect, it, vi } from "vitest";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get },
  endpoints: { develop: { w4: { audit: "/model-hub/audit/" } } },
}));
vi.mock("src/sections/common/Collab/routeOffer", () => ({
  datasetAccessOffered: () => true,
}));

import { fetchAllAudit } from "../dataset-access";

const params = { scope: "dataset:d1", action: "dataset.label_moved" };
const page = (entries, next_cursor, total) => ({
  data: { entries, next_cursor, total },
});

beforeEach(() => {
  get.mockReset();
});

describe("audit export pagination", () => {
  it("exports more than fifty pages and preserves filters", async () => {
    const expected = Array.from({ length: 5101 }, (_, id) => ({
      id: `e${id}`,
    }));
    get.mockImplementation(async (_url, options) => {
      const start = Number(options.params.cursor ?? 0);
      const end = Math.min(start + 100, expected.length);
      return page(
        expected.slice(start, end),
        end < expected.length ? String(end) : null,
        expected.length,
      );
    });
    expect(await fetchAllAudit(params)).toEqual(expected);
    expect(get).toHaveBeenCalledTimes(52);
    expect(get.mock.calls[0]).toEqual([
      "/model-hub/audit/",
      { params: { ...params, page_size: 100 } },
    ]);
    expect(get.mock.calls[51]).toEqual([
      "/model-hub/audit/",
      { params: { ...params, page_size: 100, cursor: "5100" } },
    ]);
  });

  it("rejects an explicit page limit instead of returning a partial file", async () => {
    get.mockResolvedValue(page([{ id: "e1" }], "next", 2));
    await expect(fetchAllAudit(params, { maxPages: 1 })).rejects.toThrow(
      "Audit export exceeded the page limit. No partial file was saved.",
    );
    expect(get).toHaveBeenCalledTimes(1);
  });

  it("refuses repeated cursors instead of looping", async () => {
    get
      .mockResolvedValueOnce(page([{ id: "e1" }], "next", 3))
      .mockResolvedValueOnce(page([{ id: "e2" }], "next", 3));
    await expect(fetchAllAudit(params)).rejects.toThrow(
      "Audit export pagination did not advance. Please retry.",
    );
    expect(get).toHaveBeenCalledTimes(2);
  });

  it.each([
    { entries: null, next_cursor: null, total: 0 },
    { entries: [], next_cursor: 2, total: 0 },
    { entries: [], next_cursor: null },
    { entries: [], next_cursor: null, total: -1 },
  ])("rejects malformed pages", async (data) => {
    get.mockResolvedValue({ data });
    await expect(fetchAllAudit(params)).rejects.toThrow(
      "Audit export returned an invalid page. Please retry.",
    );
  });

  it("rejects an incomplete final page", async () => {
    get.mockResolvedValue(page([{ id: "e1" }], null, 2));
    await expect(fetchAllAudit(params)).rejects.toThrow(
      "Audit history changed during export. Please retry.",
    );
  });

  it("rejects a changed total", async () => {
    get
      .mockResolvedValueOnce(page([{ id: "e1" }], "next", 2))
      .mockResolvedValueOnce(page([{ id: "e2" }], null, 3));
    await expect(fetchAllAudit(params)).rejects.toThrow(
      "Audit history changed during export. Please retry.",
    );
  });

  it("returns an empty export only for an exhausted empty history", async () => {
    get.mockResolvedValue(page([], null, 0));
    expect(await fetchAllAudit(params)).toEqual([]);
    expect(get).toHaveBeenCalledTimes(1);
  });

  it("propagates later page failures without returning partial results", async () => {
    get
      .mockResolvedValueOnce(page([{ id: "e1" }], "next", 2))
      .mockRejectedValueOnce(new Error("Read failed"));
    await expect(fetchAllAudit(params)).rejects.toThrow("Read failed");
  });
});
