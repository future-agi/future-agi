import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import {
  Box,
  Stack,
  Typography,
  Pagination,
  CircularProgress,
  Collapse,
  Button,
} from "@mui/material";

import Iconify from "src/components/iconify";
import ScenarioTable from "./ScenarioTable";
import GroupedScenarioList from "./GroupedScenarioList";
import { TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import ScenarioBatchContainer from "./ScenarioBatchContainer";
import { useScenarioColumnWidths } from "./scenarioColumnWidths";
import {
  SCENARIO_BATCH_SOURCE,
  UNBATCHED_GROUP_ID,
  groupScenariosByBatch,
} from "./scenarioBatchUtils";
import { useEnvironmentVersions } from "src/api/simulate-environments/versions";
import {
  SCENARIOS_COPY,
  isArchived,
  scenarioBatch,
} from "./scenarios.constants";

import { LIFECYCLE_STATE, isRunnable } from "./lifecycleView";

const VERSION_ORIGIN_TO_BATCH_SOURCE = Object.freeze({
  authoring: SCENARIO_BATCH_SOURCE.DERIVED,
  extend: SCENARIO_BATCH_SOURCE.EXTEND,
  chat: SCENARIO_BATCH_SOURCE.CHAT,
  manual: SCENARIO_BATCH_SOURCE.MANUAL,
  nudge: SCENARIO_BATCH_SOURCE.REBUILD,
});

function buildYieldSummary(targetRows, onFilterNotProved) {
  const lifecycleRows = targetRows.filter(
    (row) => row.lifecycle && !isArchived(row),
  );
  if (lifecycleRows.length === 0) return null;
  return {
    runnableCount: lifecycleRows.filter((row) => isRunnable(row.lifecycle))
      .length,
    totalCount: lifecycleRows.length,
    notProvedCount: lifecycleRows.filter(
      (row) => row.lifecycle?.state === LIFECYCLE_STATE.DRAFT,
    ).length,
    onNotProvedClick: onFilterNotProved,
  };
}

/**
 * The Scenarios list body — table or list, one page at a time.
 *
 * Everything here is driven by one page of rows (from useScenarioPage, the
 * backend seam) and one predicate selection (useSelection). The header checkbox
 * only ever selects the visible page; the banner is the sole bridge to "all N
 * matching"; the pager is plain numbered buttons. When `showInspector` is set
 * (the ?scnDemo scale harness) a collapsible panel shows the exact list request
 * and the exact bulk payload, so the server-side contract is visible.
 */
export default function PagedScenarioViews({
  pageData,
  selection,
  env,
  view,
  hiddenGroupIds,
  onHideGroup,
  onEdit,
  onRemove,
  onToggleMustPass,
  onValidateRow,
  onArchiveRow,
  onFilterNotProved,
  mustPassDisabled,
  page,
  onPageChange,
  query,
  filters,
  suiteHasBatches = false,
  groupBy,
  showInspector,
  locked,
  editLocked,
  lockTooltip,
  rowHeight,
  isValidating,
  readout,
  onOpen,
}) {
  const [inspect, setInspect] = useState(false);
  const columnWidths = useScenarioColumnWidths();
  const [collapsedBatchIds, setCollapsedBatchIds] = useState(() => new Set());
  const toggleBatchOpen = (batchId) => {
    setCollapsedBatchIds((previous) => {
      const next = new Set(previous);
      if (next.has(batchId)) next.delete(batchId);
      else next.add(batchId);
      return next;
    });
  };
  const versions = useEnvironmentVersions(env?.id, {
    enabled: Boolean(env?.versioning?.enabled),
  });
  const batch = scenarioBatch(versions.data?.suite);
  const {
    rows,
    total,
    pageCount,
    limit,
    pageGroups,
    pageIds,
    loading,
    switching,
  } = pageData;
  // No rows for this search, filter or suite yet: show the spinner over an empty body, never the last answer.
  const pending = loading || switching;

  const shownGroups = pageGroups.filter((g) => !hiddenGroupIds.includes(g.id));
  const allHidden = shownGroups.length === 0 && pageGroups.length > 0;
  const isEmpty = shownGroups.length === 0;
  const [latchedBatchScope, setLatchedBatchScope] = useState(null);
  const batchScopeKey = `${env?.id ?? ""}:${batch?.version?.id ?? ""}`;
  const pageHasBatches = rows.some((row) => Boolean(row.batch));
  useEffect(() => {
    if (pageHasBatches && latchedBatchScope !== batchScopeKey) {
      setLatchedBatchScope(batchScopeKey);
    }
  }, [pageHasBatches, latchedBatchScope, batchScopeKey]);
  const envHasLatchedBatches = latchedBatchScope === batchScopeKey;
  const hasImportedProvenance = rows.some(
    (row) =>
      !row.batch &&
      (Boolean(row.provenanceSource) ||
        (Array.isArray(row.keywords) &&
          row.keywords.some(
            (keyword) =>
              typeof keyword === "string" && keyword.startsWith("from:"),
          ))),
  );
  const hasActiveFilters = Boolean(
    query?.trim() ||
      (filters &&
        Object.values(filters).some((value) =>
          Array.isArray(value)
            ? value.some(
                (item) => item !== undefined && item !== null && item !== "",
              )
            : value !== undefined && value !== null && value !== "",
        )),
  );
  const hasPerScenarioBatches =
    pageHasBatches ||
    (hasActiveFilters && envHasLatchedBatches) ||
    Boolean(suiteHasBatches) ||
    groupBy === "batch" ||
    hasImportedProvenance;
  const batchedGroups = hasPerScenarioBatches
    ? groupScenariosByBatch([
        // Grouping by a list field (sub-goals, tags) repeats a row in each of its groups; a batch counts it once.
        ...new Map(
          shownGroups
            .flatMap((section) => section.rows || [])
            .map((row) => [row.id, row]),
        ).values(),
      ])
    : [];

  // No rows yet (first load, failed or empty page) means no version header: its count would read 0.
  const shownBatch = rows.length > 0 ? batch : null;
  const versionLevelBatch =
    !hasPerScenarioBatches && shownBatch?.version
      ? {
          id: String(batch.version.id),
          label: batch.version.summary ?? "",
          source:
            VERSION_ORIGIN_TO_BATCH_SOURCE[batch.version.origin] ??
            SCENARIO_BATCH_SOURCE.DERIVED,
          version_label: batch.version.label,
          added_by: batch.version.createdBy
            ? { id: null, name: batch.version.createdBy, email: null }
            : null,
          added_at: batch.version.createdAt,
        }
      : null;

  // The rows live in a scroll box that fills the card, with the pager BELOW it.
  // Its size comes from the card, not the rows, so it — and the pager under
  // it — never changes between pages: the pager stays put under the cursor for
  // repeated Next clicks. A page change resets only THIS box to the top (so
  // page N opens at row 1); it never scrolls the page, so the pager doesn't move.
  const bounded = pageCount > 1;
  const scrollRef = useRef(null);
  useEffect(() => {
    if (bounded) scrollRef.current?.scrollTo?.({ top: 0 });
  }, [page, bounded]);
  // This box is the ONE scroll container for the table — both axes — so the
  // sticky column/group headers pin to it.
  const scrollSx = {
    flex: 1,
    minHeight: 0,
    overflow: "auto",
    containerType: "inline-size",
  };
  // As wide as the table, so batch rows and their lines span every column.
  const batchStackSx = { p: 0, width: "max-content", minWidth: "100%" };

  // Header checkbox toggles the whole page. When the page is already fully
  // selected via an escalated "all matching", un-checking clears the predicate.
  const onTogglePage = (checked) => {
    if (checked) selection.setPage(pageIds, true);
    else if (selection.mode === "all") selection.clear();
    else selection.setPage(pageIds, false);
  };

  const rangeStart = total === 0 ? 0 : page * limit + 1;
  const rangeEnd = Math.min(total, rangeStart + rows.length - 1);

  const listPayload = {
    search: query || undefined,
    filters,
    groupBy,
    page,
    limit,
  };
  const bulkPayload = selection.payload({
    search: query || undefined,
    filters,
  });

  return (
    <Box
      sx={{
        position: "relative",
        flex: 1,
        minHeight: 0,
        display: "flex",
        flexDirection: "column",
      }}
    >
      {/* The bulk-action bar isn't here — it takes over the toolbar row above
          (in ScenariosStep) while a selection is active, so acting on rows
          never shifts this table down. */}

      {/* Loading veil — a page fetch is a real round trip in the seam. */}
      {pending && (
        <Box
          sx={{
            position: "absolute",
            inset: 0,
            zIndex: 3,
            display: "grid",
            placeItems: "center",
            bgcolor: (t) => `${t.palette.background.paper}99`,
          }}
        >
          <CircularProgress size={22} />
        </Box>
      )}

      <Box ref={scrollRef} sx={scrollSx}>
        {pending && view === "table" ? (
          <ScenarioTable
            rows={[]}
            selection={selection}
            pageIds={[]}
            onTogglePage={onTogglePage}
            locked={locked}
            rowHeight={rowHeight}
            columnWidths={columnWidths}
          />
        ) : pending ? (
          <Box sx={{ minHeight: 160 }} />
        ) : isEmpty ? (
          <Box sx={{ px: 3, py: 6, textAlign: "center" }}>
            <Typography sx={{ typography: "s1", color: "text.subtitle" }}>
              {allHidden ? SCENARIOS_COPY.allHidden : SCENARIOS_COPY.noMatch}
            </Typography>
          </Box>
        ) : view === "table" && hasPerScenarioBatches ? (
          <Stack spacing={0} sx={batchStackSx}>
            <Box
              sx={{
                position: "sticky",
                top: 0,
                zIndex: 4,
                bgcolor: "background.paper",
              }}
            >
              <ScenarioTable
                  isBenchmark={Boolean(env?.benchmarkRelease)}
                headerOnly
                rows={rows}
                selection={selection}
                pageIds={pageIds}
                onTogglePage={onTogglePage}
                locked={locked}
                columnWidths={columnWidths}
              />
            </Box>
            {batchedGroups.map((batchGroup, index) => {
              const batchRowIds = new Set(batchGroup.rows.map((row) => row.id));
              const innerGroups = shownGroups
                .map((section) => ({
                  ...section,
                  totalInGroup: undefined,
                  rows: (section.rows || []).filter((row) =>
                    batchRowIds.has(row.id),
                  ),
                }))
                .filter((section) => section.rows.length > 0);
              const isServerBatchGrouped = groupBy === "batch";
              const serverBatchCount = isServerBatchGrouped
                ? pageData.groupCountsByKey?.[batchGroup.batch.id]
                : undefined;
              const hasFullBatchSlice =
                pageCount === 1 ||
                (typeof serverBatchCount === "number" &&
                  batchGroup.rows.length >= serverBatchCount);
              const batchScenarioCount =
                typeof serverBatchCount === "number"
                  ? Math.max(serverBatchCount, batchGroup.rows.length)
                  : batchGroup.rows.length;
              const showLatest =
                (isServerBatchGrouped || pageCount === 1) &&
                page === 0 &&
                index === 0 &&
                batchGroup.batch.id !== UNBATCHED_GROUP_ID;
              const yieldSummary =
                hasFullBatchSlice && !env?.benchmarkRelease
                  ? buildYieldSummary(batchGroup.rows, onFilterNotProved)
                  : null;
              const batchOpen = !collapsedBatchIds.has(batchGroup.batch.id);
              return (
                <ScenarioBatchContainer
                  key={batchGroup.batch.id}
                  batch={batchGroup.batch}
                  scenarioCount={batchScenarioCount}
                  countIsPartial={
                    !hasFullBatchSlice && typeof serverBatchCount !== "number"
                  }
                  latest={showLatest}
                  yieldSummary={yieldSummary}
                  open={batchOpen}
                  onToggle={() => toggleBatchOpen(batchGroup.batch.id)}
                >
                  <ScenarioTable
                  isBenchmark={Boolean(env?.benchmarkRelease)}
                    rows={batchGroup.rows}
                    groups={innerGroups}
                    onEdit={onEdit}
                    onRemove={onRemove}
                    onOpen={onOpen}
                    onHideGroup={onHideGroup}
                    onToggleMustPass={onToggleMustPass}
                    onValidateRow={onValidateRow}
                    onArchiveRow={onArchiveRow}
                    mustPassDisabled={mustPassDisabled}
                    selection={selection}
                    pageIds={pageIds}
                    onTogglePage={onTogglePage}
                    locked={locked}
                    editLocked={editLocked}
                    lockTooltip={lockTooltip}
                    rowHeight={rowHeight}
                    envId={env?.id}
                    batch={null}
                    total={batchScenarioCount}
                    isValidating={isValidating}
                    showHeader={false}
                    stickyTop={TABLE_HEADER_HEIGHT.default}
                    columnWidths={columnWidths}
                  />
                </ScenarioBatchContainer>
              );
            })}
          </Stack>
        ) : view === "table" ? (
          versionLevelBatch ? (
            <Stack spacing={0} sx={batchStackSx}>
              <Box
                sx={{
                  position: "sticky",
                  top: 0,
                  zIndex: 4,
                  bgcolor: "background.paper",
                }}
              >
                <ScenarioTable
                  isBenchmark={Boolean(env?.benchmarkRelease)}
                  headerOnly
                  rows={rows}
                  selection={selection}
                  pageIds={pageIds}
                  onTogglePage={onTogglePage}
                  locked={locked}
                  columnWidths={columnWidths}
                />
              </Box>
              <ScenarioBatchContainer
                batch={versionLevelBatch}
                scenarioCount={Math.max(total ?? 0, rows.length)}
                // `total` counts the listed rows, not what this version added (its label says that).
                countIsPartial
                latest={Boolean(batch?.latest)}
                yieldSummary={
                  pageCount === 1 && !env?.benchmarkRelease
                    ? buildYieldSummary(rows, onFilterNotProved)
                    : null
                }
              >
                <ScenarioTable
                  isBenchmark={Boolean(env?.benchmarkRelease)}
                  rows={rows}
                  groups={shownGroups}
                  onEdit={onEdit}
                  onRemove={onRemove}
                  onOpen={onOpen}
                  onHideGroup={onHideGroup}
                  onToggleMustPass={onToggleMustPass}
                  onValidateRow={onValidateRow}
                  onArchiveRow={onArchiveRow}
                  mustPassDisabled={mustPassDisabled}
                  selection={selection}
                  pageIds={pageIds}
                  onTogglePage={onTogglePage}
                  locked={locked}
                  editLocked={editLocked}
                  lockTooltip={lockTooltip}
                  rowHeight={rowHeight}
                  envId={env?.id}
                  worldSurface={env?.worldSurface || null}
                  batch={batch}
                  hideBatchRow
                  showHeader={false}
                  stickyTop={TABLE_HEADER_HEIGHT.default}
                  columnWidths={columnWidths}
                  total={total}
                  isValidating={isValidating}
                />
              </ScenarioBatchContainer>
            </Stack>
          ) : (
            <ScenarioTable
                  isBenchmark={Boolean(env?.benchmarkRelease)}
              rows={rows}
              groups={shownGroups}
              onEdit={onEdit}
              onRemove={onRemove}
              onOpen={onOpen}
              onHideGroup={onHideGroup}
              onToggleMustPass={onToggleMustPass}
              onValidateRow={onValidateRow}
              onArchiveRow={onArchiveRow}
              mustPassDisabled={mustPassDisabled}
              selection={selection}
              pageIds={pageIds}
              onTogglePage={onTogglePage}
              locked={locked}
              editLocked={editLocked}
              lockTooltip={lockTooltip}
              rowHeight={rowHeight}
              envId={env?.id}
              worldSurface={env?.worldSurface || null}
              batch={shownBatch}
              total={total}
              isValidating={isValidating}
            />
          )
        ) : (
          <GroupedScenarioList
            groups={shownGroups}
            env={env}
            onEdit={onEdit}
            onRemove={onRemove}
            onHideGroup={onHideGroup}
            selection={selection}
            locked={locked}
            editLocked={editLocked}
            lockTooltip={lockTooltip}
            isValidating={isValidating}
          />
        )}
      </Box>

      {/* Footer: what a search/filter/hidden group narrowed the suite to, with
          its reset, then the page range and pager. Numbered buttons: one
          deterministic request per page. An unfiltered single page needs none
          of it. */}
      {(pageCount > 1 || readout) && (
        <Stack
          direction="row"
          alignItems="center"
          flexWrap="wrap"
          gap={1}
          sx={{
            px: 2,
            py: 1,
            minHeight: 44,
            borderTop: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          {readout && <FilterReadout {...readout} pending={pending} />}
          {!pending && pageCount > 1 && (
            <Typography
              sx={{
                typography: "s3",
                color: "text.subtitle",
                fontVariantNumeric: "tabular-nums",
              }}
            >
              Showing {rangeStart.toLocaleString()}–{rangeEnd.toLocaleString()}{" "}
              of {total.toLocaleString()}
            </Typography>
          )}
          {!pending && pageCount > 1 && (
            <Pagination
              sx={{ ml: "auto" }}
              size="small"
              shape="rounded"
              count={pageCount}
              page={page + 1}
              onChange={(_, p) => onPageChange(p - 1)}
              siblingCount={1}
              boundaryCount={1}
            />
          )}
        </Stack>
      )}

      {/* Scale-harness inspector (?scnDemo) — the server contract made visible. */}
      {showInspector && (
        <Box sx={{ px: 2, pb: 1.5, flexShrink: 0 }}>
          <Button
            size="small"
            variant="text"
            color="inherit"
            onClick={() => setInspect((v) => !v)}
            startIcon={
              <Iconify
                icon={
                  inspect
                    ? "solar:alt-arrow-down-linear"
                    : "solar:alt-arrow-right-linear"
                }
                width={13}
              />
            }
          >
            Backend calls (POC)
          </Button>
          <Collapse in={inspect}>
            <Box
              sx={{
                p: 1.5,
                borderRadius: 1,
                bgcolor: "background.neutral",
                border: "1px solid",
                borderColor: "divider",
              }}
            >
              <Typography
                sx={{ typography: "s3", color: "text.subtitle", mb: 0.5 }}
              >
                GET /scenarios - one request per page
              </Typography>
              <Box
                component="pre"
                sx={{
                  m: 0,
                  mb: 1.5,
                  typography: "s3",
                  fontFamily: "ui-monospace, Menlo, monospace",
                  whiteSpace: "pre-wrap",
                  color: "text.secondary",
                }}
              >
                {JSON.stringify(listPayload, null, 2)}
              </Box>
              <Typography
                sx={{ typography: "s3", color: "text.subtitle", mb: 0.5 }}
              >
                POST /scenarios/bulk-delete -{" "}
                {selection.mode === "all"
                  ? "by predicate + exclusions"
                  : "by id list"}
              </Typography>
              <Box
                component="pre"
                sx={{
                  m: 0,
                  typography: "s3",
                  fontFamily: "ui-monospace, Menlo, monospace",
                  whiteSpace: "pre-wrap",
                  color: "text.secondary",
                }}
              >
                {JSON.stringify(bulkPayload, null, 2)}
              </Box>
            </Box>
          </Collapse>
        </Box>
      )}
    </Box>
  );
}

PagedScenarioViews.propTypes = {
  pageData: PropTypes.object.isRequired,
  selection: PropTypes.object.isRequired,
  env: PropTypes.object,
  view: PropTypes.oneOf(["table", "list"]).isRequired,
  hiddenGroupIds: PropTypes.arrayOf(PropTypes.string).isRequired,
  onHideGroup: PropTypes.func.isRequired,
  onEdit: PropTypes.func.isRequired,
  onRemove: PropTypes.func.isRequired,
  onToggleMustPass: PropTypes.func,
  onValidateRow: PropTypes.func,
  onArchiveRow: PropTypes.func,
  onFilterNotProved: PropTypes.func,
  mustPassDisabled: PropTypes.bool,
  page: PropTypes.number.isRequired,
  onPageChange: PropTypes.func.isRequired,
  query: PropTypes.string,
  filters: PropTypes.object,
  suiteHasBatches: PropTypes.bool,
  groupBy: PropTypes.string,
  showInspector: PropTypes.bool,
  locked: PropTypes.bool,
  editLocked: PropTypes.bool,
  lockTooltip: PropTypes.string,
  rowHeight: PropTypes.string,
  // (row) => whether a running validation is proving it.
  isValidating: PropTypes.func,
  onOpen: PropTypes.func,
  // Set while a search, filter or hidden group narrows the list.
  readout: PropTypes.shape({
    shown: PropTypes.number,
    total: PropTypes.number,
    hiddenCount: PropTypes.number,
    onShowAll: PropTypes.func.isRequired,
    onClear: PropTypes.func,
  }),
};

// Restore hidden groups without changing the active search or filters.
function FilterReadout({
  shown,
  total,
  hiddenCount = 0,
  onShowAll,
  onClear,
  pending = false,
}) {
  const hiddenSuffix =
    hiddenCount > 0
      ? ` · ${hiddenCount} group${hiddenCount === 1 ? "" : "s"} hidden`
      : "";
  return (
    <Stack direction="row" alignItems="center" spacing={0.5}>
      {!pending && (
        <Typography
          sx={{
            typography: "s3",
            color: "text.subtitle",
            whiteSpace: "nowrap",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {`${shown} of ${total} ${total === 1 ? "scenario" : "scenarios"}${hiddenSuffix}`}
        </Typography>
      )}
      {hiddenCount > 0 && (
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={onShowAll}
        >
          {SCENARIOS_COPY.showAll}
        </Button>
      )}
      {onClear && (
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={onClear}
        >
          {SCENARIOS_COPY.clearLabel}
        </Button>
      )}
    </Stack>
  );
}
FilterReadout.propTypes = {
  shown: PropTypes.number,
  total: PropTypes.number,
  hiddenCount: PropTypes.number,
  onShowAll: PropTypes.func.isRequired,
  onClear: PropTypes.func,
  pending: PropTypes.bool,
};
