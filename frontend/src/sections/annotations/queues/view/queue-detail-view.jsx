import React, { useState, useCallback, useMemo, useRef } from "react";
import { useParams, useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { useAuthContext } from "src/auth/hooks";
import FormSearchSelectFieldState from "src/components/FromSearchSelectField/FormSearchSelectFieldState";
import { LoadingButton } from "@mui/lab";
import {
  Box,
  Button,
  Checkbox,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  IconButton,
  LinearProgress,
  Menu,
  MenuItem,
  Stack,
  Tab,
  Tabs,
  ToggleButton,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  annotateKeys,
  annotationQueueKeys,
  queueItemKeys,
  useAnnotationQueueDetail,
  useQueueItems,
  useQueueProgress,
  useRemoveQueueItem,
  useBulkRemoveQueueItems,
  useBulkReviewItems,
  useAssignQueueItems,
  useDownloadAnnotationQueueExport,
  useUpdateAnnotationQueueStatus,
} from "src/api/annotation-queues/annotation-queues";
import QueueLoadError, {
  isQueueUnavailable,
} from "../components/queue-load-error";
import StatusBadge from "../components/status-badge";
import QueueItemsTable from "../items/queue-items-table";
import QueueItemsEmpty from "../items/queue-items-empty";
import AddItemsDialog from "../items/add-items-dialog";
import RemoveItemsDialog from "../items/remove-items-dialog";
import QueueSettingsTab from "./queue-settings-tab";
import QueueAnalyticsTab from "./queue-analytics-tab";
import QueueAgreementTab from "./queue-agreement-tab";
import PairwiseResultsSummary from "./pairwise-results-summary";
import ExportToDatasetDialog from "./export-to-dataset-dialog";
import AutomationRulesTab from "./automation-rules-tab";
import { paths } from "src/routes/paths";
import { enqueueSnackbar } from "src/components/snackbar";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";
import {
  QUEUE_ROLES,
  hasQueueRole,
  isPairwiseQueue,
  isQueueAnnotatorRole,
} from "../constants";
import {
  canOpenSubmissionWorkspace,
  resolveQueueItemWorkspaceMode,
} from "../annotate/annotation-view-mode";
import {
  ALL_SOURCE_VALUES,
  ALL_STATUS_VALUES,
  ITEM_SOURCE_FILTER_OPTIONS,
  ITEM_STATUS_FILTER_OPTIONS,
  buildQueueItemQueryFilters,
} from "./queue-item-filters";

const REVIEW_STATUS_OPTIONS = [
  { value: "", label: "All Reviews" },
  { value: "pending_review", label: "Pending Review" },
  { value: "approved", label: "Approved" },
  { value: "rejected", label: "Rejected" },
];

const pruneToMembers = (userIds, memberIds) =>
  new Set(Array.from(userIds).filter((uid) => memberIds.has(uid)));

const BULK_ASSIGN_CHOICE_LEFT_QUEUE_WARNING_ID =
  "bulk-assign-choice-left-queue-warning";

export default function QueueDetailView() {
  const { queueId } = useParams();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { user, role } = useAuthContext();
  // Writing a dataset, changing the queue and adding or removing its items need
  // workspace write access, whatever the queue role. Assigning and reviewing
  // items do not (ANNOTATION_QUEUE_ROLE_SCOPED_WRITE_PATHS).
  const canWrite = role
    ? Boolean(RolePermission.DATASETS[PERMISSIONS.CREATE][role])
    : true;
  const [filters, setFilters] = useState({
    status: ALL_STATUS_VALUES,
    source_type: ALL_SOURCE_VALUES,
    assigned_to: "",
    review_status: "",
  });
  // By name: the manager's tabs come in once the role is known.
  const [activeTab, setActiveTab] = useState("items");
  const [addDialogOpen, setAddDialogOpen] = useState(false);
  const [exportDialogOpen, setExportDialogOpen] = useState(false);
  const [exportMenuAnchor, setExportMenuAnchor] = useState(null);
  const [bulkAssignOpen, setBulkAssignOpen] = useState(false);
  const [bulkAssignUserIds, setBulkAssignUserIds] = useState(new Set());
  const [selectedIds, setSelectedIds] = useState(new Set());
  const [itemOrdering, setItemOrdering] = useState("-created_at");
  const gridRef = useRef(null);

  const {
    data: queue,
    error: queueError,
    refetch: refetchQueue,
  } = useAnnotationQueueDetail(queueId, { meta: { errorHandled: true } });
  const itemQueryFilters = useMemo(
    () => buildQueueItemQueryFilters(filters),
    [filters],
  );
  const {
    data: itemsData,
    isLoading,
    fetchNextPage,
    hasNextPage,
    isFetchingNextPage,
  } = useQueueItems(queueId, {
    ...itemQueryFilters,
    ordering: itemOrdering,
    limit: 25,
  });
  const { mutate: removeItem } = useRemoveQueueItem();
  const { mutate: bulkRemove, isPending: isBulkRemoving } =
    useBulkRemoveQueueItems();
  const { mutate: bulkReview, isPending: isBulkReviewing } =
    useBulkReviewItems();
  const { mutate: assignItems, isPending: isAssigningItems } =
    useAssignQueueItems();
  const { mutate: downloadExport, isPending: isDownloadingExport } =
    useDownloadAnnotationQueueExport();
  const { mutate: updateStatus, isPending: isUpdatingStatus } =
    useUpdateAnnotationQueueStatus();
  const { data: progress } = useQueueProgress(queueId);

  const items = useMemo(() => itemsData?.results || [], [itemsData?.results]);
  const totalCount = itemsData?.count || 0;

  const currentUserId = String(
    user?.id ||
      (typeof window !== "undefined"
        ? window.sessionStorage.getItem(SS_KEY_USER_ID)
        : "") ||
      "",
  );
  const myQueueMembership = useMemo(() => {
    if (!queue || !user) return null;
    if (Array.isArray(queue.viewer_roles) && queue.viewer_roles.length > 0) {
      return { role: queue.viewer_role, roles: queue.viewer_roles };
    }
    const annotators = queue.annotators || [];
    return annotators.find((a) => String(a.user_id) === currentUserId) || null;
  }, [queue, user, currentUserId]);

  const isPairwise = isPairwiseQueue(queue);
  const isManager = hasQueueRole(myQueueMembership, QUEUE_ROLES.MANAGER);
  // The settings and the rules are only there to be changed, so a workspace
  // Viewer does not get their tabs, whatever the queue role.
  const canManageWorkspaceQueue = isManager && canWrite;
  const canAnnotateQueue =
    hasQueueRole(myQueueMembership, QUEUE_ROLES.ANNOTATOR) || isManager;
  const canViewSubmissions =
    hasQueueRole(myQueueMembership, QUEUE_ROLES.REVIEWER) || isManager;

  const queueAnnotators = useMemo(
    () =>
      (queue?.annotators || []).filter(
        (annotator) => isQueueAnnotatorRole(annotator) && annotator.user_id,
      ),
    [queue?.annotators],
  );
  const queueAnnotatorIds = useMemo(
    () =>
      new Set(queueAnnotators.map((annotator) => String(annotator.user_id))),
    [queueAnnotators],
  );
  // Annotators can leave the queue while the bulk-assign dialog is open, and
  // one departed id fails the whole "set". Send only those still in the queue.
  const bulkAssignMemberIds = useMemo(
    () => pruneToMembers(bulkAssignUserIds, queueAnnotatorIds),
    [bulkAssignUserIds, queueAnnotatorIds],
  );
  // Every chosen annotator left: wait for a new choice rather than clearing.
  const bulkAssignChoiceLeftQueue =
    bulkAssignUserIds.size > 0 && bulkAssignMemberIds.size === 0;
  // With no annotators left at all, the "none configured" line shows instead.
  const showBulkAssignChoiceLeftQueueWarning =
    bulkAssignChoiceLeftQueue && queueAnnotators.length > 0;

  const queueItemCount = progress?.total ?? totalCount;
  const canStartWork =
    queueItemCount > 0 &&
    (queue?.status === "active" ||
      (queue?.status === "completed" && (progress?.skipped || 0) > 0));
  const canOpenSubmissions = canOpenSubmissionWorkspace({
    itemCount: queueItemCount,
    canViewSubmissions,
    queueStatus: queue?.status,
  });

  const selectedReviewableItems = useMemo(
    () =>
      items.filter(
        (item) =>
          selectedIds.has(item.id) && item.review_status === "pending_review",
      ),
    [items, selectedIds],
  );

  const currentTab =
    !canManageWorkspaceQueue &&
    (activeTab === "settings" || activeTab === "rules")
      ? "items"
      : activeTab;

  const handleBack = useCallback(() => {
    if (currentTab === "settings") {
      setActiveTab("items");
      return;
    }
    navigate(paths.dashboard.annotations.queues);
  }, [currentTab, navigate]);

  const clearSelectedItems = useCallback(() => {
    gridRef.current?.api?.deselectAll();
    setSelectedIds(new Set());
  }, []);

  const handleFilterChange = useCallback(
    (field, value) => {
      clearSelectedItems();
      setFilters((prev) => ({ ...prev, [field]: value, page: 0 }));
    },
    [clearSelectedItems],
  );

  const handleMultiFilterChange = useCallback(
    (field, value) => {
      clearSelectedItems();
      setFilters((prev) => ({
        ...prev,
        [field]: Array.isArray(value) ? value : [],
        page: 0,
      }));
    },
    [clearSelectedItems],
  );

  const handleSelectToggle = useCallback((id) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);

  const handleSelectAll = useCallback(() => {
    setSelectedIds((prev) => {
      if (prev.size === items.length) return new Set();
      return new Set(items.map((i) => i.id));
    });
  }, [items]);

  // What a removal is asked about: one row, or the selected ones. The ids stay
  // while the dialog closes.
  const [removal, setRemoval] = useState({ open: false, ids: [] });
  const closeRemoval = () => setRemoval((was) => ({ ...was, open: false }));
  const handleRemove = useCallback(
    (item) => setRemoval({ open: true, ids: [item.id], single: true }),
    [],
  );

  const handleBulkRemove = useCallback(() => {
    if (selectedIds.size === 0 || isBulkRemoving) return;
    setRemoval({ open: true, ids: Array.from(selectedIds) });
  }, [selectedIds, isBulkRemoving]);

  const handleConfirmRemove = () => {
    // The button can still be pressed while the dialog fades out.
    if (!removal.open) return;
    closeRemoval();
    if (removal.single) {
      removeItem({ queueId, itemId: removal.ids[0] });
      return;
    }
    bulkRemove(
      { queueId, itemIds: removal.ids },
      { onSuccess: clearSelectedItems },
    );
  };

  const handleBulkApprove = useCallback(() => {
    if (selectedReviewableItems.length === 0 || isBulkReviewing) return;
    bulkReview(
      {
        queueId,
        itemIds: selectedReviewableItems.map((item) => item.id),
        action: "approve",
      },
      { onSuccess: clearSelectedItems },
    );
  }, [
    bulkReview,
    clearSelectedItems,
    isBulkReviewing,
    queueId,
    selectedReviewableItems,
  ]);

  const handleAssign = useCallback(
    ({ itemIds, userIds, action }) => {
      assignItems({
        queueId,
        itemIds,
        userIds,
        action,
        assignees: queueAnnotators,
      });
    },
    [queueId, assignItems, queueAnnotators],
  );

  const handleOpenBulkAssign = useCallback(() => {
    setBulkAssignUserIds(new Set());
    setBulkAssignOpen(true);
  }, []);

  const allAssigneesSelected = useMemo(
    () =>
      queueAnnotators.length > 0 &&
      queueAnnotators.every((annotator) =>
        bulkAssignUserIds.has(String(annotator.user_id)),
      ),
    [queueAnnotators, bulkAssignUserIds],
  );

  const handleToggleAllAssignees = useCallback(() => {
    setBulkAssignUserIds(
      allAssigneesSelected
        ? new Set()
        : new Set(
            queueAnnotators.map((annotator) => String(annotator.user_id)),
          ),
    );
  }, [allAssigneesSelected, queueAnnotators]);

  const handleAddedSortChange = useCallback(
    (direction) => {
      clearSelectedItems();
      setItemOrdering(direction === "asc" ? "created_at" : "-created_at");
    },
    [clearSelectedItems],
  );

  const handleDownloadExport = useCallback(() => {
    setExportMenuAnchor(null);
    downloadExport({ queueId });
  }, [downloadExport, queueId]);

  const handleOpenAnnotationWorkspace = useCallback(
    (mode) => {
      // The annotation workspace chooses its first item from `/next-item/`.
      // Clear cached entry state so Start/Review sees newly added items,
      // current roles, progress, and queue metadata before selecting.
      queryClient.removeQueries({ queryKey: annotateKeys.nextItem(queueId) });
      queryClient.removeQueries({
        queryKey: annotationQueueKeys.detail(queueId),
      });
      queryClient.removeQueries({
        queryKey: annotationQueueKeys.progress(queueId),
      });
      queryClient.invalidateQueries({ queryKey: queueItemKeys.all(queueId) });
      navigate(`${paths.dashboard.annotations.annotate(queueId)}?mode=${mode}`);
    },
    [navigate, queryClient, queueId],
  );

  const handleOpenDatasetExport = useCallback(() => {
    setExportMenuAnchor(null);
    setExportDialogOpen(true);
  }, []);

  const handleApplyBulkAssign = useCallback(() => {
    if (
      selectedIds.size === 0 ||
      queueAnnotators.length === 0 ||
      bulkAssignChoiceLeftQueue ||
      isAssigningItems
    ) {
      return;
    }

    assignItems(
      {
        queueId,
        itemIds: Array.from(selectedIds),
        userIds: Array.from(bulkAssignMemberIds),
        action: "set",
        assignees: queueAnnotators,
      },
      {
        onSuccess: () => {
          setBulkAssignOpen(false);
          setBulkAssignUserIds(new Set());
          clearSelectedItems();
        },
      },
    );
  }, [
    assignItems,
    queueId,
    selectedIds,
    bulkAssignMemberIds,
    bulkAssignChoiceLeftQueue,
    queueAnnotators,
    isAssigningItems,
    clearSelectedItems,
  ]);

  const isEmpty =
    !isLoading &&
    items.length === 0 &&
    filters.status.length === ALL_STATUS_VALUES.length &&
    filters.source_type.length === ALL_SOURCE_VALUES.length &&
    !filters.assigned_to &&
    !filters.review_status;

  if (queueError && (!queue || isQueueUnavailable(queueError))) {
    return <QueueLoadError error={queueError} onRetry={refetchQueue} />;
  }

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100vh",
        backgroundColor: "background.paper",
      }}
    >
      {/* Header */}
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        useFlexGap
        flexWrap="wrap"
        sx={{ px: 3, pt: 3, pb: 2, minWidth: 0 }}
        flexShrink={0}
      >
        <IconButton
          aria-label={
            currentTab === "settings" ? "Back to queue items" : "Back to queues"
          }
          onClick={handleBack}
          size="small"
        >
          <Iconify icon="solar:arrow-left-linear" />
        </IconButton>
        <Typography variant="h2" sx={{ minWidth: 0 }} noWrap>
          {queue?.name || "Queue"}
        </Typography>
        {queue?.status && <StatusBadge status={queue.status} />}
        <Box sx={{ flex: "1 1 auto", minWidth: 0 }} />
        {isManager && queue?.status && queue.status !== "active" && (
          <ViewerLock
            locked={!canWrite}
            title="Viewers can't change a queue. Ask a workspace admin for Member access."
          >
            <Button
              variant="outlined"
              disabled={isUpdatingStatus || !canWrite}
              startIcon={<Iconify icon="solar:play-circle-linear" />}
              onClick={() => updateStatus({ id: queueId, status: "active" })}
            >
              Activate
            </Button>
          </ViewerLock>
        )}
        <Button
          variant="outlined"
          disabled={totalCount === 0 || isDownloadingExport}
          startIcon={<Iconify icon="solar:download-minimalistic-linear" />}
          endIcon={<Iconify icon="solar:alt-arrow-down-linear" />}
          onClick={(event) => setExportMenuAnchor(event.currentTarget)}
        >
          Export
        </Button>
        <Menu
          anchorEl={exportMenuAnchor}
          open={Boolean(exportMenuAnchor)}
          onClose={() => setExportMenuAnchor(null)}
        >
          <MenuItem onClick={handleDownloadExport}>
            <Iconify icon="solar:download-minimalistic-linear" sx={{ mr: 1 }} />
            Download
          </MenuItem>
          <ViewerLock
            locked={!canWrite}
            title="Viewers can't add items to a dataset. Ask a workspace admin for Member access."
          >
            <MenuItem disabled={!canWrite} onClick={handleOpenDatasetExport}>
              <Iconify icon="solar:archive-linear" sx={{ mr: 1 }} />
              Export to Dataset
            </MenuItem>
          </ViewerLock>
        </Menu>
        {canOpenSubmissions && (
          <Button
            variant={canAnnotateQueue ? "outlined" : "contained"}
            color="primary"
            startIcon={<Iconify icon="solar:checklist-bold" />}
            onClick={() => handleOpenAnnotationWorkspace("review")}
          >
            {queue?.requires_review ? "Review Items" : "View Submissions"}
          </Button>
        )}
        {canStartWork && canAnnotateQueue && (
          <Button
            variant="contained"
            color="primary"
            startIcon={<Iconify icon="solar:pen-linear" />}
            onClick={() => handleOpenAnnotationWorkspace("annotate")}
          >
            {queue?.status === "completed"
              ? "Resume Skipped"
              : "Start Annotating"}
          </Button>
        )}
      </Stack>

      {/* Progress */}
      {progress && progress.total > 0 && (
        <Box sx={{ mb: 2, flexShrink: 0, px: 3 }}>
          {/* User's own progress (if they have assigned items) */}
          {progress.user_progress && progress.user_progress.total > 0 && (
            <Box sx={{ mb: 1.5 }}>
              <Stack
                direction="row"
                justifyContent="space-between"
                sx={{ mb: 0.5 }}
              >
                <Typography variant="body2" color="text.secondary">
                  Your Progress: {progress.user_progress.completed}/
                  {progress.user_progress.total} completed
                </Typography>
                <Typography variant="body2" fontWeight={600}>
                  {progress.user_progress.progress_pct ?? 0}%
                </Typography>
              </Stack>
              <LinearProgress
                variant="determinate"
                value={progress.user_progress.progress_pct ?? 0}
                sx={{ height: 4, borderRadius: 2 }}
              />
            </Box>
          )}
          {/* Overall progress */}
          <Stack
            direction="row"
            justifyContent="space-between"
            sx={{ mb: 0.5 }}
          >
            <Typography variant="body2" color="text.secondary">
              Overall: {progress.completed}/{progress.total} completed
              {progress.pending > 0 && ` \u00b7 ${progress.pending} pending`}
              {progress.in_progress > 0 &&
                ` \u00b7 ${progress.in_progress} in progress`}
              {progress.in_review > 0 &&
                ` \u00b7 ${progress.in_review} in review`}
              {progress.skipped > 0 && ` \u00b7 ${progress.skipped} skipped`}
            </Typography>
            <Typography variant="body2" fontWeight={600}>
              {progress.progress_pct ?? 0}%
            </Typography>
          </Stack>
          <LinearProgress
            variant="determinate"
            value={progress.progress_pct ?? 0}
            sx={{
              height: 3,
              borderRadius: 2,
              backgroundColor: "action.disabled",
              "& .MuiLinearProgress-bar": {
                backgroundColor: "success.main",
              },
            }}
          />
        </Box>
      )}

      {/* Tabs */}
      {/* Design system tab rail: full-width hairline under the tabs, 12px to the toolbar. */}
      <Box sx={{ mb: 1.5, px: 3 }}>
        <Tabs
          value={currentTab}
          onChange={(_, v) => setActiveTab(v)}
          sx={{
            boxShadow: "none",
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Tab label="Items" value="items" />
          {canManageWorkspaceQueue && (
            <Tab label="Settings" value="settings" />
          )}
          <Tab label="Analytics" value="analytics" />
          <Tab label="Agreement" value="agreement" />
          {canManageWorkspaceQueue && <Tab label="Rules" value="rules" />}
        </Tabs>
      </Box>

      {currentTab === "settings" && (
        <Box sx={{ px: 3, overflow: "auto", flex: 1 }}>
          <QueueSettingsTab
            queue={queue}
            queueId={queueId}
            creatorId={queue?.created_by}
          />
        </Box>
      )}
      {currentTab === "analytics" && (
        <Box sx={{ px: 3, overflow: "auto", flex: 1 }}>
          {/* The votes are read by queue members only, as the server has it. */}
          {isPairwise && myQueueMembership && (
            <PairwiseResultsSummary
              queueId={queueId}
              canViewSubmissions={canViewSubmissions}
            />
          )}
          <QueueAnalyticsTab
            queueId={queueId}
            review={queue?.review}
            isManager={isManager}
          />
        </Box>
      )}
      {currentTab === "agreement" && (
        <Box sx={{ px: 3, overflow: "auto", flex: 1 }}>
          <QueueAgreementTab
            queueId={queueId}
            canViewSubmissions={canViewSubmissions}
          />
        </Box>
      )}
      {currentTab === "rules" && (
        <Box sx={{ px: 3, overflow: "auto", flex: 1 }}>
          <AutomationRulesTab queueId={queueId} queue={queue} />
        </Box>
      )}

      {/* Items tab */}
      {currentTab === "items" && (
        <Box
          sx={{
            display: "flex",
            flexDirection: "column",
            flex: 1,
            overflow: "hidden",
            px: 3,
          }}
        >
          {/* Toolbar */}
          {!isEmpty && (
            <Stack
              direction="row"
              alignItems="flex-start"
              justifyContent="space-between"
              useFlexGap
              flexWrap="wrap"
              mb={2}
              flexShrink={0}
              sx={{ gap: 1.5, minWidth: 0 }}
            >
              <Stack
                direction="row"
                spacing={2}
                useFlexGap
                flexWrap="wrap"
                sx={{ minWidth: 0, flex: "1 1 560px" }}
              >
                <FormSearchSelectFieldState
                  size="small"
                  value={filters.status}
                  onChange={(e) =>
                    handleMultiFilterChange("status", e.target.value)
                  }
                  options={ITEM_STATUS_FILTER_OPTIONS.map((o) => ({
                    label: o.label,
                    value: o.value,
                  }))}
                  placeholder="All Item Statuses"
                  multiple
                  checkbox
                  selectAll
                  multipleAllLabel="All Item Statuses"
                  showClear={false}
                  sx={{ minWidth: 160, flex: "1 1 170px" }}
                />
                {/* Every item of a pairwise queue is a pair. */}
                {!isPairwise && (
                  <FormSearchSelectFieldState
                    size="small"
                    value={filters.source_type}
                    onChange={(e) =>
                      handleMultiFilterChange("source_type", e.target.value)
                    }
                    options={ITEM_SOURCE_FILTER_OPTIONS.map((o) => ({
                      label: o.label,
                      value: o.value,
                    }))}
                    placeholder="All Sources"
                    multiple
                    checkbox
                    selectAll
                    multipleAllLabel="All Sources"
                    showClear={false}
                    sx={{ minWidth: 160, flex: "1 1 170px" }}
                  />
                )}
                {queue?.requires_review && (
                  <FormSearchSelectFieldState
                    size="small"
                    value={filters.review_status}
                    onChange={(e) =>
                      handleFilterChange("review_status", e.target.value)
                    }
                    options={REVIEW_STATUS_OPTIONS.map((o) => ({
                      label: o.label,
                      value: o.value,
                    }))}
                    placeholder="All Reviews"
                    showClear={!!filters.review_status}
                    sx={{ minWidth: 140, flex: "1 1 150px" }}
                  />
                )}
                <ToggleButton
                  value="mine"
                  selected={filters.assigned_to === "me"}
                  onChange={() =>
                    handleFilterChange(
                      "assigned_to",
                      filters.assigned_to === "me" ? "" : "me",
                    )
                  }
                  size="small"
                  sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
                >
                  My Items
                </ToggleButton>
              </Stack>

              <Stack
                direction="row"
                spacing={1}
                useFlexGap
                flexWrap="wrap"
                justifyContent="flex-end"
                sx={{
                  minWidth: 0,
                  flex: "0 1 auto",
                  "& .MuiButton-root": {
                    minWidth: 124,
                    flexShrink: 0,
                    whiteSpace: "nowrap",
                  },
                  "& .MuiButton-startIcon": {
                    flexShrink: 0,
                  },
                }}
              >
                {isManager && selectedIds.size > 0 && (
                  <>
                    <LoadingButton
                      variant="outlined"
                      size="medium"
                      onClick={handleOpenBulkAssign}
                      loading={isAssigningItems}
                      disabled={isAssigningItems || isBulkRemoving}
                    >
                      Assign Selected ({selectedIds.size})
                    </LoadingButton>
                    <ViewerLock
                      locked={!canWrite}
                      title="Viewers can't remove items from a queue. Ask a workspace admin for Member access."
                    >
                      <LoadingButton
                        color="error"
                        variant="outlined"
                        size="medium"
                        onClick={handleBulkRemove}
                        loading={isBulkRemoving}
                        disabled={isAssigningItems || !canWrite}
                      >
                        Remove Selected ({selectedIds.size})
                      </LoadingButton>
                    </ViewerLock>
                  </>
                )}
                {canViewSubmissions && selectedReviewableItems.length > 0 && (
                  <LoadingButton
                    variant="outlined"
                    size="medium"
                    color="success"
                    onClick={handleBulkApprove}
                    loading={isBulkReviewing}
                    disabled={isBulkReviewing}
                  >
                    Approve Selected ({selectedReviewableItems.length})
                  </LoadingButton>
                )}
                {isManager && (
                  <ViewerLock
                    locked={!canWrite}
                    title="Viewers can't add items to a queue. Ask a workspace admin for Member access."
                  >
                    <Button
                      variant="contained"
                      color="primary"
                      disabled={!canWrite}
                      startIcon={<Iconify icon="solar:add-linear" />}
                      onClick={() => setAddDialogOpen(true)}
                    >
                      {isPairwise ? "Add pair" : "Add Items"}
                    </Button>
                  </ViewerLock>
                )}
              </Stack>
            </Stack>
          )}

          {/* Content */}
          {isEmpty ? (
            <Box
              sx={{
                display: "flex",
                justifyContent: "center",
                alignItems: "center",
                flex: 1,
              }}
            >
              <QueueItemsEmpty
                isPairwise={isPairwise}
                canWrite={canWrite}
                onAddClick={
                  isManager ? () => setAddDialogOpen(true) : undefined
                }
              />
            </Box>
          ) : (
            <QueueItemsTable
              gridRef={gridRef}
              data={items}
              loading={isLoading}
              totalCount={totalCount}
              hasNextPage={hasNextPage}
              isFetchingNextPage={isFetchingNextPage}
              onLoadMore={fetchNextPage}
              selectedIds={selectedIds}
              onSelectToggle={handleSelectToggle}
              onSelectAll={handleSelectAll}
              onRemove={canManageWorkspaceQueue ? handleRemove : undefined}
              onItemClick={(item) => {
                const assignedUsers = item?.assigned_users || [];
                // Default queue items start unassigned, so its annotators may
                // take any item that nobody is assigned to.
                const isOpenDefaultItem =
                  queue?.is_default &&
                  canAnnotateQueue &&
                  assignedUsers.length === 0;
                const assignedToOther =
                  queue?.auto_assign === false &&
                  !isOpenDefaultItem &&
                  !assignedUsers?.some((a) => String(a.id) === currentUserId);
                if (assignedToOther && !canViewSubmissions && !isManager) {
                  enqueueSnackbar(
                    "You cannot annotate items that are not assigned to you",
                    { variant: "warning" },
                  );
                  return;
                }
                if (
                  queue?.status === "active" ||
                  queue?.status === "completed"
                ) {
                  const mode = resolveQueueItemWorkspaceMode({
                    item,
                    canViewSubmissions,
                    canAnnotate: canAnnotateQueue,
                  });
                  navigate(
                    `${paths.dashboard.annotations.annotate(queueId)}?itemId=${item.id}&mode=${mode}`,
                  );
                } else {
                  enqueueSnackbar(
                    "You can only annotate when the queue is in active state. Manage status in settings tab",
                    { variant: "info" },
                  );
                }
              }}
              annotators={queueAnnotators}
              onAssign={isManager ? handleAssign : undefined}
              autoAssign={queue?.auto_assign ?? false}
              canManageItems={isManager && canWrite}
              canSelectItems={isManager || canViewSubmissions}
              addedSortDirection={
                itemOrdering === "created_at" ? "asc" : "desc"
              }
              onAddedSortChange={handleAddedSortChange}
            />
          )}
        </Box>
      )}

      <AddItemsDialog
        open={addDialogOpen}
        onClose={() => setAddDialogOpen(false)}
        queueId={queueId}
        queue={queue}
      />

      <RemoveItemsDialog
        open={removal.open}
        queueId={queueId}
        itemIds={removal.ids}
        onClose={closeRemoval}
        onConfirm={handleConfirmRemove}
      />

      <ExportToDatasetDialog
        open={exportDialogOpen}
        onClose={() => setExportDialogOpen(false)}
        queueId={queueId}
      />

      <Dialog
        open={bulkAssignOpen}
        onClose={() => {
          if (!isAssigningItems) setBulkAssignOpen(false);
        }}
        maxWidth={false}
        PaperProps={{ sx: { maxWidth: 560 } }}
        fullWidth
      >
        <DialogTitle>Assign Selected Items</DialogTitle>
        <DialogContent>
          <Stack spacing={0.5} sx={{ mt: 1 }}>
            {queueAnnotators.length > 1 && (
              <Stack direction="row" spacing={1}>
                <Button
                  size="small"
                  onClick={handleToggleAllAssignees}
                  disabled={isAssigningItems}
                >
                  {allAssigneesSelected ? "Deselect All" : "Select All"}
                </Button>
                <Button
                  size="small"
                  onClick={() => setBulkAssignUserIds(new Set())}
                  disabled={isAssigningItems}
                >
                  Select None
                </Button>
              </Stack>
            )}
            {queueAnnotators.map((annotator) => {
              const uid = String(annotator.user_id);
              return (
                <FormControlLabel
                  key={uid}
                  control={
                    <Checkbox
                      checked={bulkAssignUserIds.has(uid)}
                      disabled={isAssigningItems}
                      onChange={(event) => {
                        setBulkAssignUserIds((prev) => {
                          const next = pruneToMembers(prev, queueAnnotatorIds);
                          if (event.target.checked) next.add(uid);
                          else next.delete(uid);
                          return next;
                        });
                      }}
                    />
                  }
                  label={annotator.name || annotator.email}
                />
              );
            })}
            {queueAnnotators.length === 0 && (
              <Typography variant="body2" color="text.secondary">
                No annotators are configured for this queue.
              </Typography>
            )}
            {showBulkAssignChoiceLeftQueueWarning && (
              <Typography
                id={BULK_ASSIGN_CHOICE_LEFT_QUEUE_WARNING_ID}
                role="status"
                aria-live="polite"
                variant="body2"
                color="status.warning.fg"
              >
                The annotators you chose are no longer in this queue. Choose
                again to assign or clear these items.
              </Typography>
            )}
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button
            onClick={() => setBulkAssignOpen(false)}
            disabled={isAssigningItems}
          >
            Cancel
          </Button>
          <LoadingButton
            variant="contained"
            onClick={handleApplyBulkAssign}
            loading={isAssigningItems}
            disabled={
              queueAnnotators.length === 0 ||
              selectedIds.size === 0 ||
              bulkAssignChoiceLeftQueue
            }
            aria-describedby={
              showBulkAssignChoiceLeftQueueWarning
                ? BULK_ASSIGN_CHOICE_LEFT_QUEUE_WARNING_ID
                : undefined
            }
          >
            Assign
          </LoadingButton>
        </DialogActions>
      </Dialog>
    </Box>
  );
}
