import { useState, useCallback, useRef, useEffect } from "react";
import {
  Box,
  Button,
  MenuItem,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import { LoadingButton } from "@mui/lab";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import SvgColor from "src/components/svg-color";
import { ConfirmDialog } from "src/components/custom-dialog";
import {
  useAnnotationQueuesList,
  useUpdateAnnotationQueueStatus,
  useDeleteAnnotationQueue,
  useRestoreAnnotationQueue,
} from "src/api/annotation-queues/annotation-queues";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import AnnotationsPageLayout from "../../view/annotations-page-layout";
import AnnotationQueueTable from "../annotation-queue-table";
import AnnotationQueueEmpty from "../annotation-queue-empty";
import CreateQueueDrawer from "../create-queue-drawer";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";

const STATUS_OPTIONS = [
  { value: "", label: "All Statuses" },
  { value: "draft", label: "Draft" },
  { value: "active", label: "Active" },
  { value: "paused", label: "Paused" },
  { value: "completed", label: "Completed" },
];

export default function AnnotationQueuesView() {
  const { role } = useAuthContext();
  const canWrite = RolePermission.DATASETS[PERMISSIONS.CREATE][role];
  const [filters, setFilters] = useState({
    search: "",
    status: "",
    page: 0,
    limit: 10,
    include_counts: true,
    archived: false,
  });

  const [drawerOpen, setDrawerOpen] = useState(false);
  const [editQueue, setEditQueue] = useState(null);
  const [archiveQueue, setArchiveQueue] = useState(null);
  const [completeConfirm, setCompleteConfirm] = useState(null);

  const { data, isLoading } = useAnnotationQueuesList({
    ...filters,
    page: filters.page + 1, // API is 1-indexed
  });
  const { mutate: updateStatus } = useUpdateAnnotationQueueStatus();
  const { mutate: deleteQueue, isPending: isDeleting } =
    useDeleteAnnotationQueue();
  const { mutate: restoreQueue } = useRestoreAnnotationQueue();

  const results = data?.results || [];
  const count = data?.count || 0;

  useEffect(() => {
    if (
      typeof data?.current_page === "number" &&
      data.current_page >= 1 &&
      data.current_page - 1 !== filters.page
    ) {
      setFilters((prev) =>
        prev.page === data.current_page - 1
          ? prev
          : { ...prev, page: data.current_page - 1 },
      );
    }
  }, [data?.current_page, filters.page]);

  const [searchInput, setSearchInput] = useState("");
  const searchTimerRef = useRef(null);

  useEffect(() => () => clearTimeout(searchTimerRef.current), []);

  const handleSearch = useCallback((event) => {
    const value = event.target.value;
    setSearchInput(value);
    clearTimeout(searchTimerRef.current);
    searchTimerRef.current = setTimeout(() => {
      setFilters((prev) => ({ ...prev, search: value, page: 0 }));
    }, 300);
  }, []);

  const handleStatusFilter = useCallback((event) => {
    setFilters((prev) => ({ ...prev, status: event.target.value, page: 0 }));
  }, []);

  const handlePageChange = useCallback((newPage) => {
    setFilters((prev) => ({ ...prev, page: newPage }));
  }, []);

  const handleRowsPerPageChange = useCallback((newRowsPerPage) => {
    setFilters((prev) => ({ ...prev, limit: newRowsPerPage, page: 0 }));
  }, []);

  const handleArchiveViewChange = useCallback((_, value) => {
    if (value === null) return;
    setFilters((prev) => ({
      ...prev,
      archived: value === "archived",
      page: 0,
    }));
  }, []);

  const handleEdit = useCallback((queue) => {
    setEditQueue(queue);
    setDrawerOpen(true);
  }, []);

  const handleDuplicate = useCallback((queue) => {
    setEditQueue({
      ...queue,
      id: undefined,
      name: `Copy of ${queue.name}`,
      status: "draft",
      _isDuplicate: true,
      _sourceQueueId: queue.id,
    });
    setDrawerOpen(true);
  }, []);

  const handleArchive = useCallback((queue) => {
    setArchiveQueue(queue);
  }, []);

  const handleRestore = useCallback(
    (queue) => {
      restoreQueue(queue.id, {
        onSuccess: () => {
          enqueueSnackbar("Queue restored.", { variant: "success" });
        },
      });
    },
    [restoreQueue],
  );

  const handleConfirmDelete = useCallback(() => {
    if (!archiveQueue) return;
    deleteQueue(archiveQueue.id, {
      onSuccess: () => {
        const queueId = archiveQueue.id;
        // Soft archive — explicit Undo button so users who clicked the
        // wrong queue can recover instantly. The server also restores a
        // default queue when a queue manager opens its source, but not for
        // anyone else, so do not promise that it comes back by itself.
        enqueueSnackbar(
          archiveQueue.is_default
            ? "Default queue archived. Rules and new annotations stop until a queue manager restores it."
            : "Queue archived. Rules paused.",
          {
            variant: "info",
            action: () => (
              <Button
                color="inherit"
                size="small"
                onClick={() => restoreQueue(queueId)}
              >
                Undo
              </Button>
            ),
          },
        );
        setArchiveQueue(null);
      },
    });
  }, [archiveQueue, deleteQueue, restoreQueue]);

  const handleStatusChange = useCallback(
    (queue, newStatus) => {
      if (newStatus === "completed") {
        const total = queue.item_count ?? 0;
        const done = queue.completed_count ?? 0;
        if (total > 0 && done < total) {
          setCompleteConfirm(queue);
          return;
        }
      }
      updateStatus({ id: queue.id, status: newStatus });
    },
    [updateStatus],
  );

  const handleConfirmComplete = useCallback(() => {
    if (completeConfirm) {
      updateStatus({ id: completeConfirm.id, status: "completed" });
      setCompleteConfirm(null);
    }
  }, [completeConfirm, updateStatus]);

  const handleCreateNew = useCallback(() => {
    setEditQueue(null);
    setDrawerOpen(true);
  }, []);

  const handleDrawerClose = useCallback(() => {
    setDrawerOpen(false);
    setEditQueue(null);
  }, []);

  const isEmpty =
    !filters.archived &&
    !isLoading &&
    results.length === 0 &&
    !filters.search &&
    !filters.status;

  return (
    <AnnotationsPageLayout
      title="Annotation queues"
      description="Send traces, dataset rows and calls to reviewers to label, score and correct."
      headerActions={
        <Button
          variant="outlined"
          size="small"
          sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
          startIcon={<SvgColor width={14} src="/assets/icons/agent/docs.svg" />}
          onClick={() => {
            window.open(
              "https://docs.futureagi.com/docs/sdk/annotation-queues/",
              "_blank",
            );
          }}
        >
          View Docs
        </Button>
      }
      // The toolbar stays when no active queues remain (as on the Labels
      // tab): the Archived toggle is the only way back to archived queues.
      toolbar={
        <>
          <FormSearchField
            size="small"
            placeholder="Search"
            searchQuery={searchInput}
            onChange={handleSearch}
            sx={{ width: 280 }}
          />
          <ToggleButtonGroup
            exclusive
            size="small"
            value={filters.archived ? "archived" : "active"}
            onChange={handleArchiveViewChange}
          >
            <ToggleButton value="active">Active</ToggleButton>
            <ToggleButton value="archived">Archived</ToggleButton>
          </ToggleButtonGroup>
          <TextField
            size="small"
            select
            value={filters.status}
            onChange={handleStatusFilter}
            sx={{ minWidth: 160 }}
            SelectProps={{
              displayEmpty: true,
              renderValue: (v) =>
                STATUS_OPTIONS.find((o) => o.value === v)?.label ||
                "All Statuses",
            }}
          >
            {STATUS_OPTIONS.map((opt) => (
              <MenuItem key={opt.value} value={opt.value}>
                {opt.label}
              </MenuItem>
            ))}
          </TextField>
          <Box sx={{ flex: 1 }} />
          <ViewerLock
            locked={Boolean(role) && !canWrite}
            title="Viewers can't create annotation queues. Ask a workspace admin for Member access."
          >
            <Button
              variant="contained"
              color="primary"
              startIcon={<Iconify icon="solar:add-linear" />}
              onClick={handleCreateNew}
              disabled={!canWrite}
            >
              Create Queue
            </Button>
          </ViewerLock>
        </>
      }
    >
      {isEmpty ? (
        <AnnotationQueueEmpty onCreateClick={handleCreateNew} />
      ) : (
        <AnnotationQueueTable
          data={results}
          loading={isLoading}
          page={filters.page}
          rowsPerPage={filters.limit}
          totalCount={count}
          onPageChange={handlePageChange}
          onRowsPerPageChange={handleRowsPerPageChange}
          onEdit={handleEdit}
          onDuplicate={handleDuplicate}
          onArchive={handleArchive}
          onRestore={handleRestore}
          onStatusChange={handleStatusChange}
          archivedView={filters.archived}
        />
      )}

      <CreateQueueDrawer
        open={drawerOpen}
        onClose={handleDrawerClose}
        editQueue={editQueue}
      />

      <ConfirmDialog
        open={!!archiveQueue}
        onClose={() => setArchiveQueue(null)}
        title="Archive Queue"
        content={
          <>
            <Typography>
              Archive <strong>{archiveQueue?.name}</strong>?
            </Typography>
            <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
              Automation rules will pause and items will be hidden, but
              everything stays recoverable.
              {archiveQueue?.is_default
                ? " This is a default queue, so nobody can add annotations from its project, dataset or agent until a queue manager restores it."
                : " You can restore from the archived tab any time."}
            </Typography>
          </>
        }
        action={
          <LoadingButton
            size="small"
            variant="contained"
            color="warning"
            loading={isDeleting}
            onClick={handleConfirmDelete}
          >
            Archive
          </LoadingButton>
        }
      />

      <ConfirmDialog
        open={!!completeConfirm}
        onClose={() => setCompleteConfirm(null)}
        title="Complete Queue"
        content={
          <>
            <Typography>
              Some items in <strong>{completeConfirm?.name}</strong> are still
              pending annotation or review.
            </Typography>
            <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
              Are you sure you want to mark this queue as completed?
            </Typography>
          </>
        }
        action={
          <Button
            size="small"
            variant="contained"
            color="primary"
            onClick={handleConfirmComplete}
          >
            Complete
          </Button>
        }
      />
    </AnnotationsPageLayout>
  );
}
