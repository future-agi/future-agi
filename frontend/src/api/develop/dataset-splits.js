import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import axios, { endpoints } from "src/utils/axios";

// N6 splits (PRODUCT-SPEC §6.2). Split {id, name, color, description,
// row_count, experiment_count}; rows reference them via row_meta.split_ids.

export const datasetSplitsQueryKey = (datasetId) => [
  "dataset-splits",
  datasetId,
];

const EMPTY = Object.freeze({ splits: [], no_split_count: 0 });

/** GET splits: `{splits, no_split_count, byId}`. */
export function useDatasetSplits(datasetId, { enabled = true } = {}) {
  return useQuery({
    queryKey: datasetSplitsQueryKey(datasetId),
    queryFn: () => axios.get(endpoints.develop.splits.list(datasetId)),
    enabled: Boolean(datasetId) && enabled,
    select: (res) => {
      const result = res?.data?.result ?? EMPTY;
      const splits = result.splits ?? [];
      return {
        splits,
        no_split_count: result.no_split_count ?? 0,
        byId: Object.fromEntries(splits.map((s) => [s.id, s])),
      };
    },
    staleTime: 30 * 1000,
  });
}

const errorText = (error, fallback) =>
  error?.result || error?.response?.data?.result || error?.message || fallback;

// The split list first, then the other readers of current membership. A table
// page asked for before the save is cancelled, so its old rows cannot answer
// the read after it (as refreshCommentGrid does).
const refreshSplitReaders = (queryClient, datasetId) => {
  queryClient.cancelQueries({ queryKey: ["dataset-detail", datasetId] });
  return [
    datasetSplitsQueryKey(datasetId),
    ["develop", "row-view", datasetId],
    ["develop", "dataset-splits", datasetId],
    ["dataset-detail", datasetId],
    ["training-set", datasetId],
  ].map((queryKey) => queryClient.invalidateQueries({ queryKey }));
};

/** Refresh every reader of current split membership, including export snapshots. */
export const invalidateDatasetSplits = (queryClient, datasetId) =>
  Promise.all(refreshSplitReaders(queryClient, datasetId));

// Waits for the split list only (it names a new split): the table reads take
// longer, and a save that waits for them shows its result late.
function useInvalidateSplits(datasetId) {
  const queryClient = useQueryClient();
  return () => refreshSplitReaders(queryClient, datasetId)[0];
}

/** Rows one membership request may name (DatasetSplitMembershipSerializer). */
export const SPLIT_ASSIGN_MAX_ROWS = 1000;

/**
 * Add or remove splits on existing rows, any number of them: each request
 * takes at most SPLIT_ASSIGN_MAX_ROWS and is saved as a whole. A failure
 * after the first one says how many rows were saved; assigning again is safe,
 * as a row that already has the split keeps it.
 */
export function useAssignSplits(datasetId) {
  const invalidate = useInvalidateSplits(datasetId);
  return useMutation({
    mutationFn: async ({ row_ids: rowIds, ...change }) => {
      const url = `${endpoints.develop.splits.list(datasetId)}membership/`;
      let updated = 0;
      for (let at = 0; at < rowIds.length; at += SPLIT_ASSIGN_MAX_ROWS) {
        const batch = rowIds.slice(at, at + SPLIT_ASSIGN_MAX_ROWS);
        try {
          // eslint-disable-next-line no-await-in-loop -- each request locks the dataset
          const res = await axios.post(url, { row_ids: batch, ...change });
          updated += res.data?.result?.updated ?? batch.length;
        } catch (error) {
          if (!updated) throw error;
          throw new Error(
            `Only ${updated.toLocaleString("en-US")} of ${rowIds.length.toLocaleString("en-US")} rows were saved. Try again to save the rest.`,
          );
        }
      }
      return { updated };
    },
    // Not waited for: the save is done when the server has answered.
    onSettled: () => {
      invalidate();
    },
    onError: (error) =>
      enqueueSnackbar(errorText(error, "Couldn't save split membership."), {
        variant: "error",
      }),
  });
}

/** POST {name, color, description} → the created split. */
export function useCreateSplit(datasetId) {
  const invalidate = useInvalidateSplits(datasetId);
  return useMutation({
    mutationFn: (body) =>
      axios
        .post(endpoints.develop.splits.list(datasetId), body)
        .then((res) => res.data?.result),
    onSuccess: invalidate,
    onError: (error) =>
      enqueueSnackbar(errorText(error, "Couldn't create the split."), {
        variant: "error",
      }),
  });
}

/** PATCH {splitId, name?, color?, description?}: immediate, not versioned. */
export function useUpdateSplit(datasetId) {
  const invalidate = useInvalidateSplits(datasetId);
  return useMutation({
    mutationFn: ({ splitId, ...patch }) =>
      axios
        .patch(endpoints.develop.splits.detail(datasetId, splitId), patch)
        .then((res) => res.data?.result),
    onSuccess: invalidate,
    onError: (error) =>
      enqueueSnackbar(errorText(error, "Couldn't update the split."), {
        variant: "error",
      }),
  });
}

/** Delete a split and its live memberships without changing rows or versions. */
export function useDeleteSplit(datasetId) {
  const invalidate = useInvalidateSplits(datasetId);
  return useMutation({
    mutationFn: (splitId) =>
      axios
        .delete(endpoints.develop.splits.detail(datasetId, splitId))
        .then((res) => res.data?.result),
    onSuccess: invalidate,
    onError: (error) =>
      enqueueSnackbar(errorText(error, "Couldn't delete the split."), {
        variant: "error",
      }),
  });
}
