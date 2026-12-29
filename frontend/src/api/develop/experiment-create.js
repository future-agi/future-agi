// Reads and writes of the New / Edit experiment drawer (PRODUCT-SPEC §3.8).
// Versions (N1) and splits (N6) are uncontracted prototype endpoints; the
// rest are existing endpoints with additive fields.
import { useEffect, useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { absentTemplateOf } from "src/launch/absentPathGuard";
import { SHOW_UNRELEASED_PARTS, isLaunchBuild } from "src/launch/launchSwitch";
import { tableRequestFor } from "src/sections/develop-detail/DataTab/Versions/versionedSource";
import { useCreateAdmission } from "src/sections/develop-detail/Experiment/useCreateAdmission";
import { VERSION_LIST_LIMIT } from "src/sections/develop-detail/Experiment/datasetVersionChoice";

const SAMPLE_PAGE_SIZE = 50;

const NO_VERSIONS = Object.freeze([]);

// Module-level select so TanStack Query keeps one function across renders
// (OME-900). The reply is checked in queryFn, so this never throws.
const selectDatasetVersions = (res) => {
  const versions = res?.data?.result?.versions;
  return Array.isArray(versions) && versions.length ? versions : NO_VERSIONS;
};

/** suggest-name -> { suggested_name, next_ordinal }. */
export function useExperimentNameSuggestion(
  datasetId,
  { enabled = true } = {},
) {
  return useQuery({
    queryKey: ["experiment-suggested-name", datasetId],
    queryFn: () =>
      axios.get(endpoints.develop.experiment.suggestName(datasetId)),
    select: (res) => {
      const r = res?.data?.result ?? {};
      return {
        suggestedName: r.suggested_name ?? r.suggestedName ?? "",
        nextOrdinal: r.next_ordinal ?? r.nextOrdinal ?? null,
      };
    },
    enabled: Boolean(datasetId) && enabled,
    staleTime: 0,
  });
}

/** validate-name -> true when the name is free on the dataset. */
export function useExperimentNameCheck(
  datasetId,
  name,
  { enabled = true } = {},
) {
  const trimmed = String(name ?? "").trim();
  return useQuery({
    queryKey: ["experiment-validate-name", datasetId, trimmed],
    queryFn: () =>
      axios.get(endpoints.develop.experiment.validateName, {
        params: { dataset_id: datasetId, name: trimmed },
      }),
    select: (res) => {
      const r = res?.data?.result ?? {};
      return r.is_valid ?? r.isValid ?? true;
    },
    enabled: Boolean(datasetId && trimmed) && enabled,
    staleTime: 10_000,
  });
}

/**
 * N1 · dataset versions, newest first, at most VERSION_LIST_LIMIT. `meta`
 * goes to the query (`errorHandled` when the caller shows the failure).
 */
export function useExperimentDatasetVersions(
  datasetId,
  { enabled = true, meta } = {},
) {
  // `held`: this build refuses the version list (absent-path guard), so the
  // picker says "Not available in this release" instead of waiting. The
  // guard is installed only when unreleased parts are hidden
  // (installAbsentPathGuard); with them shown the list is read.
  const held =
    Boolean(datasetId) &&
    isLaunchBuild() &&
    !SHOW_UNRELEASED_PARTS &&
    Boolean(absentTemplateOf(endpoints.develop.versions.list(datasetId)));
  const q = useQuery({
    // Its own cache entry, under the Data tab's key (dataset-versions.js):
    // the Data tab never reads the wizard's list, and refreshing the Data
    // tab's key after a version save refreshes this one too.
    queryKey: ["develop", "dataset-versions", datasetId, "experiment-wizard"],
    queryFn: async () => {
      const res = await axios.get(endpoints.develop.versions.list(datasetId), {
        params: { limit: VERSION_LIST_LIMIT },
      });
      // A failed or malformed reply is an error, never empty history. It is
      // thrown here, once per fetch, not in select: a select that throws gives
      // a new error on every render and loops Run experiment (OME-900).
      if (
        res?.data?.status !== true ||
        !Array.isArray(res?.data?.result?.versions)
      ) {
        throw new Error("Dataset version history could not be loaded.");
      }
      return res;
    },
    meta,
    select: selectDatasetVersions,
    // Optional history must not block setup against the dataset's current rows.
    enabled: Boolean(datasetId) && enabled && !held,
  });
  return { ...q, held };
}

/**
 * The version lists the wizard reads. A launch build runs the dataset's
 * current rows by default: the server copies them when the experiment is
 * created and keeps that copy as the experiment's own version. The server's
 * earlier versions have no numbers, so they are listed apart on the Data
 * step (`savedVersions`), where one can be picked to run on its rows (the
 * create copies that version instead).
 */
export function wizardVersionsOf(list, launch = isLaunchBuild()) {
  const all = Array.isArray(list) ? list : NO_VERSIONS;
  return launch
    ? { versions: NO_VERSIONS, savedVersions: all, runsCurrentRows: true }
    : { versions: all, savedVersions: NO_VERSIONS, runsCurrentRows: false };
}

/** N6 · splits of the dataset with their row counts. */
export function useExperimentDatasetSplits(datasetId, { enabled = true } = {}) {
  return useQuery({
    queryKey: ["develop", "dataset-splits", datasetId],
    queryFn: () => axios.get(endpoints.develop.splits.list(datasetId)),
    select: (res) => ({
      splits: res?.data?.result?.splits ?? [],
      noSplitCount: res?.data?.result?.no_split_count ?? 0,
    }),
    enabled: Boolean(datasetId) && enabled,
  });
}

/** The `system:splits` grid filter (CONTRACT rule 5). */
export const splitsFilter = (splitIds = []) =>
  splitIds.length
    ? [
        {
          column_id: "system:splits",
          filter_config: {
            filter_type: "categorical",
            filter_op: "in",
            filter_value: splitIds,
          },
        },
      ]
    : [];

/**
 * First rows of the chosen version and splits: raw column_config (with
 * `role`), rows for the sample picker and the example count.
 */
export function useExperimentSampleTable(
  {
    datasetId,
    versionId,
    versionNumber,
    isLatest,
    historical = false,
    splitIds = [],
  },
  { enabled = true } = {},
) {
  const { url, params } = tableRequestFor({
    datasetId,
    versionNumber: isLatest || historical ? null : versionNumber,
    versionId: isLatest || historical ? null : versionId,
    compare: "none",
    params: {
      filters: JSON.stringify(splitsFilter(splitIds)),
      page_size: SAMPLE_PAGE_SIZE,
      current_page_index: 0,
    },
  });
  return useQuery({
    queryKey: [
      "experiment-create",
      "sample-table",
      datasetId,
      historical ? `saved:${versionId}` : isLatest ? "latest" : versionId,
      [...splitIds].sort().join(","),
    ],
    queryFn: () =>
      axios.get(
        historical
          ? endpoints.develop.versions.table(datasetId, versionId)
          : url,
        { params: historical ? { ...params, compare: "none" } : params },
      ),
    select: (res) => {
      const r = res?.data?.result ?? {};
      return {
        columns: r.column_config ?? [],
        rows: r.table ?? [],
        total: r.metadata?.total_rows ?? null,
        // How many there will be, only while more rows are on their way.
        expected: r.metadata?.expected_rows ?? null,
        datasetName: r.metadata?.dataset_name ?? null,
      };
    },
    refetchInterval: (query) =>
      query.state.data?.data?.result?.metadata?.expected_rows != null
        ? 5000
        : false,
    enabled: Boolean(datasetId) && enabled,
    // A pending/refused selection must never show the previous version's rows.
    placeholderData: undefined,
    meta: historical ? { errorHandled: true } : undefined,
  });
}

/** get_evals_list (user evals on the dataset, with the additive fields). */
export function useDatasetEvalsForExperiment(
  datasetId,
  { enabled = true } = {},
) {
  return useQuery({
    queryKey: ["experiment-create", "dataset-evals", datasetId],
    queryFn: () =>
      axios.get(endpoints.develop.eval.getEvalsList(datasetId), {
        params: { eval_type: "user" },
      }),
    select: (res) => res?.data?.result?.evals ?? [],
    enabled: Boolean(datasetId) && enabled,
    staleTime: 0,
  });
}

/**
 * Create response: the object of PRODUCT-SPEC §6.1, or the legacy string
 * "Experiment created successfully. experiment_id=<uuid>".
 */
export function parseCreateResponse(res) {
  const r = res?.data?.result;
  if (r && typeof r === "object")
    return {
      experimentId: r.experiment_id ?? null,
      ordinal: r.experiment_ordinal ?? null,
      examples: r.examples ?? null,
      runs: r.runs ?? [],
    };
  const m = /experiment_id=([0-9a-f-]{36})/i.exec(String(r ?? ""));
  return {
    experimentId: m?.[1] ?? null,
    ordinal: null,
    examples: null,
    runs: [],
  };
}

/** POST experiments/v2/. */
export const useCreateExperiment = (options = {}) =>
  useCreateAdmission(
    (body) => axios.post(endpoints.develop.experiment.create(), body),
    options,
  );

const previewCache = new Map();

export const readPreview = (res) => {
  // The server nests the counts under `carry_over`.
  const r = res?.data?.result?.carry_over ?? res?.data?.result ?? {};
  const variants = (r.variants ?? []).map((v) => ({
    variantId: v.variant_id ?? null,
    carried: Number(v.carried) || 0,
    toRun: Number(v.to_run) || 0,
    reason: v.reason ?? null,
  }));
  // The server's totals add up every run's rows; the form speaks of rows, so
  // with several runs it reads the most rows any one of them carries or runs.
  const rows = (key, total) =>
    variants.length ? Math.max(0, ...variants.map((v) => v[key])) : total;
  return {
    carried: rows("carried", Number(r.carried) || 0),
    toRun: rows("toRun", Number(r.to_run) || 0),
    variants,
  };
};

/**
 * POST experiments/v2/carry-over-preview/: `{carried, toRun, variants}`, the
 * server's count of rows a Start from carries over unchanged. Reads only.
 * One request per distinct body, shared by every reader (the footer, Review,
 * the toggle), so it needs no query client.
 * @returns {{preview: object|null, failed: boolean}}
 */
export const useCarryOverPreview = (body, { enabled = true } = {}) => {
  const key = enabled && body?.dataset_id ? JSON.stringify(body) : null;
  const [state, setState] = useState({
    key: null,
    preview: null,
    failed: false,
  });
  useEffect(() => {
    if (!key) return undefined;
    let live = true;
    let entry = previewCache.get(key);
    if (!entry) {
      entry = axios
        .post(endpoints.develop.experiment.carryOverPreview(), JSON.parse(key))
        .then(readPreview);
      previewCache.set(key, entry);
      // A failed count is asked again next time, not remembered.
      entry.catch(() => previewCache.delete(key));
    }
    entry.then(
      (preview) => live && setState({ key, preview, failed: false }),
      () => live && setState({ key, preview: null, failed: true }),
    );
    return () => {
      live = false;
    };
  }, [key]);
  // An answer for an older body is not the answer for this one.
  return state.key === key && key
    ? { preview: state.preview, failed: state.failed }
    : { preview: null, failed: false };
};

/** PUT experiments/v2/{id}/ (one call; the backend re-runs what changed). */
export const useUpdateExperiment = (experimentId, options = {}) =>
  useMutation({
    mutationFn: (body) =>
      axios.put(endpoints.develop.experiment.update(experimentId), body),
    ...options,
  });

/**
 * `Test on Row N`: POST eval-playground with the row as context.
 * vars: { templateId, model, mapping, datasetId, rowId, output }
 */
export const useTestEvalOnRow = (options = {}) =>
  useMutation({
    mutationFn: ({
      templateId,
      model,
      mapping,
      columnMapping,
      threshold,
      outputType,
      datasetId,
      rowId,
      output,
      decision,
      instructions,
    }) =>
      axios.post(endpoints.develop.eval.evalPlayground, {
        template_id: templateId,
        model: model || "turing_large",
        error_localizer: false,
        // The card's edited pass bar and output type: Test scores like the
        // run will (same scorer, same threshold, same judge).
        config: {
          mapping: mapping ?? {},
          ...(threshold != null ? { threshold } : {}),
          ...(outputType ? { output_type: outputType } : {}),
          // W1: a decision-model judge's question (model, format, labels)
          // and its instructions: the eval's prompt as the editor saved it.
          ...(decision ? { decision } : {}),
          ...(decision && instructions ? { rule_prompt: instructions } : {}),
        },
        row_context: {
          source: "experiment_create",
          dataset_id: datasetId,
          row_id: rowId,
          output,
          ...(columnMapping ? { column_mapping: columnMapping } : {}),
        },
      }),
    ...options,
  });
