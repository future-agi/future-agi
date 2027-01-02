import PropTypes from "prop-types";
import {
  Alert,
  DialogContent,
  DialogTitle,
  IconButton,
  DialogActions,
  Button,
  Typography,
  Box,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import { LoadingButton } from "@mui/lab";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { getInlineActionErrorMessage } from "src/utils/errorUtils";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import { useParams } from "react-router";
import {
  useDeleteColumnStore,
  useDevelopFilterStore,
} from "../states";
import { useDevelopDetailContext } from "../Context/DevelopDetailContext";
import { useDevelopDatasetList } from "src/api/develop/develop-detail";
import { notify } from "src/sections/common/ux/toast";
import { useCreatedColumnsStore } from "./Versions/changeSetStore";
import { runColumnMutation } from "./columnMutationRequest";

const ConfirmDeleteColumn = ({ dataset: datasetId }) => {
  const { deleteColumn, setDeleteColumn } = useDeleteColumnStore();
  const { dataset: urlDataset } = useParams();
  const dataset = urlDataset ?? datasetId;
  const { refreshGrid } = useDevelopDetailContext();
  const { data: datasetList } = useDevelopDatasetList();
  const queryClient = useQueryClient();
  const currentDataset = datasetList?.find((v) => v.datasetId === dataset);

  const {
    mutate: deleteColumnMutate,
    isPending: isLoading,
    error,
    reset: resetMutation,
  } = useMutation({
    networkMode: "always",
    meta: { errorHandled: true },
    mutationFn: (d) =>
      runColumnMutation((config) =>
        axios.delete(endpoints.develop.deleteColumn(dataset, d), config),
      ),
    onSuccess: () => {
      trackEvent(Events.deleteColumnSuccessful, {
        [PropertyName.columnType]: {
          dataset: currentDataset?.name,
          columnId: deleteColumn.id,
          deleted_column_name: deleteColumn.name,
        },
      });
      // integration (DV-01): say what happened; a column added with the pending
      // changes is no longer offered to Discard.
      if (deleteColumn?.id) {
        useCreatedColumnsStore.getState().remove(dataset, deleteColumn.id);
        const { filters, setFilters, resetFilters } =
          useDevelopFilterStore.getState();
        const remaining = filters.filter(
          (f) => f.columnId !== deleteColumn.id,
        );
        if (remaining.length !== filters.length) {
          if (remaining.length) setFilters(remaining);
          else resetFilters();
        }
      }
      notify(`Column “${deleteColumn?.name ?? ""}” deleted`, {
        variant: "success",
        key: "column-deleted",
      });
      setDeleteColumn(null);
      refreshGrid();
      queryClient.invalidateQueries({
        queryKey: ["json-column-schema", dataset],
      });
    },
  });
  // A refusal the workspace recovery handles shows one calm line.
  const errorMessage = error
    ? getInlineActionErrorMessage(error, "Couldn't delete the column")
    : null;

  const onConfirm = () => {
    deleteColumnMutate(deleteColumn?.id);
  };

  const onClose = () => {
    if (isLoading) return;
    resetMutation();
    setDeleteColumn(null);
  };

  return (
    <ClosableDialog
      closeLabel="Close delete column"
      open={Boolean(deleteColumn)}
      onClose={isLoading ? undefined : onClose}
      aria-labelledby="confirm-dialog-title"
      aria-describedby="confirm-dialog-description"
    >
      {isLoading && (
        <IconButton
          size="small"
          aria-label="Close delete column"
          disabled
          sx={{
            position: "absolute",
            top: 12,
            right: 12,
            zIndex: 1,
            color: "text.secondary",
          }}
        >
          <Iconify icon="solar:close-linear" width={16} />
        </IconButton>
      )}
      <DialogTitle
        sx={{
          gap: "10px",
          display: "flex",
          flexDirection: "column",
          padding: 2,
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
          }}
        >
          <Typography variant="h6">
            {`Delete column “${deleteColumn?.name ?? ""}”?`}
          </Typography>
        </Box>
        {/* integration (DV-01): columns are not versioned; say what goes. */}
        <Typography typography="s1" color="text.secondary">
          Deleting this column removes it and its values from the current dataset.
          This can&apos;t be undone.
        </Typography>
      </DialogTitle>
      {errorMessage && (
        <DialogContent>
          <Alert severity="error">{errorMessage}</Alert>
        </DialogContent>
      )}
      <DialogActions sx={{ padding: 2 }}>
        <Button
          onClick={onClose}
          disabled={isLoading}
          variant="outlined"
          size="small"
        >
          Cancel
        </Button>
        <LoadingButton
          onClick={onConfirm}
          variant="contained"
          autoFocus
          size="small"
          color="error"
          loading={isLoading}
        >
          Delete
        </LoadingButton>
      </DialogActions>
    </ClosableDialog>
  );
};

ConfirmDeleteColumn.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  onConfirm: PropTypes.func,
  isLoading: PropTypes.bool,
  dataset: PropTypes.string,
};

export default ConfirmDeleteColumn;
