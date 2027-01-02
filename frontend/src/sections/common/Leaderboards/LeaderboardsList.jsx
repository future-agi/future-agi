// W5-5 (W5-SCOPE §7 C2): every leaderboard in the workspace.
import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Link as RouterLink, useNavigate } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  Chip,
  Divider,
  IconButton,
  InputAdornment,
  Link,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Popover,
  Skeleton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
  useMediaQuery,
} from "@mui/material";
import { visuallyHidden } from "@mui/utils";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import Iconify from "src/components/iconify";
import ListToolbar from "src/components/list-toolbar";
import PageHeader from "src/components/page-header";
import SharedErrorState from "src/sections/common/ux/ErrorState";
import SharedListLoadError from "src/sections/common/ux/ListLoadError";
import Loader from "src/components/loading-screen/loader";
import { KeyCap } from "src/sections/common/ux/KeyCap";
import useShortcuts, {
  openShortcutSheet,
} from "src/sections/common/ux/useShortcuts";
import useColumnLayout from "src/sections/common/ux/oneview/useColumnLayout";
import { ColumnsPanel } from "src/sections/common/ux/oneview/ColumnsMenu";
import ListFilterButton from "src/sections/common/ListFilter/ListFilterButton";
import FilterChips from "src/sections/common/ListFilter/FilterChips";
import ConfirmDialog from "src/sections/common/ux/ConfirmDialog";
import { copyToClipboard } from "src/utils/utils";
import { shareLinkOf } from "src/sections/experiment-detail/results/shareLink";
import { fmtCount } from "src/sections/common/format/fmt";
import { agoText } from "./relativeTime";
import LeaderboardEditor from "./LeaderboardEditor";
import { useBoardReadOnly } from "./useBoardReadOnly";
import { boardToast, useDismissToastsOnLeave } from "./boardToast";
import LeaderboardsEmpty from "./LeaderboardsEmpty";
import LeaderboardLeader, { useRowLeader } from "./LeaderboardLeader";
import { EditDatasetsButton } from "./BoardParts";
import { useHiddenDatasetNames } from "./seenDatasets";
import { metricTitle, UNKNOWN_EVALUATOR } from "./metricDisplay";
import {
  PHONE_FAB_CLEAR,
  PHONE_QUERY,
  leaderboardHref,
  unavailableSourcesCopy,
} from "./leaderboardModel";
import { useDeleteLeaderboard, useLeaderboardsList } from "./useLeaderboards";
import useCanEditLeaderboards, {
  VIEWER_LEADERBOARD_REASON,
} from "./useCanEditLeaderboards";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";
import {
  LEADERBOARD_FILTER_FIELDS,
  LEADERBOARD_GROUP_OPTIONS,
  LEADERBOARD_LIST_COLUMNS,
  LEADERBOARD_LIST_SURFACE,
  filterBoards,
  groupBoards,
  leaderboardFacets,
} from "./leaderboardListView";
import {
  FAB_GUTTER_PB,
  FAB_GUTTER_PX,
} from "src/sections/common/ux/useFabGutter";

const PAGE = 20;
// A list read that has not answered by now is shown as an error with a way
// to try again, never as an endless skeleton.
const LIST_SLOW_MS = 15_000;

const personName = (p) =>
  p && typeof p === "object" ? p.name ?? p.email ?? "" : p ?? "";

function NameLink({ board }) {
  return (
    <Link
      component={RouterLink}
      to={leaderboardHref(board.id)}
      underline="hover"
      color="text.primary"
      sx={{ typography: "body2", fontWeight: 500 }}
    >
      {board.name}
    </Link>
  );
}

const EVALUATOR_REMOVED = "Evaluator removed";
const EVALUATOR_UNAVAILABLE = "Evaluator unavailable";
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

