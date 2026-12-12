import { beforeEach, describe, expect, it, vi } from "vitest";
import { readBoardPages, retryBoardRead } from "../useLeaderboards";

const h = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: h.get } };
});

const response = (result) => ({ data: { status: true, result } });
beforeEach(() => h.get.mockReset());

describe("leaderboard API pagination", () => {
  it("sends the first revision on continuation and keeps all ranks", async () => {
    h.get
      .mockResolvedValueOnce(
        response({
          count: 2,
          snapshot: "revision",
          next: 1,
          rows: [{ run_id: "one", rank: 1 }],
          unranked: [],
        }),
      )
      .mockResolvedValueOnce(
        response({
          count: 2,
          snapshot: "revision",
          next: null,
          rows: [],
          unranked: [{ run_id: "two", rank: null }],
        }),
      );
    const result = await readBoardPages("/board/");
    expect(h.get.mock.calls[1]).toEqual([
      "/board/",
      {
        params: { limit: 500, offset: 1, snapshot: "revision" },
        signal: undefined,
      },
    ]);
    expect(result.data.result.rows).toEqual([{ run_id: "one", rank: 1 }]);
    expect(result.data.result.unranked).toEqual([
      { run_id: "two", rank: null },
    ]);
    expect(result.data.result.next).toBeNull();
  });

  it("refuses changed revisions even when the population is unchanged", async () => {
    h.get
      .mockResolvedValueOnce(
        response({
          count: 2,
          snapshot: "first",
          next: 1,
          results: [{ id: "one" }],
        }),
      )
      .mockResolvedValueOnce(
        response({
          count: 2,
          snapshot: "changed",
          next: null,
          results: [{ id: "two" }],
        }),
      );
    await expect(readBoardPages("/boards/")).rejects.toThrow(
      "Leaderboard changed while loading. Retry the read.",
    );
  });

  it("refuses repeated identities instead of displaying a partial ranking", async () => {
    h.get.mockResolvedValue(
      response({
        count: 2,
        snapshot: "same",
        next: 1,
        results: [{ id: "one" }],
      }),
    );
    await expect(readBoardPages("/boards/")).rejects.toThrow(
      "Repeated leaderboard row. Retry the read.",
    );
  });

  it("keeps unavailable-source definitions so they can be edited or deleted", async () => {
    const board = { id: "one", row_count: 0, unavailable_dataset_count: 1 };
    h.get.mockResolvedValue(
      response({
        count: 1,
        snapshot: "same",
        next: null,
        results: [board],
      }),
    );
    const result = await readBoardPages("/boards/");
    expect(result.data.result.results).toEqual([board]);
  });

  it("refuses truncated populations", async () => {
    h.get.mockResolvedValue(response({ count: 2, next: null, results: [] }));
    await expect(readBoardPages("/boards/")).rejects.toThrow(
      "Incomplete leaderboard. Retry the read.",
    );
  });
});

describe("leaderboard read retries", () => {
  it("never retries a missing or refused board", () => {
    for (const statusCode of [401, 403, 404])
      expect(retryBoardRead(0, { statusCode })).toBe(false);
  });
  it("retries any other failure once", () => {
    expect(retryBoardRead(0, { statusCode: 500 })).toBe(true);
    expect(retryBoardRead(0, new Error("Network Error"))).toBe(true);
    expect(retryBoardRead(1, { statusCode: 500 })).toBe(false);
  });
});
