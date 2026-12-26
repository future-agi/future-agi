// W9 A2-A4, A6 (W9-SCOPE §5): the list query's params from the view state
// and its normalised answer (rows normalised as useDatasetsList does).
import { describe, expect, it } from "vitest";
import {
  anyRunning,
  datasetQueryParams,
  datasetQueryResult,
  queryErrorSentence,
} from "../useDatasetListQuery";
import { normalizeDatasetRow } from "../useDatasetsList";

describe("datasetQueryParams", () => {
  it("sends only what is set, starred first by default", () => {
    expect(datasetQueryParams({ page: 2, pageSize: 50 })).toEqual({
      page: 2,
      page_size: 50,
    });
  });

  it("carries search, sort, filters, group and starred_first=false", () => {
    const f = JSON.stringify([
      {
        column_id: "tag",
        filter_config: {
          filter_type: "categorical",
          filter_op: "in",
          filter_value: ["golden"],
        },
      },
    ]);
    expect(
      datasetQueryParams({
        page: 0,
        pageSize: 25,
        search: "refund",
        sortBy: "name",
        sortOrder: "asc",
        filters: f,
        groupBy: "owner",
        starredFirst: false,
      }),
    ).toEqual({
      page: 0,
      page_size: 25,
      search_text: "refund",
      sort: JSON.stringify([{ column_id: "name", type: "ascending" }]),
      filters: f,
      group_by: "owner",
      starred_first: "false",
    });
    expect(
      JSON.parse(datasetQueryParams({ sortBy: "updated_at" }).sort)[0].type,
    ).toBe("descending");
  });
});

describe("datasetQueryResult", () => {
  const row = {
    id: "d1",
    name: "A",
    number_of_datapoints: 30,
    number_of_experiments: 2,
    folder: "support",
    starred: true,
  };
  it("normalises rows and groups like the list", () => {
    const out = datasetQueryResult({
      datasets: [row],
      total_count: 7,
      total_pages: 1,
      groups: [{ key: "Asha", label: "Asha", count: 1, datasets: [row] }],
      folders: [{ path: "support", count: 1, total: 1 }],
      facets: { owner: [{ value: "Asha", label: "Asha", count: 1 }] },
      left_out: {},
    });
    expect(out.items).toEqual([normalizeDatasetRow(row)]);
    expect(out.items[0]).toMatchObject({
      numberOfDatapoints: 30,
      numberOfExperiments: 2,
      folder: "support",
      starred: true,
    });
    expect(out.total).toBe(7);
    expect(out.groups[0].datasets[0].numberOfDatapoints).toBe(30);
    expect(out.folders).toEqual([{ path: "support", count: 1, total: 1 }]);
    expect(out.facets.owner[0].count).toBe(1);
  });

  it("no groups when not grouped; empty answer is safe", () => {
    expect(datasetQueryResult({ datasets: [] }).groups).toBeNull();
    expect(datasetQueryResult(undefined)).toEqual({
      items: [],
      total: 0,
      totalPages: 0,
      groups: null,
      folders: [],
      facets: {},
      leftOut: {},
    });
  });
});

describe("helpers", () => {
  it("anyRunning looks at rows and grouped rows", () => {
    const running = { last_experiment: { status: "Running" } };
    expect(anyRunning({ items: [running], groups: null })).toBe(true);
    expect(anyRunning({ items: [], groups: [{ datasets: [running] }] })).toBe(
      true,
    );
    expect(anyRunning({ items: [{}], groups: null })).toBe(false);
  });

  it("queryErrorSentence reads a 400's sentence only", () => {
    expect(
      queryErrorSentence({
        response: { status: 400, data: { result: "Unknown field “x”." } },
      }),
    ).toBe("Unknown field “x”.");
    expect(queryErrorSentence({ response: { status: 500 } })).toBeNull();
  });
});