function EvalChips({ board }) {
  const columns = board.columns ?? board.definition?.columns ?? [];
  // The list rows carry only keys; the names come from the same board read the
  // leader uses (one cached request per row).
  const { state, read } = useRowLeader(board);
  const defs = Object.fromEntries((read?.columns ?? []).map((d) => [d.key, d]));
  const chips = [];
  let unnamed = 0;
  columns.forEach((c) => {
    const title = metricTitle({ ...c, ...defs[c.key] });
    if (title !== UNKNOWN_EVALUATOR) {
      chips.push(
        <Chip key={c.key} size="small" variant="outlined" label={title} />,
      );
    } else if (state === "ready") {
      // The board read answered and has no name for this eval: it is gone
      // from the datasets this viewer can read.
      const hidden = (board.unavailable_dataset_count ?? 0) > 0;
      chips.push(
        <Tooltip
          key={c.key}
          title={
            hidden
              ? "This eval belongs to a source dataset you cannot open."
              : "This eval was removed from the board's datasets. Edit the leaderboard to choose another."
          }
        >
          <Chip
            size="small"
            variant="outlined"
            label={hidden ? EVALUATOR_UNAVAILABLE : EVALUATOR_REMOVED}
            sx={{ color: "text.secondary", borderStyle: "dashed" }}
          />
        </Tooltip>,
      );
    } else if (state === "loading") {
      chips.push(
        <Skeleton
          key={c.key}
          variant="rounded"
          width={96}
          height={24}
          aria-label="Loading eval name"
          data-testid="leaderboards-list-eval-skeleton"
        />,
      );
    } else {
      unnamed += 1;
    }
  });
  if (unnamed)
    chips.push(
      <Tooltip
        key="unnamed"
        title={
          state === "skip"
            ? "This board's runs cannot be read, so its eval names are not shown."
            : "Eval names load with the leader. Use Retry on the leader to try again."
        }
      >
        <Chip
          size="small"
          variant="outlined"
          label={plural(unnamed, chips.length ? "more eval" : "eval")}
          data-testid="leaderboards-list-evals-unnamed"
        />
      </Tooltip>,
    );
  return (
    <Stack direction="row" gap={0.5} flexWrap="wrap">
      {chips}
    </Stack>
  );
}

function listEditDefinition(board, read) {
  if (!read?.definition?.id) return null;
  const { id, name, dataset_ids, run_filter, columns, sort, updated_at } =
    board;
  // The list read supplies the unavailable count and the readable datasets.
  // Seed the draft from that same response: a newer leader read may already
  // have omitted a deleted dataset the list still counts as readable.
  return Array.isArray(dataset_ids)
    ? { id, name, dataset_ids, run_filter, columns, sort, updated_at }
    : read.definition;
}

function EditSources({ board, onEditSources }) {
  const { read } = useRowLeader(board);
  const definition = listEditDefinition(board, read);
  const canEdit = useCanEditLeaderboards();
  if (!canEdit)
    return (
      <ViewerLock locked title={VIEWER_LEADERBOARD_REASON}>
        <EditDatasetsButton
          disabled
          data-testid="leaderboards-list-edit-sources"
        />
      </ViewerLock>
    );
  // Open on Datasets here if the rule has loaded, or once the board loads.
  return definition?.id && onEditSources ? (
    <EditDatasetsButton
      onClick={() =>
        onEditSources(
          definition,
          board.unavailable_dataset_count ?? 0,
          board.datasets,
          "datasets",
        )
      }
      data-testid="leaderboards-list-edit-sources"
    />
  ) : (
    <EditDatasetsButton
      to={leaderboardHref(board.id)}
      state={{ editDatasetsFor: board.id }}
      data-testid="leaderboards-list-edit-sources"
    />
  );
}

function DatasetChips({ board, onEditSources, compact = false }) {
  const readOnly = useBoardReadOnly();
  const n = board.unavailable_dataset_count ?? 0;
  // A dataset this reader once saw on the board is named, not just counted.
  const hiddenNames = useHiddenDatasetNames(board.id, board.datasets, n);
  const { label, reason } = unavailableSourcesCopy(n, hiddenNames);
  return (
    <Stack direction="row" gap={0.5} flexWrap="wrap" alignItems="center">
      {(board.datasets ?? []).map((d) => (
        <Chip key={d.id} size="small" variant="outlined" label={d.name} />
      ))}
      {n > 0 && (
        <Stack
          gap={0.25}
          sx={{ flexBasis: "100%" }}
          data-testid="leaderboards-list-unavailable"
        >
          <Stack direction="row" gap={1} alignItems="center" flexWrap="wrap">
            <Tooltip title={compact ? reason : ""} describeChild>
              <Chip
                size="small"
                color="warning"
                variant="outlined"
                label={label}
                tabIndex={compact ? 0 : undefined}
                // The theme paints an outlined status chip as a soft pill;
                // here it keeps the dataset chips' border, in warning.
                sx={{
                  bgcolor: "transparent",
                  border: "1px solid",
                  borderColor: "warning.main",
                }}
              />
            </Tooltip>
            {!readOnly && (
              <EditSources board={board} onEditSources={onEditSources} />
            )}
          </Stack>
          {/* The table keeps its rows short: the reason is in the tooltip. */}
          {!compact && (
            <Typography variant="caption" color="text.secondary">
              {reason}
            </Typography>
          )}
        </Stack>
      )}
    </Stack>
  );
}

