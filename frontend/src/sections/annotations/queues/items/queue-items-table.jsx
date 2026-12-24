import { ROW_HEIGHT } from "src/theme/sizes";
import StatusBadge from "src/components/status-badge/StatusBadge";
import EmptyContent from "src/components/empty-content";
import PropTypes from "prop-types";
import React, { useState, useMemo, useCallback, useRef } from "react";
import {
  Avatar,
  AvatarGroup,
  Box,
  Button,
  Checkbox,
  Chip,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  IconButton,
  List,
  ListItemButton,
  ListItemText,
  Popover,
  Skeleton,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import { AgGridReact } from "src/components/ag-grid/AgGridReact";
import "src/utils/ag-grid-setup";
import Iconify from "src/components/iconify";
import { getInitials } from "../annotation-queue-table";
import { isQueueAnnotatorRole, shortId } from "../constants";
import SourceBadge from "./source-badge";
import ItemStatusBadge from "./item-status-badge";
import { fToNow } from "src/utils/format-time";
import { useAgThemeWith } from "src/hooks/use-ag-theme";
import { AG_THEME_OVERRIDES } from "src/theme/ag-theme";
import ContentUnavailableChip from "src/components/traceDetailDrawer/ContentUnavailableChip";
import { isSideUnavailable } from "src/components/traceDetailDrawer/contentUnavailable";
import "src/styles/clean-data-table.css";

const CHIP_ROLE = {
  success: "success",
  warning: "warning",
  error: "danger",
  info: "info",
  primary: "discovery",
  secondary: "discovery",
  default: "neutral",
};

const SkeletonCell = () => (
  <Box sx={{ display: "flex", alignItems: "center", height: "100%", px: 1 }}>
    <Skeleton variant="rounded" width="100%" height={20} />
  </Box>
);

const SKELETON_ROWS = Array.from({ length: 5 }, (_, i) => ({
  id: `skeleton-${i}`,
  _skeleton: true,
}));

const REVIEW_COLORS = {
  pending_review: "warning",
  approved: "success",
  rejected: "error",
  resubmitted: "info",
};

function getPreviewText(preview) {
  if (!preview) return "—";
  if (preview.deleted) return "Source deleted";
  if (preview.error) return preview.error;

  switch (preview.type) {
    case "dataset_row":
      // `row_order` counts from 0, the dataset's table from 1.
      return `${preview.dataset_name || "Dataset"} - Row ${
        preview.row_order == null ? "" : preview.row_order + 1
      }`;
    case "trace":
      return preview.name || preview.input_preview || "Trace";
    case "observation_span":
      return `${preview.name || "Span"} (${preview.observation_type || ""})`;
    case "prototype_run":
      return `${preview.name || "Run"} - ${preview.model || ""}`;
    case "call_execution":
      return `${preview.simulation_call_type || "Call"} - ${preview.status || ""}`;
    case "pairwise":
      return `A: ${getPairSideText(preview.source_a)} · B: ${getPairSideText(preview.source_b)}`;
    default:
      return preview.type || "—";
  }
}

// Two sessions are told apart by their names, not by the word for the type.
function getPairSideText(preview) {
  if (preview?.type === "trace_session" && !preview.deleted) {
    return preview.name || `Session ${shortId(preview.session_id)}`;
  }
  return getPreviewText(preview);
}

// A trace's input_preview is the preview text only when the trace has no
// name. When the live preview marks that input unavailable, the text is a
// shortened preview of content that could not be read, so it needs a marker.
function shownPreviewIsUnavailable(preview) {
  if (preview?.type === "pairwise") {
    return [preview.source_a, preview.source_b].some(shownPreviewIsUnavailable);
  }
  return Boolean(
    preview &&
      preview.type === "trace" &&
      !preview.deleted &&
      !preview.error &&
      !preview.name &&
      preview.input_preview &&
      isSideUnavailable(preview, "input"),
  );
}

// ---------------------------------------------------------------------------
// Cell renderers
// ---------------------------------------------------------------------------
function SourceCellRenderer({ data }) {
  if (!data) return null;
  return (
    <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
      <SourceBadge sourceType={data.source_type} />
    </Box>
  );
}

SourceCellRenderer.propTypes = {
  data: PropTypes.object,
};

function PreviewCellRenderer({ data }) {
  if (!data) return null;
  const preview = data.source_preview;
  return (
    <Box
      sx={{ display: "flex", alignItems: "center", gap: 0.5, height: "100%" }}
    >
      <Typography variant="body2" noWrap sx={{ maxWidth: 400 }}>
        {getPreviewText(preview)}
      </Typography>
      {shownPreviewIsUnavailable(preview) && (
        <ContentUnavailableChip sides={["input"]} subject="trace" compact />
      )}
    </Box>
  );
}

PreviewCellRenderer.propTypes = {
  data: PropTypes.object,
};

function StatusCellRenderer({ data }) {
  if (!data) return null;
  const workflowStatus =
    data.workflow_status ||
    (data.review_status === "pending_review" ? "in_review" : data.status);
  return (
    <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
      <Stack direction="row" alignItems="center" spacing={0.5}>
        <ItemStatusBadge
          status={workflowStatus}
          label={data.workflow_status_label}
        />
        {data.reserved_by && (
          <Tooltip title={`Reserved by ${data.reserved_by_name || "someone"}`}>
            <Iconify
              icon="solar:lock-linear"
              width={14}
              sx={{ color: "warning.main" }}
            />
          </Tooltip>
        )}
      </Stack>
    </Box>
  );
}

StatusCellRenderer.propTypes = {
  data: PropTypes.object,
};

function AssignedCellRenderer({ data, context }) {
  const [anchorEl, setAnchorEl] = useState(null);
  const [search, setSearch] = useState("");
  const [localSelected, setLocalSelected] = useState(new Set());
  if (!data) return null;

  const assignedUsers = data.assigned_users || [];
  const annotators = (context?.annotatorsRef?.current || []).filter(
    isQueueAnnotatorRole,
  );
  const assignItems = context?.onAssign;
  const isAutoAssign = Boolean(context?.autoAssign);
  const canAssign = Boolean(assignItems);
  const assignedUserIds = new Set(assignedUsers.map((u) => String(u.id)));
  const annotatorIds = annotators.map((a) => String(a.user_id || a.id));
  const allAnnotatorsAssigned =
    isAutoAssign &&
    (assignedUsers.length === 0 ||
      (annotatorIds.length > 0 &&
        annotatorIds.every((uid) => assignedUserIds.has(uid))));
  const autoAssignTitle =
    annotators.length > 0
      ? annotators.map((a) => a.name || a.email).join(", ")
      : "All annotators";
  const autoAssignLabel =
    annotators.length === 1
      ? annotators[0].name || annotators[0].email
      : "All annotators";

  const handleClick = (e) => {
    if (!canAssign) return;
    e.stopPropagation();
    // Someone who left the queue is not in the list and the API refuses them,
    // so they are not carried along as a hidden choice.
    const selectedIds =
      isAutoAssign && assignedUsers.length === 0
        ? annotatorIds
        : annotatorIds.filter((uid) => assignedUserIds.has(uid));
    setLocalSelected(new Set(selectedIds));
    setAnchorEl(e.currentTarget);
    setSearch("");
  };

  const handleClose = () => {
    setAnchorEl(null);
    setSearch("");
  };

  const handleToggleUser = (userId) => {
    const uid = String(userId);
    setLocalSelected((prev) => {
      const next = new Set(prev);
      if (next.has(uid)) next.delete(uid);
      else next.add(uid);
      return next;
    });
  };

  const handleApply = () => {
    const selectedUserIds = Array.from(localSelected);
    assignItems?.({
      itemIds: [data.id],
      userIds: selectedUserIds,
      action: "set",
    });
    handleClose();
    if (context?.gridRef?.current) {
      setTimeout(() => {
        context.gridRef.current.api.refreshCells({
          columns: ["assignedTo"],
          force: true,
        });
      }, 1000);
    }
  };

  const filtered = annotators.filter(
    (a) =>
      !search ||
      (a.name || "").toLowerCase().includes(search.toLowerCase()) ||
      (a.email || "").toLowerCase().includes(search.toLowerCase()),
  );

  return (
    <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
      {allAnnotatorsAssigned ? (
        <Tooltip title={autoAssignTitle}>
          <Chip
            label={autoAssignLabel}
            size="small"
            variant="outlined"
            color="primary"
            onClick={canAssign ? handleClick : undefined}
            sx={{
              cursor: canAssign ? "pointer" : "default",
            }}
          />
        </Tooltip>
      ) : assignedUsers.length > 0 ? (
        <Tooltip
          classes={{ tooltip: "ds-hovercard" }}
          title={
            <Stack spacing={0.25} sx={{ py: 0.25 }}>
              {assignedUsers.map((u) => (
                <Typography key={u.id} variant="caption">
                  {u.name || u.email || "Unnamed"}
                </Typography>
              ))}
            </Stack>
          }
          arrow
          placement="top"
        >
          <AvatarGroup
            max={3}
            onClick={canAssign ? handleClick : undefined}
            sx={{
              cursor: canAssign ? "pointer" : "default",
              "& .MuiAvatar-root": {
                width: 28,
                height: 28,
                fontSize: 11,
                fontWeight: 600,
              },
            }}
          >
            {assignedUsers.map((u) => (
              <Avatar key={u.id}>{getInitials(u.name, u.email)}</Avatar>
            ))}
          </AvatarGroup>
        </Tooltip>
      ) : (
        <Chip
          label={canAssign ? "+ Assign" : "Unassigned"}
          size="small"
          variant="outlined"
          color={canAssign ? "primary" : "default"}
          onClick={canAssign ? handleClick : undefined}
          sx={{
            cursor: canAssign ? "pointer" : "default",
            borderStyle: canAssign ? "dashed" : "solid",
            "&:hover": canAssign
              ? {
                  bgcolor: (theme) => alpha(theme.palette.primary.main, 0.12),
                }
              : {},
          }}
        />
      )}
      <Popover
        open={Boolean(anchorEl)}
        anchorEl={anchorEl}
        onClose={handleClose}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        slotProps={{ paper: { sx: { width: 240 } } }}
      >
        <Box sx={{ px: 0.75, py: 0.75 }}>
          <TextField
            size="small"
            placeholder="Search..."
            fullWidth
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            onClick={(e) => e.stopPropagation()}
            autoFocus
          />
        </Box>
        <List dense disablePadding sx={{ height: 200, overflow: "auto" }}>
          {filtered.map((a) => {
            const uid = String(a.user_id || a.id);
            const isChecked = localSelected.has(uid);
            return (
              <ListItemButton
                key={uid}
                dense
                onClick={(e) => {
                  e.stopPropagation();
                  handleToggleUser(a.user_id || a.id);
                }}
                sx={{ px: 0.75, py: 0.25 }}
              >
                <Checkbox
                  size="small"
                  checked={isChecked}
                  sx={{ p: 0.25, mr: 0.5 }}
                  onClick={(e) => e.stopPropagation()}
                  onChange={() => handleToggleUser(a.user_id || a.id)}
                />
                <ListItemText
                  primary={a.name || a.email}
                  secondary={a.name ? a.email : undefined}
                  primaryTypographyProps={{ variant: "body2", noWrap: true }}
                  secondaryTypographyProps={{
                    variant: "caption",
                    noWrap: true,
                  }}
                />
              </ListItemButton>
            );
          })}
          {filtered.length === 0 && (
            <Typography
              variant="caption"
              color="text.disabled"
              sx={{ px: 1, py: 1, display: "block", textAlign: "center" }}
            >
              No annotators found
            </Typography>
          )}
        </List>
        <Box
          sx={{
            px: 0.75,
            py: 0.75,
            borderTop: "1px solid",
            borderColor: "divider",
            display: "flex",
            gap: 0.75,
          }}
        >
          <Button
            size="small"
            variant="outlined"
            color="primary"
            fullWidth
            onClick={handleClose}
          >
            Cancel
          </Button>
          <Button
            size="small"
            variant="contained"
            color="primary"
            fullWidth
            onClick={handleApply}
          >
            Apply
          </Button>
        </Box>
      </Popover>
    </Box>
  );
}

AssignedCellRenderer.propTypes = {
  data: PropTypes.object,
  context: PropTypes.object,
};

function ReviewCellRenderer({ data }) {
  if (!data) return null;
  const reviewStatus = data.review_status;
  if (!reviewStatus) {
    return (
      <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
        <Typography variant="caption" color="text.disabled">
          —
        </Typography>
      </Box>
    );
  }
  return (
    <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
      <StatusBadge
        status={reviewStatus.replace("_", " ")}
        label={String(reviewStatus.replace("_", " "))}
        role={CHIP_ROLE[REVIEW_COLORS[reviewStatus] || "default"]}
      />
    </Box>
  );
}

ReviewCellRenderer.propTypes = {
  data: PropTypes.object,
};

function CommentsCellRenderer({ data }) {
  if (!data) return null;
  const comments = Number(data.comment_count || 0);
  const openFeedback = Number(data.open_feedback_count || 0);
  if (!comments && !openFeedback) {
    return (
      <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
        <Typography variant="caption" color="text.disabled">
          —
        </Typography>
      </Box>
    );
  }

  return (
    <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
      <Stack direction="row" spacing={0.5} useFlexGap flexWrap="wrap">
        {comments > 0 && (
          <Chip
            size="small"
            variant="outlined"
            icon={<Iconify icon="solar:chat-round-dots-bold" width={13} />}
            label={comments}
          />
        )}
        {openFeedback > 0 && (
          <Chip
            size="small"
            color="warning"
            variant="outlined"
            icon={<Iconify icon="solar:flag-bold" width={13} />}
            label={openFeedback}
          />
        )}
      </Stack>
    </Box>
  );
}

CommentsCellRenderer.propTypes = {
  data: PropTypes.object,
};

function AddedCellRenderer({ data }) {
  if (!data) return null;
  const date = data.created_at;
  return (
    <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
      <Typography variant="body2" color="text.secondary">
        {date ? fToNow(date) : "—"}
      </Typography>
    </Box>
  );
}

AddedCellRenderer.propTypes = {
  data: PropTypes.object,
};

function ActionsCellRenderer({ data, context }) {
  if (!data || !context?.onRemoveConfirm) return null;
  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        height: "100%",
      }}
    >
      <Tooltip title="Remove item">
        <IconButton
          className="row-hover-action"
          size="small"
          onClick={(e) => {
            e.stopPropagation();
            context?.onRemoveConfirm(data);
          }}
          sx={{
            "&:hover": { color: "error.main" },
          }}
        >
          <Iconify icon="solar:close-linear" width={14} />
        </IconButton>
      </Tooltip>
    </Box>
  );
}

