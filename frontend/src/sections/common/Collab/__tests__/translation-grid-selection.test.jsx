import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import axios, { endpoints } from "src/utils/axios";
import { getDatasetQueryOptions } from "src/api/develop/develop-detail";
import { fetchRowInView } from "src/api/develop/row-view";
import { useDevelopFilterStore } from "src/sections/develop-detail/states";
import {
  getDataGridFilters,
  getDataGridView,
  useDataGridViewStore,
} from "src/sections/develop-detail/DataTab/DataGrid/useDataGridView";
import { systemFilters } from "src/sections/develop-detail/DataTab/DataGrid/dataGridView";
import { gridNavQuery } from "src/sections/develop-detail/DataTab/DatapointDrawerV2/gridNavQuery";
import useSectionTranslate from "../useSectionTranslate";
import contract from "../../../../../../futureagi/model_hub/tests/fixtures/translation_row_selection.json";

const h = vi.hoisted(() => ({
  refetch: vi.fn(),
  mutateAsync: vi.fn(),
  notify: vi.fn(),
}));
vi.mock("react-router-dom", () => ({
  useParams: () => ({ dataset: "11111111-1111-4111-8111-111111111111" }),
  useSearchParams: vi.fn(),
}));
vi.mock(
  "src/sections/develop-detail/DataTab/DatapointDrawerV2/useRowViewUrl",
  () => ({
    default: () => ({ rowId: "22222222-2222-4222-8222-222222222221" }),
  }),
);
vi.mock("src/sections/develop-detail/DataTab/common", () => ({
  getColumnConfig: vi.fn(),
}));
vi.mock("src/utils/prototype", async (importOriginal) => ({
  ...(await importOriginal()),
  isPrototypeMode: () => false,
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: h.notify }));
vi.mock("src/api/develop/row-collab", () => ({
  collabError: (error, fallback) => error?.message ?? fallback,
  useTranslate: () => ({ mutateAsync: h.mutateAsync, isPending: false }),
  useTranslateInfo: () => ({
    refetch: h.refetch,
    data: {
      fields: [
        {
          column_id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
          name: "question",
          available: ["en"],
        },
      ],
      languages: [{ code: "en", name: "English" }],
      dataset_language_name: "English",
      other_language_rows: { count: 1, row_ids: ["stale-row"] },
    },
  }),
}));

beforeEach(() => {
  vi.clearAllMocks();
  useDevelopFilterStore.setState({ filters: [] });
  useDataGridViewStore.setState({ views: {} });
  h.mutateAsync.mockResolvedValue({ target: "en", translations: [] });
  h.refetch.mockResolvedValue({
    data: { other_language_rows: contract.other_language_rows },
  });
});
afterEach(() => {
  cleanup();
  useDevelopFilterStore.getState().resetFilters();
  useDataGridViewStore.setState({ views: {} });
  vi.restoreAllMocks();
});

it("carries Show them through the real grid and navigation request builders", async () => {
  const datasetId = contract.dataset_id;
  const ids = contract.other_language_rows.row_ids;
  const { result } = renderHook(() => useSectionTranslate(["question"]));
  await act(async () => {
    await result.current.menu.props.onPick({
      code: "en",
      fields: [contract.column_id],
    });
  });
  render(result.current.block);
  fireEvent.click(screen.getByTestId("translation-show-them"));
  await waitFor(() =>
    expect(getDataGridView(datasetId).collab?.key).toBe("system:language"),
  );
  expect(h.refetch).toHaveBeenCalledTimes(1);
  expect(h.refetch).toHaveBeenCalledWith({ throwOnError: true });
  expect(getDataGridView(datasetId).rowIds).toEqual([]);
  expect(getDataGridView(datasetId).collab).toEqual({
    key: "system:language",
    value: "__other__",
    label: "Language differs from the dataset",
  });
  const filters = getDataGridFilters(datasetId);
  expect(filters).toEqual(contract.row_request.filters);
  const nav = gridNavQuery({
    filters: useDevelopFilterStore.getState().filters,
    systemFilters: systemFilters(getDataGridView(datasetId)),
  });
  expect(nav.filters).toEqual(filters);
  expect(nav.narrowed).toBe(true);

  // These are transport fixtures only. The Django regression replays exactly
  // these params against the real metadata, table and row-navigation views.
  const get = vi
    .spyOn(axios, "get")
    .mockImplementation(async (url, { params }) => {
      if (url === endpoints.develop.getDatasetDetail(datasetId)) {
        expect(params).toEqual(contract.table_params);
        return {
          data: {
            result: {
              table: ids.map((rowId) => ({ row_id: rowId })),
              metadata: { total_rows: ids.length },
            },
          },
        };
      }
      expect(url).toBe(`${endpoints.develop.splits.list(datasetId)}membership/`);
      expect(params).toEqual({ row_id: ids[0] });
      return { data: { result: { split_ids: [] } } };
    });
  const post = vi.spyOn(axios, "post").mockImplementation(async (url, body) => {
    expect(url).toBe(endpoints.develop.getRowData(datasetId));
    expect(body).toEqual(contract.row_request);
    return {
      data: {
        result: {
          current: { row_id: ids[0] },
          next: { row_id: ids.slice(1) },
        },
      },
    };
  });
  const table = await getDatasetQueryOptions(
    datasetId,
    0,
    filters,
    [],
    "",
  ).queryFn();
  expect(get).toHaveBeenCalledWith(
    endpoints.develop.getDatasetDetail(datasetId),
    { params: contract.table_params },
  );
  expect(table.data.result.table.map((row) => row.row_id)).toEqual(ids);
  expect(table.data.result.metadata.total_rows).toBe(2);
  const row = await fetchRowInView(datasetId, ids[0], nav);
  expect(post).toHaveBeenCalledTimes(1);
  expect(post).toHaveBeenCalledWith(
    endpoints.develop.getRowData(datasetId),
    contract.row_request,
  );
  expect(row.current.row_id).toBe(ids[0]);
  expect(row.next).toEqual(ids.slice(1));
  expect(row.outside).toBe(false);
  expect(h.notify).not.toHaveBeenCalled();
});


