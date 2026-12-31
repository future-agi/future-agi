// A dataset id that does not exist (layout #1, options-truth L2 G7): a page
// that says so and leads back to Datasets, instead of a grid of ERR cells.
import React from "react";
import PropTypes from "prop-types";
import { Box } from "@mui/material";
import { useQuery } from "@tanstack/react-query";
import { Helmet } from "react-helmet-async";
import axios, { endpoints } from "src/utils/axios";
import { paths } from "src/routes/paths";
import EmptyState from "src/sections/common/ux/EmptyState";

/**
 * The HTTP status of a failed request (pure). The app's axios rejects with
 * `{status: false, result, statusCode}`; a raw axios error has
 * `response.status`.
 */
export const statusOfError = (error) => {
  const n = [error?.statusCode, error?.response?.status, error?.status]
    .map(Number)
    .find((x) => Number.isInteger(x) && x >= 100);
  return n ?? null;
};

/**
 * PF-3 (PUX-5): get-dataset-table answers a missing (or another
 * org's) dataset with 404 DATASET_NOT_FOUND; older builds and the
 * prototype mock answered 400 or 404, and all of them still count. The message is pinned to tfc/utils/error_codes.py.
 */
export const DATASET_NOT_FOUND_MESSAGE =
  "The specified dataset does not exist or has been deleted.";
const NOT_FOUND_CODES = new Set(["dataset_not_found", "DATASET_NOT_FOUND"]);

/** Whether a failed dataset read says the dataset does not exist (pure). */
export function isDatasetGoneError(error) {
  const status = statusOfError(error);
  if (status === 404) return true;
  if (status !== 400) return false;
  if (NOT_FOUND_CODES.has(String(error?.code ?? ""))) return true;
  return [error?.detail, error?.message, error?.error, error?.result].some(
    (t) => typeof t === "string" && t.trim() === DATASET_NOT_FOUND_MESSAGE,
  );
}

/**
 * True once a dataset id is known not to exist: the dataset list loaded
 * without it AND the dataset's own read answers not-found (404, or dev's
 * 400 DATASET_NOT_FOUND) after a few looks (a deep link loaded under load
 * can ask before the data is ready, so one miss is not enough). No extra
 * request while the list has the dataset.
 */
export function useDatasetAvailability(datasetId, { list, listLoading }) {
  const inList = (list ?? []).some((d) => d.datasetId === datasetId);
  const enabled = Boolean(datasetId) && !listLoading && !inList;
  const q = useQuery({
    queryKey: ["dataset-exists", datasetId],
    enabled,
    queryFn: () =>
      axios.get(endpoints.develop.getDatasetDetail(datasetId), {
        params: { column_config_only: true },
      }),
    retry: (count, error) => isDatasetGoneError(error) && count < 3,
    retryDelay: (attempt) => 400 * 2 ** attempt,
    staleTime: 30000,
    refetchOnMount: "always",
    meta: { errorHandled: true },
  });
  return {
    pending:
      Boolean(datasetId) &&
      !inList &&
      (listLoading || (enabled && q.isPending)),
    missing:
      enabled &&
      q.isError &&
      (isDatasetGoneError(q.error) || statusOfError(q.error) === 403),
    error: enabled && q.isError ? q.error : null,
    refetch: q.refetch,
  };
}

export function useDatasetMissing(datasetId, options) {
  return useDatasetAvailability(datasetId, options).missing;
}

// Why a filtered read was refused: a filter the table can't apply (a deleted
// split, an unreadable expression), or one that reads too much in time.
const FILTER_REFUSALS = new Set([400, 413, 503]);
const refusalText = (error) =>
  [
    error?.result,
    error?.detail,
    error?.response?.data?.result,
    error?.response?.data?.detail,
    error?.message,
  ].find((t) => typeof t === "string" && t.trim());

/**
 * `onClearFilters` is given while filters or a search narrow the grid. The
 * page then says why the read was refused and offers the way back to the rows.
 * A filter the server can't read (400) is refused each time: no Retry.
 */
export function DatasetReadError({ error, onRetry, onClearFilters }) {
  const status = statusOfError(error);
  if (isDatasetGoneError(error) || status === 403) return <DatasetNotFound />;
  const filtered = Boolean(onClearFilters) && FILTER_REFUSALS.has(status);
  const clear = { label: "Clear filters", onClick: onClearFilters };
  const retry = { label: "Retry", onClick: onRetry };
  const back = { label: "Back to Datasets", href: paths.dashboard.develop };
  let actions = [retry, back];
  if (filtered) actions = status === 400 ? [clear, back] : [clear, retry, back];
  else if (onClearFilters) actions = [retry, clear, back];
  return (
    <Box role="alert" sx={{ p: 3 }}>
      <EmptyState
        title={
          filtered ? "Could not filter these rows" : "Could not load dataset"
        }
        body={
          filtered
            ? refusalText(error) ||
              "The current filter could not be applied. Clear the filters to see the rows."
            : "The dataset could not be read. Retry, or return to Datasets."
        }
        actions={actions}
      />
    </Box>
  );
}

DatasetReadError.propTypes = {
  error: PropTypes.object,
  onRetry: PropTypes.func,
  onClearFilters: PropTypes.func,
};

export default function DatasetNotFound() {
  return (
    <Box
      data-testid="dataset-not-found"
      sx={{
        height: "100%",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        bgcolor: "background.paper",
        p: 3,
      }}
    >
      <Helmet>
        <title>Dataset not found · Future AGI</title>
      </Helmet>
      <EmptyState
        icon="solar:database-linear"
        title="Dataset not found"
        body="This dataset is unavailable. Check the link and your workspace access, or return to Datasets."
        actions={[
          {
            label: "Back to Datasets",
            href: paths.dashboard.develop,
            icon: "solar:arrow-left-linear",
          },
        ]}
      />
    </Box>
  );
}
