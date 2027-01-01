// the interface contract (the interface contract §7 C2): one leaderboard: its rule, its ranked runs, Edit,
// Copy link (opens this board in this browser), Delete. Rows are read again
// on every visit, so new matching runs appear. (L7c g1, the capability contract a: no
// Copy as API call: the real API serves no leaderboard route.)
import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Link as RouterLink,
  useLocation,
  useNavigate,
  useSearchParams,
} from "react-router-dom";
import {
  Alert,
  Box,
  Breadcrumbs,
  Button,
  Chip,
  IconButton,
  Link,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Stack,
  Typography,
} from "@mui/material";
import { styled } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import { dsTypography } from "src/theme/ds-tokens";
import ContentSkeleton from "src/components/content-skeleton";
import ConfirmDialog from "src/sections/common/ux/ConfirmDialog";
import UpdatedLine from "./UpdatedLine";
import {
  boardToast,
  dismissBoardToasts,
  useDismissToastsOnLeave,
} from "./boardToast";
import useIsPhone from "./useIsPhone";
import { copyToClipboard } from "src/utils/utils";
import { useTags } from "src/sections/common/Tags/useTags";
import LeaderboardEditor from "./LeaderboardEditor";
import { useBoardReadOnly } from "./useBoardReadOnly";
import LeaderboardTable from "./LeaderboardTable";
import { BestLegend, EditDatasetsButton } from "./BoardParts";
import { useHiddenDatasetNames } from "./seenDatasets";
import LeaderboardRunDrawer from "./LeaderboardRunDrawer";
import LeaderboardProvenance from "./LeaderboardProvenance";
import { downloadLeaderboardCsv } from "./leaderboardExport";
import { canCompareRuns, compareRunsHref } from "./runHref";
import { shareLinkOf } from "src/sections/experiment-detail/results/shareLink";
import { metricTitle } from "./metricDisplay";
import {
  isCustomView,
  leaderboardHref,
  leftOutText,
  orderWords,
  removedSourcesText,
  unavailableSourcesCopy,
  viewFromParams,
} from "./leaderboardModel";
import {
  boardErrorOf,
  useDeleteLeaderboard,
  useLeaderboard,
  useUpdateLeaderboard,
} from "./useLeaderboards";
import useCanEditLeaderboards, {
  VIEWER_LEADERBOARD_REASON,
} from "./useCanEditLeaderboards";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";

const BOARD_LINK_LABEL = "Copy link";

// Multiline outlined action button for long unavailable-dataset labels on narrow screens.
const WrappingActionButton = styled(Button)({
  maxWidth: "100%",
  height: "auto",
  minHeight: 28,
  paddingTop: 4,
  paddingBottom: 4,
  whiteSpace: "normal",
  overflowWrap: "anywhere",
  textAlign: "left",
});

