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
  Typography,
} from "@mui/material";
import ClosableDialog from "src/components/custom-dialog/closable-dialog";
import { useNavigate } from "react-router-dom";
import axios from "src/utils/axios";
import { enqueueSnackbar } from "src/components/snackbar";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import { EVAL_TASK_DATASET_SOURCE_URL } from "src/sections/tasks/datasetSourceApi";
import { useEvalTaskList } from "src/api/develop/eval-task-list";

/**
 * `Run eval task ▾ › Attach & run existing task`: lists the existing Eval
 * Tasks and attaches this dataset to the picked one, then runs it.
 * `onCreateNew` is the menu's other option, offered here too.
 */
const DatasetEvalTaskBridge = ({
  datasetId,
  onClose,
  onCreateNew,
  datasetName = "",
  datasetVersionId = "",
  selectedRowIds = null,
}) => {
  const navigate = useNavigate();
  const [attachingTaskId, setAttachingTaskId] = useState(null);
  const tasks = useEvalTaskList({ enabled: Boolean(datasetId) });
  const existingTasks = tasks.data ?? [];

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

  if (!datasetId) return null;

  let body;
  if (tasks.isLoading) {
    body = (
      <Box sx={{ display: "flex", justifyContent: "center", py: 3 }}>
        <CircularProgress size={22} />
      </Box>
    );
  } else if (tasks.isError) {
    body = (
      <Box role="alert" sx={{ display: "flex", alignItems: "center", gap: 1 }}>
        <Typography variant="body2" color="error.main" sx={{ flex: 1 }}>
          Couldn&apos;t load eval tasks.
        </Typography>
        <Button size="small" onClick={() => tasks.refetch()}>
          Retry
        </Button>
      </Box>
    );
  } else if (existingTasks.length === 0) {
    body = (
      <Typography variant="body2" color="text.secondary">
        No eval tasks found yet. Create a new dataset eval task instead.
      </Typography>
    );
  } else {
    body = (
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
    );
  }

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
      <DialogContent dividers>{body}</DialogContent>
      <DialogActions>
        <Button onClick={onClose} disabled={Boolean(attachingTaskId)}>
          Cancel
        </Button>
        <Button
          variant="contained"
          onClick={() => {
            onClose();
            onCreateNew();
          }}
        >
          New Eval Task
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
};

DatasetEvalTaskBridge.propTypes = {
  datasetId: PropTypes.string,
  onClose: PropTypes.func.isRequired,
  onCreateNew: PropTypes.func.isRequired,
  datasetName: PropTypes.string,
  datasetVersionId: PropTypes.string,
  selectedRowIds: PropTypes.arrayOf(PropTypes.string),
};

export default DatasetEvalTaskBridge;