function Updated({ board }) {
  const at = board.updated_at ?? board.created_at;
  const who = personName(board.created_by);
  return (
    <Stack>
      <Typography variant="body2" color="text.secondary" noWrap>
        {at ? `Updated ${agoText(at)}` : ""}
      </Typography>
      {who && (
        <Typography variant="caption" color="text.tertiary" noWrap>
          {`Created by ${who}`}
        </Typography>
      )}
    </Stack>
  );
}

/**
 * A row's ⋮ menu, as on the Datasets list: Open, Edit, Copy link, Delete.
 * Edit opens here once the board's rule is read; Delete asks first.
 */
function BoardRowMenu({ board, onEdit, onDelete }) {
  const readOnly = useBoardReadOnly();
  const [anchor, setAnchor] = useState(null);
  const { read } = useRowLeader(board);
  const definition = listEditDefinition(board, read);
  const canEdit = useCanEditLeaderboards();
  const navigate = useNavigate();
  const close = () => setAnchor(null);
  return (
    <>
      <IconButton
        size="small"
        aria-label={`${board.name} actions`}
        aria-haspopup="menu"
        data-testid="leaderboards-list-row-menu"
        onClick={(e) => {
          e.stopPropagation();
          setAnchor(e.currentTarget);
        }}
      >
        <Iconify icon="solar:menu-dots-bold" width={16} />
      </IconButton>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={close}
        onClick={(e) => e.stopPropagation()}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        <MenuItem
          onClick={() => {
            close();
            navigate(leaderboardHref(board.id));
          }}
        >
          <ListItemIcon>
            <Iconify icon="solar:arrow-right-up-linear" width={14} />
          </ListItemIcon>
          <ListItemText>Open</ListItemText>
        </MenuItem>
        {!readOnly && definition?.id && onEdit && (
          <ViewerLock locked={!canEdit} title={VIEWER_LEADERBOARD_REASON}>
            <MenuItem
              disabled={!canEdit}
              onClick={() => {
                close();
                onEdit(
                  definition,
                  board.unavailable_dataset_count ?? 0,
                  board.datasets,
                );
              }}
            >
              <ListItemIcon>
                <Iconify icon="solar:pen-linear" width={14} />
              </ListItemIcon>
              <ListItemText>Edit</ListItemText>
            </MenuItem>
          </ViewerLock>
        )}
        <MenuItem
          onClick={() => {
            close();
            copyToClipboard(
              shareLinkOf(
                `${window.location.origin}${leaderboardHref(board.id)}`,
              ),
            );
            boardToast("Link copied");
          }}
        >
          <ListItemIcon>
            <Iconify icon="solar:link-linear" width={14} />
          </ListItemIcon>
          <ListItemText>Copy link</ListItemText>
        </MenuItem>
        {!readOnly && <Divider />}
        {!readOnly && (
          <ViewerLock locked={!canEdit} title={VIEWER_LEADERBOARD_REASON}>
            <MenuItem
              data-testid="leaderboards-list-delete"
              disabled={!canEdit}
              onClick={() => {
                close();
                onDelete(board);
              }}
            >
              <ListItemIcon sx={{ color: "error.main" }}>
                <Iconify icon="solar:trash-bin-trash-linear" width={14} />
              </ListItemIcon>
              <ListItemText primaryTypographyProps={{ color: "error.main" }}>
                Delete
              </ListItemText>
            </MenuItem>
          </ViewerLock>
        )}
      </Menu>
    </>
  );
}

/** The board page's delete confirm, asked from a list row's menu. */
function DeleteBoardDialog({ board, onClose }) {
  const remove = useDeleteLeaderboard();
  return (
    <ConfirmDialog
      open
      title={
        board.name ? `Delete “${board.name}”?` : "Delete this leaderboard?"
      }
      body="This leaderboard will be deleted for everyone in the workspace. Its runs, tags and datasets stay as they are."
      irreversible
      cancelLabel="Cancel"
      confirmLabel="Delete"
      onClose={onClose}
      onConfirm={async () => {
        try {
          await remove.mutateAsync(board.id);
          remove.forget?.(board.id);
          boardToast("Leaderboard deleted. Runs and datasets kept");
        } catch {
          boardToast(`Could not delete the leaderboard. ${RETRY_COPY}`);
        } finally {
          onClose();
        }
      }}
    />
  );
}