export default function LeaderboardBoard({ id }) {
  const {
    data: board,
    isLoading,
    isError,
    error,
    refetch,
    dataUpdatedAt,
    isFetching,
  } = useLeaderboard(id);
  const { data: reg } = useTags();
  const tagsByName = useMemo(
    () => Object.fromEntries((reg?.tags ?? []).map((t) => [t.name, t])),
    [reg],
  );
  const readOnly = useBoardReadOnly();
  const [editOpen, setEditOpen] = useState(false);
  // Edit opens on Name; the banner's Edit datasets opens on Datasets.
  const [editFocus, setEditFocus] = useState("name");
  const openEdit = (focus = "name") => {
    setEditFocus(focus);
    setEditOpen(true);
  };
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [openRunId, setOpenRunId] = useState(null);
  const [selectedRunIds, setSelectedRunIds] = useState([]);
  const [menuAnchor, setMenuAnchor] = useState(null);
  const [copied, setCopied] = useState(false);
  useEffect(() => {
    if (!copied) return undefined;
    const timer = setTimeout(() => setCopied(false), 3000);
    return () => clearTimeout(timer);
  }, [copied]);
  const phone = useIsPhone();
  const canEdit = useCanEditLeaderboards();
  useDismissToastsOnLeave();
  const remove = useDeleteLeaderboard();
  const update = useUpdateLeaderboard();
  const [removeSourcesError, setRemoveSourcesError] = useState(null);
  const unavailable = board?.unavailable_dataset_count ?? 0;
  const hiddenNames = useHiddenDatasetNames(
    board?.definition?.id,
    board?.datasets,
    unavailable,
  );
  const navigate = useNavigate();
  const { pathname, search, hash, state: locationState } = useLocation();
  const loadedId = board?.definition?.id;
  useEffect(() => {
    if (isLoading || !loadedId || locationState?.editDatasetsFor !== loadedId)
      return;
    if (!readOnly) {
      setEditFocus("datasets");
      setEditOpen(true);
    }
    // Consume the intent so Cancel, a refetch, or Back doesn't reopen Edit.
    const { editDatasetsFor, ...remainingState } = locationState;
    navigate(
      { pathname, search, hash },
      { replace: true, state: remainingState },
    );
  }, [
    isLoading,
    loadedId,
    locationState,
    navigate,
    pathname,
    search,
    hash,
    readOnly,
  ]);
  const [params] = useSearchParams();
  const deleted = useRef(false);
  const forget = useRef(remove.forget);
  forget.current = remove.forget;
  // After a delete the page navigates away; only on unmount is the deleted
  // board's read dropped, so it is never fetched again while mounted.
  useEffect(
    () => () => {
      if (deleted.current) forget.current?.(id);
    },
    [id],
  );

  const deleteDialog = (boardId, name) => (
    <ConfirmDialog
      open={confirmDelete}
      title={name ? `Delete “${name}”?` : "Delete this leaderboard?"}
      body="The board and its link are removed. Runs, tags and datasets stay as they are."
      irreversible
      cancelLabel="Cancel"
      confirmLabel="Delete"
      onClose={() => setConfirmDelete(false)}
      onConfirm={async () => {
        try {
          await remove.mutateAsync(boardId);
          deleted.current = true;
          setConfirmDelete(false);
          navigate("/dashboard/develop/leaderboards");
          boardToast("Leaderboard deleted", "/dashboard/develop/leaderboards");
        } catch {
          setConfirmDelete(false);
        }
      }}
    />
  );

  if (isLoading)
    return (
      <ContentSkeleton
        variant="rows"
        rows={8}
        label="Loading leaderboard"
        data-testid="leaderboard-loading"
      />
    );
  // Without data the read failed outright. With data, a failed background
  // refetch must not unmount the table or an open edit (React Query keeps
  // the last good data alongside the error).
  if (!board) {
    // The axios interceptor rejects with the body plus `statusCode`.
    const status = error?.statusCode;
    const missing = status === 404;
    // A board can exist while its runs cannot be read (for example it grew
    // past the run limit). It must stay deletable from here.
    const exists = isError && !missing && status !== 403 && status !== 401;
    return (
      <Stack gap={1}>
        <Typography variant="subtitle1">
          {missing
            ? "This leaderboard does not exist"
            : "Could not load this leaderboard"}
        </Typography>
        {exists && boardErrorOf(error).message && (
          <Alert severity="error">{boardErrorOf(error).message}</Alert>
        )}
        {remove.error && (
          <Alert severity="error">{boardErrorOf(remove.error).message}</Alert>
        )}
        <Stack direction="row" gap={1}>
          {!missing && <Button onClick={() => refetch()}>Retry</Button>}
          {exists && !readOnly && (
            <ViewerLock locked={!canEdit} title={VIEWER_LEADERBOARD_REASON}>
              <Button
                color="error"
                disabled={!canEdit}
                onClick={() => setConfirmDelete(true)}
              >
                Delete
              </Button>
            </ViewerLock>
          )}
        </Stack>
        <Link component={RouterLink} to="/dashboard/develop/leaderboards">
          All leaderboards
        </Link>
        {exists && deleteDialog(id)}
      </Stack>
    );
  }

  const def = board.definition;
  const eligibleRows = board.rows ?? [];
  const eligibleIdSet = new Set(eligibleRows.map((r) => r.run_id));
  const activeSelectedIds = selectedRunIds
    .filter((rid) => eligibleIdSet.has(rid))
    .slice(0, 2);
  const selectedRuns = activeSelectedIds
    .map((rid) => eligibleRows.find((r) => r.run_id === rid))
    .filter(Boolean);
  const toggleSelectRun = (runId) => {
    setSelectedRunIds((prev) => {
      const cleaned = prev.filter((rid) => eligibleIdSet.has(rid));
      if (cleaned.includes(runId)) {
        return cleaned.filter((rid) => rid !== runId);
      }
      if (cleaned.length >= 2) return cleaned;
      if (cleaned.length === 1) {
        const first = eligibleRows.find((r) => r.run_id === cleaned[0]);
        const candidate = eligibleRows.find((r) => r.run_id === runId);
        if (!canCompareRuns(first, candidate)) return cleaned;
      }
      return [...cleaned, runId];
    });
  };
  const firstSelectedRun = selectedRuns.length === 1 ? selectedRuns[0] : null;
  const hasCompatiblePeers = firstSelectedRun
    ? eligibleRows.some((r) => canCompareRuns(firstSelectedRun, r))
    : true;
  const isMultiDatasetBoard =
    new Set(eligibleRows.map((r) => r.dataset_id).filter(Boolean)).size > 1;
  const currentView = viewFromParams(board.columns, params);
  const activeMetricKey = currentView?.column ?? def.sort?.column;
  const openRun = openRunId
    ? [...board.rows, ...(board.unranked ?? [])].find(
        (r) => r.run_id === openRunId,
      )
    : null;
  const openRunName = openRun?.name ?? null;
  const sortCol = board.columns.find((c) => c.key === def.sort?.column);
  const leftOut = leftOutText(
    board.left_out,
    sortCol ? metricTitle(sortCol) : undefined,
  );
  const ranked = board.rows.length;
  // While the rows are sorted by another column, the sort line under this
  // one names that order and what # means, so this line drops its own order.
  const customSort = isCustomView(
    viewFromParams(board.columns, params),
    def.sort,
  );
  const rankedBy = customSort
    ? ""
    : sortCol
      ? ` ranked by ${metricTitle(sortCol)}, ${orderWords(sortCol, def.sort?.dir)}`
      : " ranked";
  const countsText = [
    `${ranked} run${ranked === 1 ? "" : "s"}${rankedBy}`,
    leftOut,
  ]
    .filter(Boolean)
    .join(" · ");
  const unavailableCopy = unavailableSourcesCopy(unavailable, hiddenNames);
  // The board read lists only the datasets the caller can read, so saving
  // that list drops the deleted ones. At least one dataset must stay.
  const canRemoveSources = (def.dataset_ids ?? []).length > 0;
  const removeSources = async () => {
    setRemoveSourcesError(null);
    try {
      await update.mutateAsync({
        id: def.id,
        dataset_ids: def.dataset_ids,
        ...(def.updated_at ? { updated_at: def.updated_at } : {}),
      });
      boardToast(removedSourcesText(unavailable));
    } catch (e) {
      const err = boardErrorOf(e);
      setRemoveSourcesError(
        err.message ??
          Object.values(err.errors ?? {})[0] ??
          "Could not remove the source.",
      );
    }
  };
  const share = () => {
    copyToClipboard(
      shareLinkOf(`${window.location.origin}${leaderboardHref(def.id)}`),
    );
    // A toast on a phone lands over the cards; confirm in the header instead.
    if (phone) setCopied(true);
    else boardToast("Link copied");
  };

  return (
    <Stack
      gap={2}
      data-testid="leaderboard-board"
      data-board-id={def.id}
      // Full width, like the Datasets and Evaluations pages beside it.
      sx={{ pb: phone ? "96px" : 0, width: 1 }}
    >
      {isError && (
        <Alert
          severity="warning"
          data-testid="leaderboard-refresh-error"
          action={<Button onClick={() => refetch()}>Retry</Button>}
        >
          {`Could not refresh this leaderboard: ${boardErrorOf(error).message ?? "the read failed"}. Showing the last ranking read.`}
        </Alert>
      )}
      <Breadcrumbs
        aria-label="Breadcrumb"
        separator="/"
        data-testid="leaderboard-breadcrumb"
        sx={{ typography: "s3" }}
      >
        <Link
          component={RouterLink}
          to="/dashboard/develop/leaderboards"
          underline="hover"
          color="text.secondary"
        >
          Leaderboards
        </Link>
        {openRunName ? (
          <Link
            component={RouterLink}
            to={leaderboardHref(def.id)}
            underline="hover"
            color="text.secondary"
          >
            {def.name}
          </Link>
        ) : (
          <Typography component="span" typography="s3" color="text.primary">
            {def.name}
          </Typography>
        )}
        {openRunName && (
          <Typography component="span" typography="s3" color="text.primary">
            {openRunName}
          </Typography>
        )}
      </Breadcrumbs>
      <Stack
        direction="row"
        alignItems="flex-start"
        justifyContent="space-between"
        gap={2}
      >
        <Box sx={{ minWidth: 0 }}>
          <Typography
            component="h1"
            sx={{
              ...dsTypography.title_md,
              fontSize: 14,
              lineHeight: "20px",
              fontWeight: 600,
              color: "text.primary",
              overflowWrap: "anywhere",
            }}
          >
            {def.name}
          </Typography>
          <UpdatedLine
            updatedAt={dataUpdatedAt}
            fetching={isFetching}
            onRefresh={() => refetch()}
          />
          {copied && (
            <Typography
              role="status"
              typography="s3"
              color="success.main"
              data-testid="leaderboard-link-copied"
            >
              Copied
            </Typography>
          )}
          <Stack
            direction="row"
            alignItems="center"
            gap={0.75}
            flexWrap="wrap"
            sx={{ mt: 0.75 }}
          >
            {(board.datasets ?? []).map((d) => (
              <Chip key={d.id} size="small" label={d.name} variant="outlined" />
            ))}
            {unavailable > 0 && (
              <Chip
                size="small"
                color="warning"
                variant="outlined"
                data-testid="leaderboard-unavailable-chip"
                label={unavailableCopy.label}
              />
            )}
            {def.run_filter ? (
              <>
                <Typography variant="body2" color="text.secondary">
                  Only runs where
                </Typography>
                <Typography
                  variant="body2"
                  data-testid="leaderboard-rule"
                  sx={{
                    fontFamily: "monospace",
                    bgcolor: "action.hover",
                    px: 0.75,
                    borderRadius: 0.5,
                  }}
                >
                  {def.run_filter}
                </Typography>
              </>
            ) : (
              <Typography
                variant="body2"
                color="text.secondary"
                data-testid="leaderboard-rule"
              >
                Includes every finished run
              </Typography>
            )}
          </Stack>
        </Box>
        <Stack direction="row" gap={1} flexShrink={0} alignItems="center">
          {!readOnly && (
            <ViewerLock locked={!canEdit} title={VIEWER_LEADERBOARD_REASON}>
              {phone ? (
                <IconButton
                  size="small"
                  aria-label="Edit"
                  data-testid="leaderboard-edit"
                  disabled={!canEdit}
                  onClick={() => openEdit("name")}
                >
                  <Iconify icon="solar:pen-linear" width={16} />
                </IconButton>
              ) : (
                <Button
                  size="small"
                  variant="outlined"
                  data-testid="leaderboard-edit"
                  disabled={!canEdit}
                  onClick={() => openEdit("name")}
                  startIcon={<Iconify icon="solar:pen-linear" width={14} />}
                >
                  Edit
                </Button>
              )}
            </ViewerLock>
          )}
          {phone ? (
            <IconButton
              size="small"
              aria-label={BOARD_LINK_LABEL}
              onClick={share}
              data-testid="leaderboard-copy-link"
            >
              <Iconify icon="solar:link-linear" width={16} />
            </IconButton>
          ) : (
            <Button
              size="small"
              variant="outlined"
              onClick={share}
              startIcon={<Iconify icon="solar:link-linear" width={14} />}
              data-testid="leaderboard-copy-link"
            >
              {BOARD_LINK_LABEL}
            </Button>
          )}
          <IconButton
            size="small"
            aria-label="More actions"
            aria-haspopup="menu"
            data-testid="leaderboard-more-actions"
            onClick={(e) => setMenuAnchor(e.currentTarget)}
          >
            <Iconify icon="solar:menu-dots-bold" width={16} />
          </IconButton>
          <Menu
            anchorEl={menuAnchor}
            open={Boolean(menuAnchor)}
            onClose={() => setMenuAnchor(null)}
          >
            <MenuItem
              data-testid="leaderboard-export-csv"
              disabled={!eligibleRows.length}
              onClick={() => {
                setMenuAnchor(null);
                const { rowCount } = downloadLeaderboardCsv(board, {
                  view: currentView,
                });
                boardToast(
                  `Exported ${rowCount} ranked ${rowCount === 1 ? "run" : "runs"} to CSV`,
                );
              }}
            >
              <ListItemIcon>
                <Iconify icon="solar:download-minimalistic-linear" width={16} />
              </ListItemIcon>
              <ListItemText>Export CSV</ListItemText>
            </MenuItem>
            {!readOnly && (
              <ViewerLock locked={!canEdit} title={VIEWER_LEADERBOARD_REASON}>
                <MenuItem
                  data-testid="leaderboard-delete"
                  disabled={!canEdit}
                  onClick={() => {
                    setMenuAnchor(null);
                    setConfirmDelete(true);
                  }}
                >
                  <ListItemIcon>
                    <Iconify icon="solar:trash-bin-trash-linear" width={14} />
                  </ListItemIcon>
                  <ListItemText>Delete</ListItemText>
                </MenuItem>
              </ViewerLock>
            )}
          </Menu>
        </Stack>
      </Stack>
      {unavailable > 0 && (
        <Alert severity="warning" data-testid="leaderboard-unavailable">
          <Typography
            variant="body2"
            sx={{ fontWeight: "fontWeightSemiBold", overflowWrap: "anywhere" }}
          >
            {unavailableCopy.label}
          </Typography>
          <Typography variant="body2">{unavailableCopy.reason}</Typography>
          {removeSourcesError && (
            <Typography
              variant="body2"
              color="error.main"
              data-testid="leaderboard-remove-sources-error"
              sx={{ mt: 0.5 }}
            >
              {removeSourcesError}
            </Typography>
          )}
          {!readOnly && (
            <Stack direction="row" gap={1} flexWrap="wrap" sx={{ mt: 1 }}>
              {canRemoveSources && (
                <ViewerLock locked={!canEdit} title={VIEWER_LEADERBOARD_REASON}>
                  <WrappingActionButton
                    color="inherit"
                    size="small"
                    variant="outlined"
                    data-testid="leaderboard-remove-sources"
                    disabled={update.isPending || !canEdit}
                    onClick={removeSources}
                  >
                    {update.isPending
                      ? "Removing…"
                      : unavailableCopy.removeLabel ??
                        "Remove from this leaderboard"}
                  </WrappingActionButton>
                </ViewerLock>
              )}
              <ViewerLock locked={!canEdit} title={VIEWER_LEADERBOARD_REASON}>
                <EditDatasetsButton
                  data-testid="leaderboard-edit-sources"
                  disabled={!canEdit}
                  onClick={() => openEdit("datasets")}
                />
              </ViewerLock>
            </Stack>
          )}
        </Alert>
      )}
      {remove.error && (
        <Alert severity="error">{boardErrorOf(remove.error).message}</Alert>
      )}
      {board.filter_error && (
        <Alert severity="error">{`The rule no longer reads: ${board.filter_error}.${readOnly ? "" : " Edit it to show runs again."}`}</Alert>
      )}
      <Typography
        variant="body2"
        color="text.secondary"
        data-testid="leaderboard-counts"
      >
        {countsText}
      </Typography>
      <LeaderboardProvenance
        variant="board"
        sortColumn={
          (board.columns ?? []).find((c) => c.key === activeMetricKey) ?? null
        }
      />
      {selectedRuns.length > 0 && (
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          flexWrap="wrap"
          gap={1}
          data-testid="leaderboard-compare-bar"
          sx={{
            px: 1.5,
            py: 1,
            borderRadius: 1,
            border: 1,
            borderColor: "primary.main",
            bgcolor: "action.selected",
          }}
        >
          <Typography typography="s1" color="text.primary">
            {selectedRuns.length === 2
              ? `Comparing ${selectedRuns[0].name || selectedRuns[0].label} vs ${selectedRuns[1].name || selectedRuns[1].label}`
              : !hasCompatiblePeers
                ? `${selectedRuns[0].name || selectedRuns[0].label} selected — no other runs on this board share the same dataset to compare`
                : isMultiDatasetBoard
                  ? `${selectedRuns[0].name || selectedRuns[0].label} selected — select 1 more eligible run from the same dataset to compare`
                  : `${selectedRuns[0].name || selectedRuns[0].label} selected — select 1 more eligible run to compare`}
          </Typography>
          <Stack direction="row" gap={1} alignItems="center">
            {selectedRuns.length === 2 &&
              compareRunsHref(selectedRuns[0], selectedRuns[1], {
                metric: activeMetricKey,
                from: `${pathname}${search}`,
              }) && (
                <Button
                  component={RouterLink}
                  to={compareRunsHref(selectedRuns[0], selectedRuns[1], {
                    metric: activeMetricKey,
                    from: `${pathname}${search}`,
                  })}
                  size="small"
                  variant="contained"
                  data-testid="leaderboard-compare-launch"
                >
                  Compare 2 runs
                </Button>
              )}
            <Button
              size="small"
              variant="outlined"
              data-testid="leaderboard-compare-clear"
              onClick={() => setSelectedRunIds([])}
            >
              Clear
            </Button>
          </Stack>
        </Stack>
      )}
      <LeaderboardTable
        board={board}
        tagsByName={tagsByName}
        selectedRunIds={activeSelectedIds}
        onToggleSelectRun={toggleSelectRun}
        compareFrom={`${pathname}${search}`}
        onOpenRun={(run) => {
          dismissBoardToasts();
          setOpenRunId(run.run_id);
        }}
      />
      {board.rows.length > 0 && <BestLegend />}
      <LeaderboardRunDrawer
        board={board}
        run={openRun}
        tagsByName={tagsByName}
        onClose={() => setOpenRunId(null)}
      />
      <LeaderboardEditor
        open={editOpen}
        onClose={() => setEditOpen(false)}
        initial={def}
        unavailableCount={unavailable}
        knownDatasets={board.datasets}
        focusField={editFocus}
      />
      {deleteDialog(def.id, def.name)}
    </Stack>
  );
}

LeaderboardBoard.propTypes = { id: PropTypes.string.isRequired };
