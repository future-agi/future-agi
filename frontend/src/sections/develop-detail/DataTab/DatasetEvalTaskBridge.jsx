import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  CircularProgress,
  DialogActions,
  DialogContent,
  DialogTitle,
  List,
  ListItemButton,
  ListItemText,
  Menu,
  MenuItem,
  Typography,
} from "@mui/material";
import ClosableDialog from "src/components/custom-dialog/closable-dialog";
import { useLocation, useNavigate, useParams } from "react-router-dom";
import Iconify from "src/components/iconify";
import axios, { endpoints } from "src/utils/axios";
import { enqueueSnackbar } from "src/components/snackbar";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import {
  EVAL_TASK_DATASET_SOURCE_URL,
  buildDatasetTaskCreateUrl,
} from "src/sections/tasks/datasetSourceApi";

/**
 * 1-click Dataset -> Eval Task bridge inside the dataset DataTab.
 *
 * Lets a user either launch Eval Task creation pre-bound to the current
 * dataset (and selected rows, if any) OR attach & run an existing Eval Task
 * directly against this dataset.
 */
const DatasetEvalTaskBridge = ({
  datasetId: propDatasetId,
  datasetName = "",
  datasetVersionId = "",
  selectedRowIds = null,
  disabled = false,
}) => {
  const { dataset: routeDatasetId } = useParams();
  const navigate = useNavigate();
  const location = useLocation();
  const datasetId = propDatasetId || routeDatasetId || "";

  const [menuAnchor, setMenuAnchor] = useState(null);
  const [attachDialogOpen, setAttachDialogOpen] = useState(false);
  const [tasksLoading, setTasksLoading] = useState(false);
  const [attachingTaskId, setAttachingTaskId] = useState(null);
  const [existingTasks, setExistingTasks] = useState([]);

  if (!datasetId) return null;

  const handleCreateNewTask = () => {
    setMenuAnchor(null);
    const url = buildDatasetTaskCreateUrl({
      datasetId,
      datasetName,
      datasetVersionId,
      rowIds: selectedRowIds,
      returnTo: `${location.pathname}${location.search}`,
    });
    navigate(url);
  };

  const handleOpenAttachDialog = async () => {
    setMenuAnchor(null);
    setAttachDialogOpen(true);
    setTasksLoading(true);
    try {
      const listUrl =
        endpoints?.project?.getEvalTaskList?.() ||
        "/tracer/eval-task/list_eval_tasks/";
      const resp = await axios.get(listUrl, {
        params: { page_number: 0, page_size: 25, source_type: "dataset" },
      });
      const rows = resp?.data?.result?.table || resp?.data?.results || [];
      setExistingTasks(Array.isArray(rows) ? rows : []);
    } catch {
      setExistingTasks([]);
    } finally {
      setTasksLoading(false);
    }
  };

  const handleAttachExistingTask = async (task) => {
    if (!task?.id || attachingTaskId) return;
    setAttachingTaskId(task.id);
    try {
      await axios.post(EVAL_TASK_DATASET_SOURCE_URL, {
        task_id: task.id,
        dataset_id: datasetId,
        ...(datasetName ? { dataset_name: datasetName } : {}),
        ...(datasetVersionId ? { dataset_version_id: datasetVersionId } : {}),
        ...(Array.isArray(selectedRowIds) && selectedRowIds.length > 0
          ? { row_ids: selectedRowIds }
          : {}),
        run_immediately: true,
      });
      enqueueSnackbar(`Running "${task.name || "Eval task"}" on dataset`, {
        variant: "success",
      });
      setAttachDialogOpen(false);
      navigate(`/dashboard/tasks/${task.id}`);
    } catch (error) {
      enqueueSnackbar(
        getSafeActionErrorMessage(
          error,
          "Could not attach dataset to eval task.",
        ),
        { variant: "error" },
      );
    } finally {
      setAttachingTaskId(null);
    }
  };

  return (
    <>
      <Button
        size="small"
        variant="outlined"
        color="primary"
        disabled={disabled}
        data-testid="dataset-run-eval-task-btn"
        onClick={(e) => setMenuAnchor(e.currentTarget)}
        startIcon={<Iconify icon="solar:play-circle-linear" width={14} />}
        endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={12} />}
        sx={{ whiteSpace: "nowrap" }}
      >
        Run Eval Task
      </Button>

      <Menu
        anchorEl={menuAnchor}
        open={Boolean(menuAnchor)}
        onClose={() => setMenuAnchor(null)}
      >
        <MenuItem onClick={handleCreateNewTask}>
          New Eval Task for this dataset
        </MenuItem>
        <MenuItem onClick={handleOpenAttachDialog}>
          Attach &amp; run existing task
        </MenuItem>
      </Menu>

      <ClosableDialog
        open={attachDialogOpen}
        onClose={() => !attachingTaskId && setAttachDialogOpen(false)}
        maxWidth="xs"
        fullWidth
        aria-labelledby="attach-dataset-eval-task-title"
      >
        <DialogTitle id="attach-dataset-eval-task-title">
          Attach &amp; run existing Eval Task
        </DialogTitle>
        <DialogContent dividers>
          {tasksLoading ? (
            <Box sx={{ display: "flex", justifyContent: "center", py: 3 }}>
              <CircularProgress size={22} />
            </Box>
          ) : existingTasks.length === 0 ? (
            <Typography variant="body2" color="text.secondary">
              No eval tasks found yet. Create a new dataset eval task instead.
            </Typography>
          ) : (
            <List dense disablePadding>
              {existingTasks.map((task) => (
                <ListItemButton
                  key={task.id}
                  disabled={Boolean(attachingTaskId)}
                  onClick={() => handleAttachExistingTask(task)}
                >
                  <ListItemText
                    primary={task.name || task.id}
                    secondary={task.status ? `Status: ${task.status}` : null}
                  />
                </ListItemButton>
              ))}
            </List>
          )}
        </DialogContent>
        <DialogActions>
          <Button
            onClick={() => setAttachDialogOpen(false)}
            disabled={Boolean(attachingTaskId)}
          >
            Cancel
          </Button>
          <Button variant="contained" onClick={handleCreateNewTask}>
            New Eval Task
          </Button>
        </DialogActions>
      </ClosableDialog>
    </>
  );
};

DatasetEvalTaskBridge.propTypes = {
  datasetId: PropTypes.string,
  datasetName: PropTypes.string,
  datasetVersionId: PropTypes.string,
  selectedRowIds: PropTypes.arrayOf(PropTypes.string),
  disabled: PropTypes.bool,
};

export default DatasetEvalTaskBridge;