function BoardCard({ board, onEditSources, onDelete, shown }) {
  const showRuns = shown("runs");
  const showUpdated = shown("updated");
  return (
    <Stack
      gap={1}
      sx={{
        border: 1,
        borderColor: "divider",
        borderRadius: 1,
        p: 1.5,
        // Clear the current Ask AI button, including its label at larger
        // font sizes; keep F15's inset if there is no measured launcher.
        pr: `max(calc(6px + ${PHONE_FAB_CLEAR}), var(--fa-fab-inset, 0px))`,
      }}
      data-testid="leaderboards-list-row"
      data-board-id={board.id}
    >
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        gap={1}
      >
        <NameLink board={board} />
        <BoardRowMenu
          board={board}
          onEdit={onEditSources}
          onDelete={onDelete}
        />
      </Stack>
      {/* The leader's score and the Updated time keep clear of the floating
          Ask AI button, whichever card is at the bottom of the screen. The
          leader line is labelled and wraps rather than being cut short. */}
      {shown("leader") && (
        <Box sx={{ minWidth: 0 }}>
          <LeaderboardLeader board={board} wrap />
        </Box>
      )}
      {shown("evals") && <EvalChips board={board} />}
      {shown("datasets") && (
        <DatasetChips board={board} onEditSources={onEditSources} />
      )}
      {(showRuns || showUpdated) && (
        <Stack
          direction="row"
          justifyContent={showRuns ? "space-between" : "flex-end"}
          gap={1}
          data-testid="leaderboards-list-card-foot"
        >
          {showRuns && (
            <Typography variant="caption" color="text.secondary">
              <span
                data-testid="leaderboards-list-runs"
                title={board.read_error ?? undefined}
              >
                {board.row_count ?? (board.read_error ? "Not readable" : "")}
              </span>
              {board.row_count != null ? " runs" : ""}
            </Typography>
          )}
          {showUpdated && <Updated board={board} />}
        </Stack>
      )}
    </Stack>
  );
}

const boardShape = PropTypes.shape({
  id: PropTypes.string,
  name: PropTypes.string,
  read_error: PropTypes.string,
  row_count: PropTypes.number,
  columns: PropTypes.array,
  datasets: PropTypes.array,
  definition: PropTypes.object,
  created_at: PropTypes.string,
  updated_at: PropTypes.string,
  created_by: PropTypes.oneOfType([PropTypes.string, PropTypes.object]),
  unavailable_dataset_count: PropTypes.number,
}).isRequired;
NameLink.propTypes = { board: boardShape };
EvalChips.propTypes = { board: boardShape };
EditSources.propTypes = {
  board: boardShape,
  onEditSources: PropTypes.func,
};
DatasetChips.propTypes = {
  board: boardShape,
  onEditSources: PropTypes.func,
  compact: PropTypes.bool,
};
Updated.propTypes = { board: boardShape };
BoardCard.propTypes = {
  board: boardShape,
  onEditSources: PropTypes.func,
  onDelete: PropTypes.func,
  shown: PropTypes.func.isRequired,
};
BoardRowMenu.propTypes = {
  board: boardShape,
  onEdit: PropTypes.func,
  onDelete: PropTypes.func.isRequired,
};
DeleteBoardDialog.propTypes = {
  board: boardShape,
  onClose: PropTypes.func.isRequired,
};

/**
 * `View`: the Datasets toolbar's View button (same icon, label and look),
 * opening the shared Columns panel to show or hide this list's columns.
 */

