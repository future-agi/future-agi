import { useRef } from "react";
import { useMutation, useQueries, useQuery } from "@tanstack/react-query";

import axios, { endpoints } from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { getDatasetQueryOptions } from "src/api/develop/develop-detail";
import { usePageVisible } from "src/hooks/useEpochSocket";
import {
  ENVIRONMENT_LIST_STALE_TIME_MS,
  MIN_FALLBACK_POLL_MS,
  createBackoffTracker,
  isDocumentHidden,
} from "src/hooks/useEnvironmentStatusSocket";
import type {
  DatasetCreationProgressResponseApi,
  DatasetListResponseApi,
  DatasetListItemApi,
  DatasetTableColumnApi,
  DatasetTableResultApi,
  DatasetTableRowApi,
  LocalFileDatasetCreateStartedResponseApi,
} from "src/generated/api-contracts/api.schemas";

// The datasets and rows the Add scenarios dataset panel picks from. The lists
// are the Datasets page's own reads (get-datasets, get-dataset-table).

export type EvidenceDataset = DatasetListItemApi;
export type DatasetColumn = DatasetTableColumnApi;
// A row holds one cell per column, keyed by the column's id.
export type DatasetRow = DatasetTableRowApi & Record<string, unknown>;

export const EVIDENCE_DATASETS_KEY = "evidence-datasets";
const DATASETS_PAGE = 50;
export const ROWS_PAGE = 30;
// Matching rows are read this many at a time to tick them all.
const IDS_PAGE = 100;

export function useEvidenceDatasets(search: string, enabled = true) {
  return useQuery({
    queryKey: [EVIDENCE_DATASETS_KEY, search],
    enabled,
    staleTime: ENVIRONMENT_LIST_STALE_TIME_MS,
    refetchOnWindowFocus: false,
    queryFn: async ({ signal }) => {
      const { data } = await axios.get(endpoints.develop.getDatasets(), {
        signal,
        params: {
          search_text: search || null,
          page: 0,
          page_size: DATASETS_PAGE,
          sort: JSON.stringify([
            { column_id: "created_at", type: "descending" },
          ]),
        },
      });
      return (
        (data as DatasetListResponseApi | undefined)?.result?.datasets ?? []
      );
    },
    meta: { errorHandled: true },
  });
}

// The page's axios response; the shared query options are JS, so untyped.
const tablePage = (response: unknown) =>
  (
    response as
      | { data?: { result?: DatasetTableResultApi & { table?: DatasetRow[] } } }
      | undefined
  )?.data?.result;

// The first `pages` pages of a dataset's rows, under a search.
export function useDatasetRows(
  datasetId: string | null,
  search: string,
  pages: number,
) {
  const results = useQueries({
    queries: Array.from({ length: datasetId ? pages : 0 }, (_, page) => ({
      ...getDatasetQueryOptions(datasetId, page, [], [], search, {
        pageSize: ROWS_PAGE,
        meta: { errorHandled: true },
      }),
    })),
  });
  const first = tablePage(results[0]?.data);
  return {
    columns: first?.column_config ?? [],
    rows: results.flatMap((one) => tablePage(one.data)?.table ?? []),
    total: first?.metadata?.total_rows ?? 0,
    datasetName: first?.metadata?.dataset_name ?? null,
    isLoading: results[0]?.isLoading ?? false,
    isFetchingMore: results.slice(1).some((one) => one.isLoading),
    isError: results.some((one) => one.isError),
    refetch: () => results.forEach((one) => one.isError && one.refetch()),
  };
}

// Every row id matching a search, for "Select all" while searching: an import
// names filtered rows one by one. At most `cap` are read.
async function matchingRowIds(
  datasetId: string,
  search: string,
  cap: number,
): Promise<string[]> {
  const ids: string[] = [];
  for (let page = 0; ids.length < cap; page += 1) {
    const response = await axios.get(
      endpoints.develop.getDatasetDetail(datasetId),
      {
        params: {
          current_page_index: page,
          filters: "[]",
          sort: "[]",
          search: JSON.stringify({ key: search, type: ["text"] }),
          page_size: IDS_PAGE,
        },
      },
    );
    const result = tablePage(response);
    const table = result?.table ?? [];
    ids.push(...table.map((row) => row.row_id));
    if (table.length < IDS_PAGE || !result?.metadata?.has_more) break;
  }
  return ids.slice(0, cap);
}

export function useMatchingRowIds() {
  return useMutation({
    networkMode: "always",
    meta: { errorHandled: true },
    mutationFn: ({
      datasetId,
      search,
      cap,
    }: {
      datasetId: string;
      search: string;
      cap: number;
    }) => matchingRowIds(datasetId, search, cap),
  });
}

const UPLOAD_POLL_MS = MIN_FALLBACK_POLL_MS;

// A file's dataset is filled in the background; this asks until it is done.
export function useDatasetCreationProgress(datasetId: string | null) {
  const pageVisible = usePageVisible();
  const backoffRef = useRef(createBackoffTracker());

  return useQuery({
    queryKey: ["evidence-dataset-progress", datasetId],
    queryFn: async ({ signal }) => {
      const { data } = await axios.get(
        apiPath("/model-hub/develops/dataset-creation-progress/{dataset_id}/", {
          dataset_id: datasetId,
        }),
        { signal },
      );
      return (data as DatasetCreationProgressResponseApi | undefined)?.result;
    },
    enabled: Boolean(datasetId),
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (query) => {
      if (query.state.data?.is_processing === false) {
        backoffRef.current.reset();
        return false;
      }
      if (!pageVisible || isDocumentHidden()) return false;
      return backoffRef.current.nextDelay(query, { baseMs: UPLOAD_POLL_MS });
    },
    meta: { errorHandled: true },
  });
}

// A CSV or JSON file made into a new dataset named after it.
export function useUploadDatasetFile() {
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: async (file: File) => {
      const form = new FormData();
      form.append("file", file);
      form.append("new_dataset_name", file.name.replace(/\.(csv|json)$/i, ""));
      form.append("model_type", "GenerativeLLM");
      const { data } = await axios.post(
        endpoints.develop.uploadDatasetLocalFile,
        form,
        { headers: { "Content-Type": "multipart/form-data" } },
      );
      return (data as LocalFileDatasetCreateStartedResponseApi | undefined)
        ?.result;
    },
  });
}
