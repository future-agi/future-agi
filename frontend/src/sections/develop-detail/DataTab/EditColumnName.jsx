import { zodResolver } from "@hookform/resolvers/zod";
import { LoadingButton } from "@mui/lab";
import {
  Alert,
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import React, { useEffect } from "react";
import { getInlineActionErrorMessage } from "src/utils/errorUtils";
import { useForm } from "react-hook-form";
import { useParams } from "react-router";
import { z } from "zod";
import axios, { endpoints } from "src/utils/axios";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "src/components/snackbar";
import { trackEvent, Events, PropertyName } from "src/utils/Mixpanel";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";
import {
  useDevelopFilterStoreShallow,
  useEditColumnNameStore,
} from "../states";
import { useDevelopDetailContext } from "../Context/DevelopDetailContext";
import { useSearchParams } from "react-router-dom";
import PropTypes from "prop-types";
import { runColumnMutation } from "./columnMutationRequest";

const EditColumnName = ({ onSuccess }) => {
  const { dataset: paramId } = useParams();
  const [searchParams] = useSearchParams();
  const queryClient = useQueryClient();

  const dataset = paramId ?? searchParams.get("datasetId");
  const { editColumnName, setEditColumnName } = useEditColumnNameStore();
  const { refreshGrid } = useDevelopDetailContext();
  const resetFilters = useDevelopFilterStoreShallow((s) => s.resetFilters);

  const onClose = () => {
    setEditColumnName(null);
  };

  const defaultValues = { newColumnName: editColumnName?.name };

  const {
    control,
    handleSubmit,
    reset: formReset,
  } = useForm({
    defaultValues,
    resolver: zodResolver(
      z.object({
        newColumnName: z.string().trim().min(1, "Column name is required"),
      }),
    ),
  });

  useEffect(() => {
    if (!editColumnName) return;
    formReset({ newColumnName: editColumnName?.name });
  }, [editColumnName, formReset]);

  const {
    mutate: updateColumn,
    isPending,
    error,
    reset: resetMutation,
  } = useMutation({
    networkMode: "always",
    meta: { errorHandled: true },
    mutationFn: (d) =>
      runColumnMutation((config) =>
        axios.put(
          endpoints.develop.updateColumnName(dataset, editColumnName.id),
          d,
          config,
        ),
      ),
    onSuccess: (_res, data) => {
      trackEvent(Events.editColumnNameSuccessful, {
        [PropertyName.columnName]: {
          dataset,
          columnId: editColumnName.id,
          old_column_name: editColumnName.name,
          new_column_name: data.new_column_name,
        },
      });
      enqueueSnackbar("Column name updated successfully", {
        variant: "success",
      });
      onSuccess?.(null, true);
      refreshGrid();
      resetFilters();
      // Invalidate derived variables cache since column names affect dot notation paths
      queryClient.invalidateQueries({
        queryKey: ["dataset-derived-variables", dataset],
      });
      queryClient.invalidateQueries({
        predicate: (query) =>
          query.queryKey[0] === "derived-variables" ||
          query.queryKey[0] === "derived-variable-schema",
      });
      queryClient.invalidateQueries({
        queryKey: ["json-column-schema", dataset],
      });
      onCloseCallback();
    },
  });
  // A refusal the workspace recovery handles shows one calm line.
  const errorMessage = error
    ? getInlineActionErrorMessage(error, "Couldn't save the column")
    : null;

  const onCloseCallback = () => {
    formReset();
    onClose();
    resetMutation();
  };

  const handleClose = () => {
    if (!isPending) onCloseCallback();
  };

  const onSubmit = (data) => {
    // @ts-ignore
    updateColumn({ new_column_name: data.newColumnName });
  };

  return (
    <ClosableDialog
      closeLabel="Close edit column name"
      open={Boolean(editColumnName)}
      onClose={isPending ? undefined : handleClose}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 720 } }}
      fullWidth
    >
      {isPending && (
        <IconButton
          size="small"
          aria-label="Close edit column name"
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
          <Typography fontWeight={600} fontSize="14px">
            Edit Column Name
          </Typography>
        </Box>
      </DialogTitle>
      <form onSubmit={handleSubmit(onSubmit)}>
        <DialogContent
          sx={{
            paddingTop: 0.5,
          }}
        >
          {errorMessage && (
            <Alert severity="error" sx={{ mb: 2 }}>
              {errorMessage}
            </Alert>
          )}
          <FormTextFieldV2
            disabled={isPending}
            autoFocus
            label="Column Name"
            placeholder="Enter column name"
            size="small"
            control={control}
            fieldName="newColumnName"
            fullWidth
          />
        </DialogContent>
        <DialogActions sx={{ padding: 2 }}>
          <Button onClick={handleClose} disabled={isPending} variant="outlined">
            Cancel
          </Button>
          <LoadingButton
            variant="contained"
            color="primary"
            loading={isPending}
            type="submit"
          >
            Save
          </LoadingButton>
        </DialogActions>
      </form>
    </ClosableDialog>
  );
};

EditColumnName.propTypes = {
  onSuccess: PropTypes.func,
};

export default EditColumnName;