ActionsCellRenderer.propTypes = {
  data: PropTypes.object,
  context: PropTypes.object,
};

// ---------------------------------------------------------------------------
// Main component
// ---------------------------------------------------------------------------
export default function QueueItemsTable({
  data = [],
  loading,
  totalCount,
  hasNextPage,
  isFetchingNextPage,
  onLoadMore,
  selectedIds,
  onSelectToggle,
  onSelectAll,
  onRemove,
  onItemClick,
  annotators = [],
  onAssign,
  autoAssign = false,
  gridRef = null,
  canManageItems = true,
  canSelectItems = canManageItems,
  addedSortDirection = "desc",
  onAddedSortChange,
}) {
  const agTheme = useAgThemeWith(AG_THEME_OVERRIDES.noHeaderBorder);

  const [removeTarget, setRemoveTarget] = useState(null);

  const annotatorsRef = useRef(annotators);
  annotatorsRef.current = annotators;

  const columnDefs = useMemo(
    () =>
      [
        {
          field: "source_type",
          headerName: "Source",
          flex: 1,
          minWidth: 130,
          cellRenderer: loading ? SkeletonCell : SourceCellRenderer,
        },
        {
          field: "preview",
          headerName: "Preview",
          flex: 2.5,
          minWidth: 250,
          cellRenderer: loading ? SkeletonCell : PreviewCellRenderer,
        },
        {
          field: "status",
          headerName: "Item Status",
          flex: 1,
          minWidth: 130,
          cellRenderer: loading ? SkeletonCell : StatusCellRenderer,
          valueGetter: (params) => {
            const d = params.data;
            return [
              d.workflow_status,
              d.review_status,
              d.status,
              d.workflow_status_label,
              d.reserved_by,
              d.reserved_by_name,
            ].join("|");
          },
        },
        {
          field: "assignedTo",
          headerName: "Assigned To",
          flex: 1,
          minWidth: 130,
          cellRenderer: loading ? SkeletonCell : AssignedCellRenderer,
          valueGetter: (params) => {
            const users = params.data?.assigned_users || [];
            return users.map((u) => u.id).join(",");
          },
        },
        {
          field: "review_status",
          headerName: "Review",
          flex: 0.8,
          minWidth: 110,
          cellRenderer: loading ? SkeletonCell : ReviewCellRenderer,
        },
        {
          field: "comment_count",
          cellStyle: { fontVariantNumeric: "tabular-nums" },
          headerName: "Comments",
          flex: 0.8,
          minWidth: 116,
          cellRenderer: loading ? SkeletonCell : CommentsCellRenderer,
        },
        {
          field: "created_at",
          headerName: "Added",
          flex: 1,
          minWidth: 140,
          sortable: true,
          sort: addedSortDirection,
          sortingOrder: ["desc", "asc"],
          cellRenderer: loading ? SkeletonCell : AddedCellRenderer,
        },
        {
          field: "actions",
          headerName: "",
          width: 60,
          maxWidth: 60,
          cellRenderer: loading ? SkeletonCell : ActionsCellRenderer,
          sortable: false,
          resizable: false,
        },
      ].filter((column) => canManageItems || column.field !== "actions"),
    [loading, canManageItems, addedSortDirection],
  );

  const defaultColDef = useMemo(
    () => ({
      lockVisible: true,
      filter: false,
      sortable: false,
      resizable: true,
      suppressHeaderMenuButton: true,
      suppressHeaderContextMenu: true,
    }),
    [],
  );

  const selectionColumnDef = useMemo(
    () => ({
      pinned: true,
      lockPinned: true,
      width: 44,
      minWidth: 44,
      maxWidth: 44,
      resizable: false,
      suppressHeaderMenuButton: true,
    }),
    [],
  );

  const gridContext = useMemo(
    () => ({
      onRemoveConfirm: canManageItems ? (item) => setRemoveTarget(item) : null,
      annotatorsRef,
      onAssign,
      autoAssign,
      gridRef,
    }),
    [onAssign, autoAssign, gridRef, canManageItems],
  );

  const onCellClicked = useCallback(
    (event) => {
      if (!event?.data) return;
      const colId = event.column?.getColId();
      if (
        colId === "actions" ||
        colId === "ag-Grid-SelectionColumn" ||
        colId === "assignedTo"
      )
        return;
      onItemClick?.(event.data);
    },
    [onItemClick],
  );

  const onSelectionChanged = useCallback(
    (event) => {
      const selectedNodes = event.api.getSelectedNodes();
      const ids = selectedNodes.map((n) => n.data?.id).filter(Boolean);
      const allIds = (data || []).map((d) => d.id);
      const currentSet = new Set(ids);

      // Sync with parent's selectedIds
      if (allIds.length === 0) return;

      // Check if all items are selected
      if (ids.length === allIds.length && selectedIds.size !== allIds.length) {
        onSelectAll?.();
      } else if (ids.length === 0 && selectedIds.size > 0) {
        // Deselect all - clear each selected item
        for (const id of selectedIds) {
          onSelectToggle?.(id);
        }
      } else {
        // Partial selection - sync individual items
        for (const id of allIds) {
          const inGrid = currentSet.has(id);
          const inParent = selectedIds.has(id);
          // Only toggle if state differs
          if (inGrid !== inParent) {
            onSelectToggle?.(id);
          }
        }
      }
    },
    [data, selectedIds, onSelectAll, onSelectToggle],
  );

  const onSortChanged = useCallback(
    (event) => {
      const addedColumn = event.api
        .getColumnState()
        .find((column) => column.colId === "created_at");
      onAddedSortChange?.(addedColumn?.sort === "asc" ? "asc" : "desc");
    },
    [onAddedSortChange],
  );

  const getRowId = useCallback((params) => params.data?.id, []);

  const CustomNoRowsOverlay = useCallback(
    () => <EmptyContent title="No items match your filters" />,
    [],
  );

  const handleConfirmRemove = () => {
    if (removeTarget && onRemove) {
      onRemove(removeTarget);
      setRemoveTarget(null);
    }
  };

  return (
    <>
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          flex: 1,
          overflow: "hidden",
        }}
      >
        <Box
          sx={{
            flex: 1,
            minHeight: 0,
            overscrollBehavior: "none",
          }}
        >
          <AgGridReact
            ref={gridRef}
            theme={agTheme}
            rowData={loading ? SKELETON_ROWS : data}
            columnDefs={columnDefs}
            defaultColDef={defaultColDef}
            context={gridContext}
            rowHeight={ROW_HEIGHT.default}
            headerHeight={32}
            pagination={false}
            animateRows={false}
            rowSelection={canSelectItems ? { mode: "multiRow" } : undefined}
            selectionColumnDef={selectionColumnDef}
            suppressRowClickSelection={canSelectItems}
            rowStyle={{ cursor: onItemClick ? "pointer" : "default" }}
            onCellClicked={onCellClicked}
            onSelectionChanged={canSelectItems ? onSelectionChanged : undefined}
            onSortChanged={onSortChanged}
            getRowId={getRowId}
            noRowsOverlayComponent={CustomNoRowsOverlay}
            onBodyScroll={(e) => {
              if (!hasNextPage || isFetchingNextPage) return;
              const { bottom } = e.api.getVerticalPixelRange();
              const totalHeight = e.api.getDisplayedRowCount() * ROW_HEIGHT.default;
              if (bottom >= totalHeight - 200) {
                onLoadMore?.();
              }
            }}
          />
        </Box>

        {/* Footer status */}
        <Box
          sx={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            py: 1.5,
            px: 2,
            fontSize: 11,
            color: "text.secondary",
            flexShrink: 0,
          }}
        >
          <Typography variant="caption" color="text.secondary">
            {data.length} of {totalCount} items
          </Typography>
          {isFetchingNextPage && (
            <Typography variant="caption" color="text.disabled">
              Loading more...
            </Typography>
          )}
        </Box>
      </Box>

      {/* Remove confirmation dialog */}
      <Dialog
        open={Boolean(removeTarget)}
        onClose={() => setRemoveTarget(null)}
        maxWidth={false}
        PaperProps={{ sx: { maxWidth: 560 } }}
        fullWidth
      >
        <DialogTitle>Remove Item</DialogTitle>
        <DialogContent>
          <DialogContentText>
            Are you sure you want to remove this item from the queue? This
            action cannot be undone.
          </DialogContentText>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setRemoveTarget(null)}>Cancel</Button>
          <Button
            onClick={handleConfirmRemove}
            color="error"
            variant="contained"
          >
            Remove
          </Button>
        </DialogActions>
      </Dialog>
    </>
  );
}

QueueItemsTable.propTypes = {
  data: PropTypes.array,
  loading: PropTypes.bool,
  totalCount: PropTypes.number,
  hasNextPage: PropTypes.bool,
  isFetchingNextPage: PropTypes.bool,
  onLoadMore: PropTypes.func,
  selectedIds: PropTypes.object.isRequired,
  onSelectToggle: PropTypes.func,
  onSelectAll: PropTypes.func,
  onRemove: PropTypes.func,
  onItemClick: PropTypes.func,
  annotators: PropTypes.array,
  onAssign: PropTypes.func,
  autoAssign: PropTypes.bool,
  gridRef: PropTypes.object,
  canManageItems: PropTypes.bool,
  canSelectItems: PropTypes.bool,
  addedSortDirection: PropTypes.oneOf(["asc", "desc"]),
  onAddedSortChange: PropTypes.func,
};
