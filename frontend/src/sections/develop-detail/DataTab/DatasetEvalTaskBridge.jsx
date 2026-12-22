import React, { useEffect, useState } from "react";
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
  Typography,
} from "@mui/material";
import ClosableDialog from "src/components/custom-dialog/closable-dialog";
import { useLocation, useNavigate } from "react-router-dom";
import axios, { endpoints } from "src/utils/axios";
import { enqueueSnackbar } from "src/components/snackbar";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import {
  EVAL_TASK_DATASET_SOURCE_URL,
  buildDatasetTaskCreateUrl,
} from "src/sections/tasks/datasetSourceApi";
import { EVAL_TASK_INTENT } from "./datasetEvalTaskAction";

/**
 * 1-click Dataset -> Eval Task bridge. The toolbar's `Run eval task ▾`
 * (see datasetEvalTaskAction.js) mounts this with the picked `intent`:
 *   "new"    opens Eval Task creation pre-bound to this dataset (and rows);
 *   "attach" lists existing Eval Tasks to attach & run on this dataset.
 * Mounted only once picked, so the toolbar needs no router until then.
 */
const DatasetEvalTaskBridge = ({
  datasetId,
  intent,
  onClose,
  datasetName = "",
  datasetVersionId = "",
  selectedRowIds = null,
}) => {
  const navigate = useNavigate();
  const location = useLocation();

  const [tasksLoading, setTasksLoading] = useState(
    intent === EVAL_TASK_INTENT.ATTACH,
  );
  const [attachingTaskId, setAttachingTaskId] = useState(null);
  const [existingTasks, setExistingTasks] = useState([]);

  const handleCreateNewTask = () => {
    const url = buildDatasetTaskCreateUrl({
      datasetId,
      datasetName,
      datasetVersionId,
      rowIds: selectedRowIds,
      returnTo: `${location.pathname}${location.search}`,
    });
    onClose();
    navigate(url);
  };

  useEffect(() => {
    if (!datasetId) return undefined;
    if (intent === EVAL_TASK_INTENT.NEW) {
      handleCreateNewTask();
      return undefined;
    }
    let live = true;
    const listUrl =
      endpoints?.project?.getEvalTaskList?.() ||
      "/tracer/eval-task/list_eval_tasks/";
    axios
      .get(listUrl, { params: { page_number: 0, page_size: 25 } })
      .then(
        (resp) => {
          const rows = resp?.data?.result?.table || resp?.data?.results || [];
          if (live) setExistingTasks(Array.isArray(rows) ? rows : []);
        },
        () => {
          if (live) setExistingTasks([]);
        },
      )
      .finally(() => {
        if (live) setTasksLoading(false);
      });
    return () => {
      live = false;
    };
    // Runs once per pick: the toolbar remounts this for each one.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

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
      onClose();
      navigate(`/dashboard/tasks/${task.id}`);
    } catch (error) {
      enqueueSnackbar(
        getSafeActionErrorMessage(
          error,
          "Could not attach dataset to eval task.",
        ),
        { variant: "error" },
      );
      setAttachingTaskId(null);
    }
  };

  if (!datasetId || intent !== EVAL_TASK_INTENT.ATTACH) return null;

  return (
    <ClosableDialog
      open
      onClose={() => !attachingTaskId && onClose()}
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
        <Button onClick={onClose} disabled={Boolean(attachingTaskId)}>
          Cancel
        </Button>
        <Button variant="contained" onClick={handleCreateNewTask}>
          New Eval Task
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
};

DatasetEvalTaskBridge.propTypes = {
  datasetId: PropTypes.string,
  intent: PropTypes.oneOf(Object.values(EVAL_TASK_INTENT)).isRequired,
  onClose: PropTypes.func.isRequired,
  datasetName: PropTypes.string,
  datasetVersionId: PropTypes.string,
  selectedRowIds: PropTypes.arrayOf(PropTypes.string),
};

export default DatasetEvalTaskBridge;