it.each(contract.boundary_counts)(
  "keeps Show them requests bounded for %i matching rows across pages",
  async (count) => {
    const datasetId = contract.dataset_id;
    const ids = contract.boundary_row_ids.slice(0, count);
    h.refetch.mockResolvedValue({
      data: { other_language_rows: { count, row_ids: ids } },
    });
    // A previous one-off selection must not intersect the live language view.
    useDataGridViewStore.getState().patch(datasetId, {
      rowIds: ["stale-row"],
      rowIdsLabel: "Previous selection",
    });
    const { result } = renderHook(() => useSectionTranslate(["question"]));
    await act(async () => {
      await result.current.menu.props.onPick({
        code: "en",
        fields: [contract.column_id],
      });
    });
    render(result.current.block);
    fireEvent.click(screen.getByTestId("translation-show-them"));
    await waitFor(() =>
      expect(getDataGridView(datasetId).collab?.value).toBe("__other__"),
    );
    expect(h.refetch).toHaveBeenCalledTimes(1);
    expect(getDataGridView(datasetId).rowIds).toEqual([]);
    expect(getDataGridView(datasetId).rowIdsLabel).toBeNull();
    const filters = getDataGridFilters(datasetId);
    expect(filters).toEqual(contract.row_request.filters);
    expect(filters[0].filter_config.filter_value).toEqual(["__other__"]);
    const nav = gridNavQuery({
      filters: useDevelopFilterStore.getState().filters,
      systemFilters: systemFilters(getDataGridView(datasetId)),
    });
    expect(nav.filters).toEqual(filters);
    expect(nav.narrowed).toBe(true);
    const get = vi
      .spyOn(axios, "get")
      .mockImplementation(async (url, { params }) => {
        if (url === endpoints.develop.getDatasetDetail(datasetId)) {
          const page = params.current_page_index;
          expect(params).toEqual({
            ...contract.table_params,
            current_page_index: page,
          });
          return {
            data: {
              result: {
                table: ids
                  .slice(page * 30, (page + 1) * 30)
                  .map((rowId) => ({ row_id: rowId })),
                metadata: { total_rows: count, has_more: (page + 1) * 30 < count },
              },
            },
          };
        }
        expect(url).toBe(`${endpoints.develop.splits.list(datasetId)}membership/`);
        expect(ids).toContain(params.row_id);
        return { data: { result: { split_ids: [] } } };
      });
    const post = vi.spyOn(axios, "post").mockImplementation(async (url, body) => {
      expect(url).toBe(endpoints.develop.getRowData(datasetId));
      expect(body).toEqual({ ...contract.row_request, row_id: body.row_id });
      const index = ids.indexOf(body.row_id);
      expect(index).toBeGreaterThanOrEqual(0);
      // Deliberately small next windows exercise continued navigation. Django
      // checks its real adjacency bound against the same complete ordered IDs.
      return {
        data: {
          result: {
            current: { row_id: ids[index] },
            next: { row_id: ids.slice(index + 1, index + 11) },
          },
        },
      };
    });
    const displayed = [];
    for (let page = 0; page < 4; page += 1) {
      const table = await getDatasetQueryOptions(
        datasetId,
        page,
        filters,
        [],
        "",
      ).queryFn();
      expect(get).toHaveBeenCalledWith(
        endpoints.develop.getDatasetDetail(datasetId),
        { params: { ...contract.table_params, current_page_index: page } },
      );
      expect(table.data.result.table.map((row) => row.row_id)).toEqual(
        ids.slice(page * 30, (page + 1) * 30),
      );
      expect(table.data.result.metadata.total_rows).toBe(count);
      expect(table.data.result.metadata.has_more).toBe((page + 1) * 30 < count);
      displayed.push(...table.data.result.table.map((row) => row.row_id));
    }
    expect(displayed).toEqual(ids);
    const navigated = [ids[0]];
    for (let index = 0; ; ) {
      const row = await fetchRowInView(datasetId, ids[index], nav);
      expect(post).toHaveBeenLastCalledWith(
        endpoints.develop.getRowData(datasetId),
        { ...contract.row_request, row_id: ids[index] },
      );
      expect(row.current.row_id).toBe(ids[index]);
      expect(row.next).toEqual(ids.slice(index + 1, index + 11));
      expect(row.outside).toBe(false);
      if (!row.next.length) break;
      navigated.push(...row.next);
      index += row.next.length;
    }
    expect(navigated).toEqual(ids);
    expect(h.notify).not.toHaveBeenCalled();
  },
);