function GroupByMenu({ options, value, onChange }) {
  const [anchor, setAnchor] = useState(null);
  const getKey = (opt) => (opt.id !== undefined ? opt.id : opt.value);
  const current = options.find((opt) => getKey(opt) === value) || options[0];
  const isGrouped = Boolean(value && value !== "none");
  return (
    <>
      <Button
        size="small"
        variant="text"
        color="inherit"
        aria-label="Group leaderboards"
        aria-haspopup="menu"
        aria-expanded={Boolean(anchor)}
        onClick={(e) => setAnchor(e.currentTarget)}
        startIcon={
          <Iconify icon="solar:layers-minimalistic-linear" width={14} />
        }
        sx={{ typography: "s2", color: "text.secondary", minWidth: 0 }}
      >
        {isGrouped ? `Group: ${current?.label ?? value}` : "Group"}
      </Button>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
      >
        {options.map((opt) => {
          const optKey = getKey(opt);
          return (
            <MenuItem
              key={String(optKey)}
              selected={optKey === value}
              onClick={() => {
                onChange(optKey);
                setAnchor(null);
              }}
            >
              <ListItemText>{opt.label}</ListItemText>
            </MenuItem>
          );
        })}
      </Menu>
    </>
  );
}
GroupByMenu.propTypes = {
  options: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string,
      value: PropTypes.string,
      label: PropTypes.string.isRequired,
    }),
  ).isRequired,
  value: PropTypes.string,
  onChange: PropTypes.func.isRequired,
};

function ListViewButton({ layout }) {
  const [anchor, setAnchor] = useState(null);
  return (
    <>
      <Button
        size="small"
        variant="text"
        color="inherit"
        aria-label="View options"
        aria-haspopup="dialog"
        aria-expanded={Boolean(anchor)}
        onClick={(e) => setAnchor(e.currentTarget)}
        startIcon={<Iconify icon="solar:tuning-2-linear" width={14} />}
        sx={{ typography: "s2", color: "text.secondary", minWidth: 0 }}
      >
        View
      </Button>
      <Popover
        open={Boolean(anchor)}
        anchorEl={anchor}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        slotProps={{ paper: { sx: { width: 300 } } }}
      >
        <Box role="dialog" aria-label="View options">
          <ColumnsPanel
            layout={layout}
            onRequestClose={() => setAnchor(null)}
          />
        </Box>
      </Popover>
    </>
  );
}
ListViewButton.propTypes = { layout: PropTypes.object.isRequired };

// One crisp line under the heading says what the page is. The longer rule
// ("New runs that match your filter appear automatically") stays available
// to screen readers and to the info tooltip beside the title.
const LIST_TAGLINE =
  "Auto-ranked comparison of your Experiment Runs across Datasets";
const LIST_SUBTITLE =
  "Rank experiment runs across datasets by the evals you choose. New runs that match your filter appear automatically.";

// The HTTP status a failed read carries, when the server answered at all.
const statusOf = (error) =>
  error?.response?.status ?? error?.statusCode ?? error?.status ?? null;
const RETRY_COPY = "Try again in a moment.";

