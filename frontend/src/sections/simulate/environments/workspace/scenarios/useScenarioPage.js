import { useEffect, useMemo, useRef } from "react";

import { useHarnessScenarios } from "src/api/simulate-environments/scenariosHooks";
import { getApiErrorStatus } from "src/utils/apiError";
import { selectableRowIds } from "./scenarios.constants";
import { ageGroupLabel } from "./personaLabels";

/**
 * The server-pagination seam.
 *
 * The list is read one page at a time from the harness scenarios endpoint via
 * useHarnessScenarios; search, filters, grouping and page are all query params,
 * so the server does the filtering, grouping, counting and searching and this
 * hook just reshapes the answer for the views. keepPreviousData holds the
 * current page on screen through a page/filter change, so only the very first
 * load shows the loading state.
 *
 * The return contract the views render against:
 *   rows        — this page of scenarios (mapped shape)
 *   total       — count of ALL rows matching the query (drives "select all N")
 *   pageCount   — total pages for the current query
 *   groupCounts — { [groupName]: whole-suite total } for the group headers
 *   pageGroups  — this page split into its consecutive group runs
 *   pageIds     — the visible row ids
 *   fields / groupings / groupBy / scenarioEditing / levelLabels: from the server response
 */
export const PAGE_SIZE = 25;
const EMPTY_LABELS = {};
const EMPTY_FIELDS = [];

export default function useScenarioPage({
  jobId,
  search,
  filters,
  groupBy,
  ordering,
  page = 0,
  pageSize = PAGE_SIZE,
} = {}) {
  const query = useHarnessScenarios({
    jobId,
    page,
    pageSize,
    search,
    groupBy,
    ordering,
    filters,
  });
  // keepPreviousData expires on error. Keep the last page visible while Retry
  // targets the failed request. A missing page still needs the deletion clamp.
  const lastPage = useRef(null);
  useEffect(() => {
    if (query.data && !query.isPlaceholderData) {
      lastPage.current = { jobId, page, data: query.data };
    }
  }, [jobId, page, query.data, query.isPlaceholderData]);
  const isNotFound = getApiErrorStatus(query.error) === 404;
  const pageGone = page > 0 && query.isError && isNotFound;
  const previous =
    query.isError &&
    !query.data &&
    !isNotFound &&
    lastPage.current?.jobId === jobId
      ? lastPage.current
      : null;
  // A failed refetch keeps its old rows, so a page that is gone drops them here.
  const data = pageGone ? undefined : previous?.data ?? query.data;
  // keepPreviousData keeps a page change on screen; a new search, filter,
  // suite or grouping has no rows yet, so the views show the loading spinner instead.
  const listKey = JSON.stringify([search, filters, groupBy, ordering]);
  const settledKey = useRef(null);
  if (query.data && !query.isPlaceholderData) settledKey.current = listKey;
  const switching = query.isPlaceholderData && settledKey.current !== listKey;

  const rows = useMemo(() => data?.rows ?? [], [data]);
  const groups = useMemo(() => data?.groups ?? [], [data]);
  const total = data?.total ?? 0;
  const pageCount = data?.pageCount ?? 1;
  const appliedGroupBy = data?.groupBy ?? "";
  const groupings = data?.groupings ?? [];
  const fields = data?.fields ?? [];
  const scenarioEditing = data?.scenarioEditing ?? null;
  const levelLabels = data?.levelLabels ?? EMPTY_LABELS;

  // Whole-suite total per section name, so a header reads "240 scenarios" even
  // when the page holds only a slice of that group.
  const groupCounts = useMemo(
    () => Object.fromEntries(groups.map((group) => [group.name, group.total])),
    [groups],
  );

  const groupCountsByKey = useMemo(
    () =>
      Object.fromEntries(
        groups
          .filter(
            (group) =>
              typeof group.key === "string" &&
              group.key.length > 0 &&
              typeof group.total === "number",
          )
          .map((group) => [group.key, group.total]),
      ),
    [groups],
  );

  // The page split into the group runs the server ordered it into: a new
  // section wherever a row's `group` differs from the row above it. Ungrouped
  // is a single label-less section.
  const pageGroups = useMemo(() => {
    if (!appliedGroupBy) return [{ id: "all", label: null, rows }];
    const out = [];
    for (const row of rows) {
      const name = row.group ?? "";
      const last = out[out.length - 1];
      if (last && last.name === name) last.rows.push(row);
      else {
        const label =
          appliedGroupBy === "age"
            ? ageGroupLabel(name)
            : levelLabels[name] ?? name;
        out.push({ id: `${appliedGroupBy}:${name}`, name, label, rows: [row] });
      }
    }
    return out.map((g) => ({
      ...g,
      totalInGroup: groupCounts[g.name] ?? g.rows.length,
    }));
  }, [rows, appliedGroupBy, groupCounts, levelLabels]);

  // Rows only the unsaved changes add can't be selected, so the page's
  // header checkbox leaves them out.
  const pageIds = useMemo(() => selectableRowIds(rows), [rows]);

  return {
    rows,
    total,
    pageCount,
    displayedPage: previous?.page ?? page,
    limit: pageSize,
    loading: query.isPending,
    switching,
    isError: query.isError,
    refetch: query.refetch,
    error: query.error,
    groupCounts,
    groupCountsByKey,
    pageGroups,
    pageIds,
    fields,
    groupings,
    groupBy: appliedGroupBy,
    scenarioEditing,
    levelLabels,
    // Lifecycle counts over the whole suite; null on an environment that is not versioned.
    proofCounts: data?.proofCounts ?? null,
    mustPassSummary: data?.mustPassSummary ?? null,
    qualityReviewCounts: data?.qualityReviewCounts ?? null,
    privateFields: data?.privateFields ?? EMPTY_FIELDS,
  };
}