describe("datasetListQueryConfig server query routing", () => {
  it("reads every list page via datasets/query, and falls back when it is not served", async () => {
    const { vi } = await import("vitest");
    vi.resetModules();
    const apiGet = vi.fn().mockResolvedValue({ data: { result: { datasets: [] } } });
    vi.doMock("src/utils/axios", () => ({
      default: { get: apiGet },
      endpoints: {
        develop: {
          getDatasets: () => "/model-hub/develops/get-datasets/",
          w9: { datasetsQuery: "/model-hub/datasets/query/" },
        },
      },
    }));
    const { datasetListQueryConfig } = await import("../useDatasetListQuery");
    const { setLaunchOverrideForTest } = await import("src/launch/launchSwitch");
    setLaunchOverrideForTest({
      showUnreleased: false,
      launch: true,
      madeReal: [],
    });
    // The plain list reads the same query, whose rows carry the star, folder,
    // owner, metadata and agents, and leaves the value lists out.
    const plainCfg = datasetListQueryConfig(
      { search: "refund", sortBy: "updated_at", sortOrder: "asc" },
      true,
    );
    expect(plainCfg.queryKey).toEqual([
      "datasets",
      "list",
      "query",
      {
        page: 0,
        page_size: 25,
        search_text: "refund",
        sort: JSON.stringify([{ column_id: "updated_at", type: "ascending" }]),
        include_facets: "false",
      },
    ]);
    // The menus ask for them, and an agent condition needs the agents' names.
    const paramsOf = (args) => datasetListQueryConfig(args, true).queryKey[3];
    expect(paramsOf({ pageSize: 1, includeFacets: true })).toEqual({
      page: 0,
      page_size: 1,
    });
    const byAgent = JSON.stringify([{ column_id: "agent" }]);
    expect(paramsOf({ filters: byAgent })).toEqual({
      page: 0,
      page_size: 25,
      filters: byAgent,
    });

    const starredCfg = datasetListQueryConfig({ starred: true }, true);
    expect(starredCfg.queryKey[2]).toBe("query");
    expect(JSON.parse(starredCfg.queryKey.at(-1).filters)).toEqual([
      {
        column_id: "starred",
        filter_config: {
          filter_type: "boolean",
          filter_op: "equals",
          filter_value: true,
        },
      },
    ]);
    await starredCfg.queryFn();
    expect(apiGet).toHaveBeenLastCalledWith("/model-hub/datasets/query/", {
      params: starredCfg.queryKey.at(-1),
    });

    const folderCfg = datasetListQueryConfig({ folderPath: "support" }, true);
    expect(folderCfg.queryKey[2]).toBe("query");
    expect(JSON.parse(folderCfg.queryKey.at(-1).filters)).toEqual([
      {
        column_id: "folder",
        filter_config: {
          filter_type: "folder",
          filter_op: "starts_with",
          filter_value: "support",
        },
      },
    ]);
    await folderCfg.queryFn();
    expect(apiGet).toHaveBeenLastCalledWith("/model-hub/datasets/query/", {
      params: folderCfg.queryKey.at(-1),
    });

    const fallbackCfg = datasetListQueryConfig(
      { folderPath: "support" },
      true,
      "get-datasets",
    );
    expect(fallbackCfg.queryKey.slice(0, 3)).toEqual([
      "datasets",
      "list",
      "get-datasets",
    ]);
    await fallbackCfg.queryFn();
    expect(apiGet).toHaveBeenLastCalledWith(
      "/model-hub/develops/get-datasets/",
      { params: fallbackCfg.queryKey.at(-1) },
    );

    vi.resetModules();
    vi.doMock("src/utils/axios", () => ({
      default: { get: apiGet },
      endpoints: {
        develop: {
          getDatasets: () => "/model-hub/develops/get-datasets/",
          w9: undefined,
        },
      },
    }));
    const { datasetListQueryConfig: noW9Config } = await import(
      "../useDatasetListQuery"
    );
    const { setLaunchOverrideForTest: setNoW9Launch } = await import(
      "src/launch/launchSwitch"
    );
    setNoW9Launch({
      showUnreleased: false,
      launch: true,
      madeReal: [],
    });
    const noW9Cfg = noW9Config({ starred: true, folderPath: "support" }, true);
    expect(noW9Cfg.queryKey.slice(0, 3)).toEqual([
      "datasets",
      "list",
      "get-datasets",
    ]);
    expect(noW9Cfg.queryKey.at(-1)).not.toHaveProperty("folder_path");

    setNoW9Launch(null);
    setLaunchOverrideForTest(null);
    vi.doUnmock("src/utils/axios");
    vi.resetModules();
  });
});