export default function LeaderboardsList() {
  const { data, isLoading, isError, error, refetch } = useLeaderboardsList();
  const [slow, setSlow] = useState(false);
  useEffect(() => {
    if (!isLoading) {
      setSlow(false);
      return undefined;
    }
    const timer = setTimeout(() => setSlow(true), LIST_SLOW_MS);
    return () => clearTimeout(timer);
  }, [isLoading]);
  useDismissToastsOnLeave();
  const boards = data ?? [];
  // A failed background refresh keeps the boards already shown.
  const refreshFailed = isError && data !== undefined;
  const [editorOpen, setEditorOpen] = useState(false);
  const [draft, setDraft] = useState(null);
  const [draftUnavailable, setDraftUnavailable] = useState(0);
  const [draftDatasets, setDraftDatasets] = useState(undefined);
  const [editFocus, setEditFocus] = useState("name");
  const openEditor = (
    initial = null,
    unavailable = 0,
    known = undefined,
    focus = "name",
  ) => {
    setDraft(initial);
    setDraftUnavailable(unavailable);
    setDraftDatasets(known);
    setEditFocus(focus);
    setEditorOpen(true);
  };
  const [deleting, setDeleting] = useState(null);
  const navigate = useNavigate();
  const [query, setQuery] = useState("");
  // `/` focuses the search, as on the Datasets list.
  const searchRef = useRef(null);
  useShortcuts("list", { search: () => searchRef.current?.focus() });
  const [showCount, setShowCount] = useState(PAGE);
  // Filter, Group by and View, as on the Datasets list.
  const [filters, setFilters] = useState([]);
  const [groupBy, setGroupBy] = useState("");
  const layout = useColumnLayout({
    surface: LEADERBOARD_LIST_SURFACE,
    columns: LEADERBOARD_LIST_COLUMNS,
  });
  const shown = (id) => layout.visibleIds.includes(id);
  const facets = useMemo(() => leaderboardFacets(data ?? []), [data]);
  const labelOf = (field, value) =>
    facets[field.id]?.find((o) => String(o.value) === String(value))?.label;
  const searching = query.trim() !== "";
  const filtered = filters.length > 0;
  const narrowed = searching || filtered;
  const matching = filterBoards(
    searching
      ? boards.filter((b) =>
          String(b.name ?? "")
            .toLowerCase()
            .includes(query.trim().toLowerCase()),
        )
      : boards,
    filters,
  );
  // Only these rows read their leader.
  const visible = matching.slice(0, showCount);
  const groups = groupBoards(visible, groupBy);
  const columnCount = layout.visibleIds.length + 1;
  const phone = useMediaQuery(PHONE_QUERY, { noSsr: true });
  const empty = !isLoading && !isError && !boards.length;
  // Hidden during the first load (the empty state brings its own button, so
  // showing this one first made the primary action jump); a slow load shows it
  // beside the retry error.
  const readOnly = useBoardReadOnly();
  const canEdit = useCanEditLeaderboards();
  const showNew = !readOnly && !empty && !(isLoading && !slow);
  const newButton = (
    <ViewerLock locked={!canEdit} title={VIEWER_LEADERBOARD_REASON}>
      <Button
        variant="contained"
        color="primary"
        size="small"
        aria-label="New leaderboard"
        data-testid="leaderboards-new"
        disabled={!canEdit}
        startIcon={<Iconify icon="solar:add-linear" width={18} />}
        onClick={() => openEditor(null)}
        sx={{ typography: "body2", flexShrink: 0 }}
      >
        New leaderboard
      </Button>
    </ViewerLock>
  );
  return (
    <Stack
      gap={2}
      data-testid="leaderboards-list"
      // The dashboard already reserves the launcher gutter. On the list
      // the sticky footer clears it; screens without a footer keep their
      // own breathing room.
      sx={{
        pb: phone && !boards.length ? `${FAB_GUTTER_PX + 40}px` : 0,
        flex: 1,
        minWidth: 0,
        maxWidth: "100%",
      }}
    >
      <PageHeader
        title="Leaderboards"
        description={
          <>
            <Box
              component="span"
              data-testid="leaderboards-subtitle"
              sx={{ display: "block", maxWidth: "100%" }}
            >
              {LIST_TAGLINE}
            </Box>
            <Box component="span" sx={visuallyHidden}>
              {LIST_SUBTITLE}
            </Box>
          </>
        }
        info="A leaderboard keeps a rule, not a list: every finished run that matches it shows up, ranked by the evals you chose."
        sx={{ mb: 0 }}
        actions={showNew ? newButton : null}
      />
      {refreshFailed && (
        <Alert
          severity="warning"
          data-testid="leaderboards-refresh-error"
          action={<Button onClick={() => refetch()}>Retry</Button>}
        >
          {`Could not refresh leaderboards. ${RETRY_COPY}`}
          {statusOf(error) != null && (
            <Typography
              variant="caption"
              color="text.secondary"
              component="div"
            >{`Error ${statusOf(error)}`}</Typography>
          )}
        </Alert>
      )}
      {isLoading && slow ? (
        <Box data-testid="leaderboards-load-error">
          <SharedErrorState
            title="Loading leaderboards is taking too long"
            detail="The list has not answered yet. Check your connection, then try again."
            retryLabel="Try again"
            onRetry={() => {
              setSlow(false);
              refetch();
            }}
          />
        </Box>
      ) : isLoading ? (
        <Loader
          role="progressbar"
          label="Loading leaderboards"
          data-testid="leaderboards-list-loading"
          minHeight={320}
          // Visible from the first frame: no fade-in delay on this page.
          sx={{ animation: "none" }}
        />
      ) : isError && !refreshFailed ? (
        <Box data-testid="leaderboards-load-error">
          <SharedListLoadError
            thing="leaderboards"
            error={error}
            onRetry={() => refetch()}
          />
        </Box>
      ) : !isLoading && !boards.length ? (
        <LeaderboardsEmpty
          readOnly={readOnly}
          onNew={() => openEditor(null)}
          onTemplate={openEditor}
        />
      ) : (
        <>
          {/* The Datasets list's toolbar: one row of small controls at one
              height, the search with its `/` key and a clear button. */}
          <ListToolbar
            data-testid="leaderboards-list-toolbar"
            sx={{ flexWrap: "wrap", minHeight: 40, pt: 0, pb: 0 }}
          >
            <FormSearchField
              inputRef={searchRef}
              searchQuery={query}
              onChange={(e) => {
                setQuery(e.target.value);
                setShowCount(PAGE);
              }}
              onKeyDown={(e) => {
                if (e.key === "Escape") {
                  e.stopPropagation();
                  if (query) setQuery("");
                  else e.currentTarget.querySelector("input")?.blur();
                }
              }}
              placeholder="Search by name"
              inputProps={{ "aria-label": "Search leaderboards" }}
              sx={{
                width: phone ? "100%" : 300,
                maxWidth: 1,
              }}
              InputProps={{
                endAdornment: (
                  <InputAdornment position="end">
                    {query ? (
                      <IconButton
                        size="small"
                        aria-label="Clear search"
                        onClick={() => {
                          setQuery("");
                          setShowCount(PAGE);
                          searchRef.current?.focus();
                        }}
                      >
                        <Iconify icon="solar:close-circle-linear" width={14} />
                      </IconButton>
                    ) : (
                      !phone && <KeyCap>/</KeyCap>
                    )}
                  </InputAdornment>
                ),
              }}
            />
            <ListFilterButton
              title="Filter leaderboards"
              fields={LEADERBOARD_FILTER_FIELDS}
              filters={filters}
              onChange={(next) => {
                setFilters(next);
                setShowCount(PAGE);
              }}
              facets={facets}
              labelOf={labelOf}
            />
            <GroupByMenu
              options={LEADERBOARD_GROUP_OPTIONS}
              value={groupBy}
              onChange={setGroupBy}
            />
            <ListViewButton layout={layout} />
          </ListToolbar>
          {filtered && (
            <FilterChips
              filters={filters}
              fields={LEADERBOARD_FILTER_FIELDS}
              onChange={setFilters}
              labelOf={labelOf}
            />
          )}
          {!visible.length ? (
            <Typography
              variant="body2"
              color="text.secondary"
              data-testid="leaderboards-list-no-match"
              sx={{ py: 3, textAlign: "center" }}
            >
              {searching
                ? `No leaderboard matches "${query.trim()}"`
                : "No leaderboard matches these filters"}
            </Typography>
          ) : phone ? (
            <Stack gap={1}>
              {groups.map((g) => (
                <React.Fragment key={g.key || "all"}>
                  {g.label && (
                    <Typography
                      typography="s2"
                      color="text.secondary"
                      data-testid="leaderboards-list-group"
                      sx={{ fontWeight: "fontWeightMedium", pt: 1 }}
                    >
                      {`${g.label} · ${g.boards.length}`}
                    </Typography>
                  )}
                  {g.boards.map((b) => (
                    <BoardCard
                      key={b.id}
                      board={b}
                      onEditSources={openEditor}
                      onDelete={setDeleting}
                      shown={shown}
                    />
                  ))}
                </React.Fragment>
              ))}
            </Stack>
          ) : (
            <Box sx={{ overflowX: "auto", width: "100%", maxWidth: "100%" }}>
              <Table size="small">
                <TableHead>
                  <TableRow>
                    <TableCell>Name</TableCell>
                    {shown("leader") && <TableCell>Leader</TableCell>}
                    {shown("evals") && <TableCell>Evals</TableCell>}
                    {shown("datasets") && <TableCell>Datasets</TableCell>}
                    {shown("runs") && <TableCell align="right">Runs</TableCell>}
                    {shown("updated") && <TableCell>Updated</TableCell>}
                    <TableCell sx={{ width: 40 }}>
                      <Box component="span" sx={visuallyHidden}>
                        Actions
                      </Box>
                    </TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {groups.map((g) => (
                    <React.Fragment key={g.key || "all"}>
                      {g.label && (
                        <TableRow data-testid="leaderboards-list-group">
                          <TableCell
                            colSpan={columnCount}
                            sx={{
                              typography: "s2",
                              fontWeight: "fontWeightMedium",
                              color: "text.secondary",
                              bgcolor: "background.neutral",
                            }}
                          >
                            {`${g.label} · ${g.boards.length}`}
                          </TableCell>
                        </TableRow>
                      )}
                      {g.boards.map((b) => (
                        <TableRow
                          key={b.id}
                          hover
                          data-testid="leaderboards-list-row"
                          data-board-id={b.id}
                          onClick={(e) => {
                            // The name link, chips and buttons keep their own click.
                            if (e.target.closest("a, button")) return;
                            navigate(leaderboardHref(b.id));
                          }}
                          sx={{
                            height: 40,
                            cursor: "pointer",
                            "&:hover": { bgcolor: "action.hover" },
                          }}
                        >
                          {/* Compact name cell so all columns including Actions fit at 1440px without horizontal clipping. */}
                          <TableCell
                            sx={{
                              maxWidth: 240,
                              whiteSpace: "nowrap",
                              overflow: "hidden",
                              textOverflow: "ellipsis",
                            }}
                          >
                            <NameLink board={b} />
                          </TableCell>
                          {shown("leader") && (
                            <TableCell sx={{ maxWidth: 240 }}>
                              <LeaderboardLeader board={b} />
                            </TableCell>
                          )}
                          {shown("evals") && (
                            <TableCell>
                              <EvalChips board={b} />
                            </TableCell>
                          )}
                          {shown("datasets") && (
                            <TableCell>
                              <DatasetChips
                                board={b}
                                onEditSources={openEditor}
                                compact
                              />
                            </TableCell>
                          )}
                          {shown("runs") && (
                            <TableCell
                              align="right"
                              data-testid="leaderboards-list-runs"
                              title={b.read_error ?? undefined}
                            >
                              {b.row_count ??
                                (b.read_error ? "Not readable" : "")}
                            </TableCell>
                          )}
                          {shown("updated") && (
                            <TableCell>
                              <Updated board={b} />
                            </TableCell>
                          )}
                          <TableCell sx={{ px: 0.5 }}>
                            <BoardRowMenu
                              board={b}
                              onEdit={openEditor}
                              onDelete={setDeleting}
                            />
                          </TableCell>
                        </TableRow>
                      ))}
                    </React.Fragment>
                  ))}
                </TableBody>
              </Table>
            </Box>
          )}
          {matching.length > visible.length && (
            <Button
              size="small"
              sx={{ alignSelf: "flex-start" }}
              onClick={() => setShowCount((n) => n + PAGE)}
              data-testid="leaderboards-list-more"
            >
              Show more
            </Button>
          )}
          {/* The count stays in view while scrolling, clear of Ask AI on a
              phone, and still goes at the bottom with only one row. */}
          <Box
            data-testid="leaderboards-list-footer"
            data-toast-clear
            sx={{
              display: "flex",
              alignItems: "center",
              gap: 2,
              borderTop: "1px solid",
              borderColor: "divider",
              mt: "auto",
              position: "sticky",
              bottom: phone ? FAB_GUTTER_PB : 0,
              zIndex: 1,
              bgcolor: "background.paper",
              p: 1,
              minHeight: 40,
              flexShrink: 0,
            }}
          >
            <Typography
              typography="s2"
              color="text.secondary"
              data-testid="leaderboards-list-count"
              aria-live="polite"
              sx={{ fontVariantNumeric: "tabular-nums" }}
            >
              {filtered
                ? `${fmtCount(matching.length)} of ${fmtCount(boards.length, "leaderboard")} match`
                : narrowed
                  ? `${fmtCount(matching.length, "leaderboard")} match "${query.trim()}"`
                  : fmtCount(boards.length, "leaderboard")}
            </Typography>
            {!phone && (
              <Button
                size="small"
                color="inherit"
                onClick={() => openShortcutSheet({ surface: "list" })}
                sx={{
                  typography: "s3",
                  color: "text.secondary",
                  gap: 0.5,
                }}
              >
                Press <KeyCap>?</KeyCap> for shortcuts
              </Button>
            )}
          </Box>
        </>
      )}
      {deleting && (
        <DeleteBoardDialog board={deleting} onClose={() => setDeleting(null)} />
      )}
      <LeaderboardEditor
        open={editorOpen}
        initial={draft}
        unavailableCount={draftUnavailable}
        knownDatasets={draftDatasets}
        focusField={editFocus}
        onClose={() => setEditorOpen(false)}
        onSaved={(read) => {
          // An edit made from the list keeps the list in view.
          if (draft?.id) return;
          const id = read?.definition?.id;
          if (id) navigate(leaderboardHref(id));
        }}
      />
    </Stack>
  );
}
