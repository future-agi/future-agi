import { Box, CircularProgress, Link, Tooltip, Typography } from "@mui/material";
import { endpoints } from "src/utils/axios";
import { isDevelopEndpointOffered } from "src/sections/develop-detail/DataTab/dataAccessGate";
import PropTypes from "prop-types";
import React, { useCallback, useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import {
  getDatasetQueryKey,
  getDatasetQueryOptions,
} from "src/api/develop/develop-detail";
import {
  latestOf,
  useDatasetVersions,
  versionByNumber,
} from "src/api/develop/dataset-versions";
import {
  useSavedRowsShown,
  versionedQueryOptions,
} from "./Versions/versionedSource";
import { asOfFooterCounts } from "./asOfFooterCounts";
import { summarizeRunningColumns } from "./runningColumnStatus";
import { useDevelopDetailContext } from "../Context/DevelopDetailContext";
import { useDevelopSelectedRowsStoreShallow } from "../states";
import { useChangeSetStore } from "./Versions/changeSetStore";
import { selectedCount } from "./DataGrid/selectionRows";
import { dataFooterParts } from "./DataGrid/dataHelp";
import { useDataGridView } from "./DataGrid/useDataGridView";
import { useDatasetKind } from "src/sections/common/Datasets/datasetKind";
import { fmtCount } from "src/sections/common/format/fmt";
import { statusColors } from "src/utils/runStatus";
import Term from "src/sections/common/ux/Term";
import CollabFooterLinks from "src/sections/common/Collab/CollabFooterLinks";
import { useBeforeUnload } from "src/hooks/useBeforeUnload";
import {
  retryFailedCellWrites,
  useCellWriteQueueStatus,
} from "./cellWriteQueue";

const RunningColumnsStatusBadge = ({ runningStatus }) => {
  if (!runningStatus) return null;

  return (
    <Tooltip title={runningStatus.tooltip} arrow>
      <Box
        component="span"
        role="status"
        aria-live="polite"
        data-testid="dataset-running-columns-status"
        sx={(theme) => {
          const colors = statusColors(theme, runningStatus.role);
          return {
            ml: 1,
            px: 0.75,
            py: 0.125,
            display: "inline-flex",
            alignItems: "center",
            gap: 0.5,
            flexShrink: 0,
            borderRadius: 1,
            border: "1px solid",
            borderColor: colors.border,
            bgcolor: colors.bg,
            color: colors.fg,
          };
        }}
      >
        {runningStatus.isQueuedOnly ? (
          <Box
            component="span"
            aria-hidden="true"
            sx={{
              width: 7,
              height: 7,
              borderRadius: "50%",
              border: "1.5px solid currentColor",
              flexShrink: 0,
            }}
          />
        ) : (
          <CircularProgress
            size={11}
            thickness={5}
            aria-hidden="true"
            sx={{ color: "inherit", flexShrink: 0 }}
          />
        )}
        <Typography
          component="span"
          typography="s2"
          noWrap
          sx={{ color: "inherit", fontVariantNumeric: "tabular-nums" }}
        >
          {runningStatus.label}
        </Typography>
      </Box>
    </Tooltip>
  );
};

RunningColumnsStatusBadge.propTypes = {
  runningStatus: PropTypes.shape({
    isQueuedOnly: PropTypes.bool,
    label: PropTypes.string.isRequired,
    role: PropTypes.string.isRequired,
    tooltip: PropTypes.string.isRequired,
  }),
};

const editWord = (n) => `${n} edit${n === 1 ? "" : "s"}`;

const CellSaveStatusBadge = ({ datasetId, saveStatus }) => {
  const {
    pendingCount,
    queuedCount,
    retryingCount,
    failedCount,
    rateLimited,
  } = saveStatus;

  const showBadge =
    failedCount > 0 ||
    rateLimited ||
    retryingCount > 0 ||
    queuedCount > 0 ||
    pendingCount > 1;
  if (!showBadge) return null;

  const role =
    failedCount > 0
      ? "danger"
      : rateLimited || retryingCount > 0
        ? "warning"
        : "info";

  let label;
  let tooltip;
  if (failedCount > 0) {
    label = `${editWord(failedCount)} not saved`;
    tooltip =
      "Your typed values were kept in the grid. Click Retry to save them.";
  } else if (rateLimited) {
    label = `Rate limited · retrying ${editWord(pendingCount)}`;
    tooltip =
      "Saving is paused briefly to stay under rate limits. Your edits are kept and will retry automatically.";
  } else if (retryingCount > 0) {
    label = `Retrying ${editWord(pendingCount)}`;
    tooltip =
      "Temporary save error. Your edits are kept and will retry automatically.";
  } else {
    label = `Saving ${editWord(pendingCount)}`;
    tooltip = "Edits are queued and saved at a safe pace.";
  }

  return (
    <Tooltip title={tooltip} arrow>
      <Box
        component="span"
        role="status"
        aria-live="polite"
        data-testid="dataset-cell-save-status"
        sx={(theme) => {
          const colors = statusColors(theme, role);
          return {
            ml: 1,
            px: 0.75,
            py: 0.125,
            display: "inline-flex",
            alignItems: "center",
            gap: 0.5,
            flexShrink: 0,
            borderRadius: 1,
            border: "1px solid",
            borderColor: colors.border,
            bgcolor: colors.bg,
            color: colors.fg,
          };
        }}
      >
        {failedCount === 0 ? (
          <CircularProgress
            size={11}
            thickness={5}
            aria-hidden="true"
            sx={{ color: "inherit", flexShrink: 0 }}
          />
        ) : null}
        <Typography
          component="span"
          typography="s2"
          noWrap
          sx={{ color: "inherit", fontVariantNumeric: "tabular-nums" }}
        >
          {label}
        </Typography>
        {failedCount > 0 ? (
          <Link
            component="button"
            type="button"
            typography="s2"
            color="inherit"
            underline="always"
            onClick={() => retryFailedCellWrites(datasetId)}
            sx={{ verticalAlign: "baseline", fontWeight: 600 }}
          >
            Retry
          </Link>
        ) : null}
      </Box>
    </Tooltip>
  );
};

CellSaveStatusBadge.propTypes = {
  datasetId: PropTypes.string,
  saveStatus: PropTypes.shape({
    pendingCount: PropTypes.number,
    queuedCount: PropTypes.number,
    retryingCount: PropTypes.number,
    failedCount: PropTypes.number,
    rateLimited: PropTypes.bool,
  }).isRequired,
};

/**
 * AG Grid sizes a status-bar section to its content and clips whatever
 * spills past the bar. Bounding the footer by the bar lets the summary on
 * the left ellipsize before the collaboration links on the right are cut.
 * Returns `[ref, maxWidth]` (`null` until measured).
 */
function useFitToStatusBar() {
  const [node, setNode] = useState(null);
  const [maxWidth, setMaxWidth] = useState(null);
  useEffect(() => {
    const bar = node?.closest?.(".ag-status-bar");
    if (!bar || typeof ResizeObserver === "undefined") return undefined;
    const measure = () => {
      const pad = parseFloat(window.getComputedStyle(bar).paddingRight) || 0;
      const room =
        bar.getBoundingClientRect().right -
        pad -
        node.getBoundingClientRect().left;
      setMaxWidth(room > 0 ? Math.floor(room) : null);
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(bar);
    return () => observer.disconnect();
  }, [node]);
  return [setNode, maxWidth];
}

/**
 * Grid status bar. Versioned dataset grid (G11 + one view A1-09): the
 * help line folded in, no extra row above the grid —
 * `30 tasks · each has an input, an expected result and a start state ·
 *  3 fail at least one check · v2` (the failed count turns on Failed
 * only; `check` is a glossary Term). Scenario grids keep the classic
 * "Showing Rows: n / Total Rows: m".
 */
const DataTabStatusBar = ({ datasetId, versioned = false }) => {
  const [loadedRows, setLoadedRows] = useState(0);
  const [totalRows, setTotalRows] = useState(0);
  // Saved rows the grid shows. Kept in state: after Save version the total
  // (saved + pending) can stay the same while this moves, e.g. 24 + 6 → 30.
  const [filteredRows, setFilteredRows] = useState(null);
  const [isLoading, setIsLoading] = useState(true);
  const [fitRef, fitWidth] = useFitToStatusBar();
  const saveStatus = useCellWriteQueueStatus(datasetId);
  useBeforeUnload(saveStatus.pendingCount > 0 || saveStatus.failedCount > 0);
  const queryClient = useQueryClient();
  // Passive cache subscription to page-0 dataset detail so live running
  // prompt/eval column status updates immediately as polling writes updates.
  const { data: livePageData } = useQuery({
    ...getDatasetQueryOptions(datasetId, 0, [], [], ""),
    enabled: false,
  });
  // `?version=5` (read-only as-of view) labels the bar with that version.
  const [searchParams] = useSearchParams();
  const asOfVersion = Number(searchParams.get("version")) || null;
  const savedRowsShown = useSavedRowsShown(
    datasetId,
    searchParams.get("version"),
  );
  // Latest from the versions list (refetched after Save version); the
  // page-0 table read below can be an idle, stale cache entry.
  const { data: versions } = useDatasetVersions(
    versioned && isDevelopEndpointOffered(endpoints?.develop?.versions?.list)
      ? datasetId
      : undefined,
  );
  const { selectAll, toggledNodes } = useDevelopSelectedRowsStoreShallow(
    (s) => ({
      selectAll: s.selectAll,
      toggledNodes: s.toggledNodes,
    }),
  );

  const { gridApi } = useDevelopDetailContext();
  const api = gridApi.current;
  const { kind } = useDatasetKind(versioned ? datasetId : undefined);
  const gridView = useDataGridView(datasetId);
  // Pending new rows (Add row / Duplicate) until a version saves them.
  const ops = useChangeSetStore((s) =>
    versioned ? s.sets[datasetId]?.ops ?? null : null,
  );
  const pendingRows = (ops ?? []).filter((o) => o.op === "add_row");
  const added = pendingRows.length;
  const pendingEdits = (ops ?? []).filter((o) => o.op === "update_cell");

  const getVisibleRowCount = useCallback(() => {
    if (!api) return 0;
    const lastDisplayedRow = api.getLastDisplayedRowIndex();
    return lastDisplayedRow + 1;
  }, [api]);

  const updateRowCount = useCallback(() => {
    if (!api) return;
    const context = api?.getGridOption?.("context");
    const total = context?.totalRowCount ?? api.getDisplayedRowCount();
    setTotalRows(total);
    setFilteredRows(context?.filteredRowCount ?? null);
    setLoadedRows(getVisibleRowCount());

    if (context?.totalRowCount !== undefined) {
      setIsLoading(false);
    }
  }, [api, getVisibleRowCount]);

  useEffect(() => {
    if (!api) return;

    // Initial update
    updateRowCount();

    // Listen to grid events that affect visible rows
    const events = [
      "modelUpdated", // Fires on data changes, filtering, sorting
      "bodyScroll", // Fires on scroll - gives real-time feedback
      "viewportChanged", // Fires when viewport changes
      "firstDataRendered", // Fires when first data is rendered
    ];

    events.forEach((event) => {
      api.addEventListener(event, updateRowCount);
    });

    // Subscribe to grid updates
    return () => {
      if (!api.isDestroyed()) {
        events.forEach((event) => {
          api.removeEventListener(event, updateRowCount);
        });
      }
    };
  }, [api, getVisibleRowCount, updateRowCount]);

  if (isLoading) {
    return (
      <Box sx={{ padding: 1, display: "flex", alignItems: "center", gap: 1 }}>
        <CellSaveStatusBadge datasetId={datasetId} saveStatus={saveStatus} />
      </Box>
    );
  }

  // Unfiltered size and version come from the page-0 table read (no filters).
  const baseResult =
    livePageData?.data?.result ??
    queryClient.getQueryData(getDatasetQueryKey(datasetId, 0, [], [], ""))?.data
      ?.result;
  const runningStatus = !asOfVersion
    ? summarizeRunningColumns(baseResult?.column_config)
    : null;

  if (!versioned) {
    return (
      <Box sx={{ padding: 1, display: "flex", alignItems: "center", gap: 1 }}>
        <span>
          Showing Rows: {loadedRows} / Total Rows: {totalRows || 0}
        </span>
        <RunningColumnsStatusBadge runningStatus={runningStatus} />
        <CellSaveStatusBadge datasetId={datasetId} saveStatus={saveStatus} />
      </Box>
    );
  }

  // v2.1 g8 (versions:as-of): `?version=N` counts that version's rows (its
  // N1 row_count, else its own unfiltered page-0 read), never latest's.
  const asOfRow = asOfVersion ? versionByNumber(versions, asOfVersion) : null;
  const asOfResult = asOfVersion
    ? queryClient.getQueryData(
        versionedQueryOptions(queryClient, datasetId, 0, [], [], "").queryKey,
      )?.data?.result
    : null;
  const base = baseResult?.metadata;
  const context = api?.getGridOption?.("context");
  const shown = filteredRows ?? context?.filteredRowCount ?? totalRows;
  const counts = asOfFooterCounts({
    asOfVersion,
    versionRowCount: asOfRow?.row_count,
    asOfTotal: asOfResult?.metadata?.total_rows,
    latestTotal: base?.total_rows,
    shown,
    totalRows,
  });
  const selected = selectedCount({ selectAll, toggledNodes, total: totalRows });

  // The help line is built from the same unfiltered read as the columns:
  // its loaded rows say which cells are empty (with pending edits applied).
  const source = asOfResult?.column_config ? asOfResult : baseResult;
  const parts = dataFooterParts({
    kind,
    total: counts.total,
    expected: asOfVersion ? null : base?.expected_rows,
    shown,
    columns: source?.column_config,
    rows: source?.table,
    rowsTotal: source?.metadata?.total_rows,
    edits: asOfVersion ? [] : pendingEdits,
    // The failed count describes the saved rows of latest; hide it while
    // Failed only is already on (the grid shows exactly those) and over the
    // rows a version saved (they hold no results to filter by).
    failedRows:
      gridView.failedOnly || savedRowsShown ? null : base?.counts?.failed_rows,
    selected,
    version: asOfVersion ?? latestOf(versions)?.number ?? base?.version?.number,
    added: asOfVersion ? 0 : added,
    pendingRows: asOfVersion ? [] : pendingRows,
  });
  const dot = (
    <Box component="span" sx={{ color: "text.disabled", px: 0.75 }}>
      ·
    </Box>
  );

  return (
    <Box
      ref={fitRef}
      data-testid="data-grid-footer"
      sx={{
        px: 1,
        py: 0.75,
        display: "flex",
        alignItems: "center",
        minWidth: 0,
        maxWidth: fitWidth ?? undefined,
      }}
    >
      <Typography
        typography="s2"
        color="text.secondary"
        noWrap
        sx={{ fontVariantNumeric: "tabular-nums", minWidth: 0 }}
      >
        {parts.count}
        {parts.each ? (
          <>
            {dot}
            {parts.each}
          </>
        ) : null}
        {parts.failed ? (
          <>
            {dot}
            <Link
              component="button"
              type="button"
              typography="s2"
              color="inherit"
              underline="always"
              onClick={() => gridView.setFailedOnly(true)}
              sx={{ verticalAlign: "baseline", textDecorationStyle: "dotted" }}
            >
              {fmtCount(parts.failed)} fail
            </Link>{" "}
            at least one <Term k="check">check</Term>
          </>
        ) : null}
        {parts.selected ? (
          <>
            {dot}
            {parts.selected}
          </>
        ) : null}
        {parts.version ? (
          <>
            {dot}
            {parts.version}
          </>
        ) : null}
      </Typography>
      <RunningColumnsStatusBadge runningStatus={runningStatus} />
      <CellSaveStatusBadge datasetId={datasetId} saveStatus={saveStatus} />
      <CollabFooterLinks
        datasetId={datasetId}
        // Saved rows can be narrowed to the rows named now, not to a live view.
        gridView={savedRowsShown ? { setRowIds: gridView.setRowIds } : gridView}
        selection={{ selectAll, toggledNodes, count: selected, api }}
      />
    </Box>
  );
};

DataTabStatusBar.propTypes = {
  api: PropTypes.object,
  context: PropTypes.object,
  datasetId: PropTypes.string,
  versioned: PropTypes.bool,
};

export default DataTabStatusBar;
