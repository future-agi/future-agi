// A page newer than its backend: a server that does not know `include_facets`
// answers 400 to it. The list then asks again without it, once, and remembers.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const QUERY = "/model-hub/datasets/query/";
const get = vi.hoisted(() => vi.fn());
vi.mock("src/utils/axios", () => ({
  default: { get },
  endpoints: {
    develop: {
      getDatasets: () => "/model-hub/develops/get-datasets/",
      w9: { datasetsQuery: "/model-hub/datasets/query/" },
    },
  },
}));

// As the app's axios rejects it: build_error_envelope's body + statusCode.
const refusal = (sentence, details) => ({
  status: false,
  type: "validation_error",
  code: "invalid",
  detail: sentence,
  message: sentence,
  error: sentence,
  result: sentence,
  ...(details ? { details } : {}),
  statusCode: 400,
});
const UNKNOWN = refusal("include_facets: Unknown field.", {
  include_facets: ["Unknown field."],
});
const ANSWER = {
  data: { result: { datasets: [{ id: "d1", name: "A" }], total_count: 1 } },
};
const olderBackend = async (_url, { params }) => {
  if ("include_facets" in params) throw UNKNOWN;
  return ANSWER;
};

// What the page remembers lives in the module: a new one is a page load.
let hook;
beforeEach(async () => {
  vi.resetModules();
  get.mockReset();
  hook = await import("../useDatasetListQuery");
});
afterEach(() => vi.resetModules());
const read = (args = {}) =>
  hook.datasetListQueryConfig(args, true, "w9-query").queryFn();
const sent = () => get.mock.calls.map(([, { params }]) => params);

describe("a backend that does not know include_facets", () => {
  it("reads the list again without it, and keeps every other parameter", async () => {
    get.mockImplementation(olderBackend);
    const answer = await read({ search: "refund", groupBy: "owner" });
    expect(answer.items.map((d) => d.id)).toEqual(["d1"]);
    expect(sent()).toEqual([
      {
        page: 0,
        page_size: 25,
        search_text: "refund",
        group_by: "owner",
        include_facets: "false",
      },
      { page: 0, page_size: 25, search_text: "refund", group_by: "owner" },
    ]);
  });

  it("asks only once per page load", async () => {
    get.mockImplementation(olderBackend);
    await read();
    get.mockClear();
    await read({ page: 1 });
    expect(sent()).toEqual([{ page: 1, page_size: 25 }]);
    expect(get.mock.calls[0][0]).toBe(QUERY);
  });

  it("never asks a third time when the second read fails too", async () => {
    const other = refusal("Unknown field “x”. Fields: name.");
    get.mockRejectedValueOnce(UNKNOWN).mockRejectedValue(other);
    await expect(read()).rejects.toBe(other);
    expect(get).toHaveBeenCalledTimes(2);
  });

  it.each([
    ["another refusal", refusal("Unknown field “nope”. Fields: name, kind.")],
    ["a server error", { ...UNKNOWN, statusCode: 500 }],
  ])("does not repeat the read after %s", async (_, error) => {
    get.mockRejectedValue(error);
    await expect(read()).rejects.toBe(error);
    expect(get).toHaveBeenCalledTimes(1);
  });

  it("does not take the request's own parameters for the refusal", () => {
    const raw = {
      config: { params: { include_facets: "false" } },
      response: { status: 400, data: { result: "Unknown field “x”." } },
    };
    expect(hook.refusesIncludeFacets(raw)).toBe(false);
    expect(
      hook.refusesIncludeFacets({
        response: {
          status: 400,
          data: { details: { include_facets: ["Unknown field."] } },
        },
      }),
    ).toBe(true);
  });
});
