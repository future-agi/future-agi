import { beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ readQuery: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  readQuery: (...args) => http.readQuery(...args),
  endpoints: {
    project: {
      getUsersList: () => "/users",
      getSpansForObserveProject: () => "/spans",
    },
  },
}));

import { collectPopulation } from "../observePopulation";

describe("collectPopulation of the Users view", () => {
  beforeEach(() => {
    http.readQuery.mockReset();
    http.readQuery.mockResolvedValue({
      data: {
        result: {
          table: [{ user_id: "u1", end_user_id: "e1" }],
          metadata: { total_rows: 1 },
        },
      },
    });
  });

  it("sends the view's search, as the Users list does", async () => {
    await collectPopulation({
      unit: "users",
      projectId: "p1",
      filters: [],
      search: "  ada ",
      limit: 10,
    });
    expect(http.readQuery.mock.calls[0][1].params).toMatchObject({
      project_id: "p1",
      search: "ada",
    });
  });

  it("sends no search when there is none", async () => {
    await collectPopulation({ unit: "users", projectId: "p1", limit: 10 });
    expect(http.readQuery.mock.calls[0][1].params).not.toHaveProperty("search");
  });
});

describe("collectPopulation of the Spans view", () => {
  it("asks the span list for no row attributes", async () => {
    http.readQuery.mockReset();
    http.readQuery.mockResolvedValue({
      data: {
        result: {
          table: [{ span_id: "s1", trace_id: "t1" }],
          metadata: { total_rows: 1 },
        },
      },
    });

    const population = await collectPopulation({
      unit: "spans",
      projectId: "p1",
      limit: 10,
    });

    const [url, config] = http.readQuery.mock.calls[0];
    expect(url).toBe("/spans");
    expect(config.params).toMatchObject({
      project_id: "p1",
      attribute_keys: "[]",
    });
    expect(population.items.map((item) => item.id)).toEqual(["s1"]);
  });

  it("reads full rows from a backend that predates attribute_keys", async () => {
    http.readQuery.mockReset();
    http.readQuery
      .mockRejectedValueOnce({
        response: {
          status: 400,
          data: { details: { attribute_keys: ["Unknown field."] } },
        },
      })
      .mockResolvedValueOnce({
        data: {
          result: {
            table: [{ span_id: "s1", trace_id: "t1" }],
            metadata: { total_rows: 1 },
          },
        },
      });

    const population = await collectPopulation({
      unit: "spans",
      projectId: "p1",
      limit: 10,
    });

    expect(http.readQuery).toHaveBeenCalledTimes(2);
    expect(http.readQuery.mock.calls[1][1].params).not.toHaveProperty(
      "attribute_keys",
    );
    expect(population.items.map((item) => item.id)).toEqual(["s1"]);
  });
});
