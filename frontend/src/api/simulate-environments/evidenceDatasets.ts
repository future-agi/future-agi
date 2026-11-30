import { useMutation, useQueries, useQuery } from "@tanstack/react-query";

import axios, { endpoints } from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { getDatasetQueryOptions } from "src/api/develop/develop-detail";
import type { DatasetCreationProgressResultApi } from "src/generated/api-contracts/api.schemas";

// The datasets and rows the Add scenarios dataset panel picks from. The lists
// are the Datasets page's own reads (get-datasets, get-dataset-table).

export interface EvidenceDataset {
  id: string;
  name: string;
  number_of_datapoints: number;
  source?: string | null;
  is_production?: boolean;
  updated_at?: string | null;
  created_at?: string | null;
}

export interface DatasetColumn {
  id: string;
  name: string;
  data_type?: string;
  origin_type?: string;
  is_visible?: boolean;
}

export interface DatasetRow {
  row_id: string;
  [columnId: string]: unknown;
}

interface TablePage {
  table: DatasetRow[];
  column_config: DatasetColumn[];
  metadata: { total_rows: number; has_more?: boolean; dataset_name?: string };
}

export const EVIDENCE_DATASETS_KEY = "evidence-datasets";
const DATASETS_PAGE = 50;
export const ROWS_PAGE = 30;
// Matching rows are read this many at a time to tick them all.
const IDS_PAGE = 100;

export function useEvidenceDatasets(search: string, enabled = true) {
  return useQuery({
    queryKey: [EVIDENCE_DATASETS_KEY, search],
    enabled,
    queryFn: async () => {
      const { data } = await axios.get(endpoints.develop.getDatasets(), {
        params: {
          search_text: search || null,
          page: 0,
          page_size: DATASETS_PAGE,
          sort: JSON.stringify([
            { column_id: "created_at", type: "descending" },
          ]),
        },
      });
      return (data?.result?.datasets ?? []) as EvidenceDataset[];
    },
    meta: { errorHandled: true },
  });
}

// The page's axios response; the shared query options are JS, so untyped.
const tablePage = (response: unknown) =>
  (response as { data?: { result?: TablePage } } | undefined)?.data?.result;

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
export async function matchingRowIds(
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

const UPLOAD_POLL_MS = 2_000;

// A file's dataset is filled in the background; this asks until it is done.
export function useDatasetCreationProgress(datasetId: string | null) {
  return useQuery({
    queryKey: ["evidence-dataset-progress", datasetId],
    queryFn: async () => {
      const { data } = await axios.get(
        apiPath("/model-hub/develops/dataset-creation-progress/{dataset_id}/", {
          dataset_id: datasetId,
        }),
      );
      return data?.result as DatasetCreationProgressResultApi;
    },
    enabled: Boolean(datasetId),
    refetchInterval: (query) =>
      query.state.data?.is_processing === false ? false : UPLOAD_POLL_MS,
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
      return data?.result as { dataset_id: string; dataset_name?: string };
    },
  });
}
