import React, { useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { LoadingButton } from "@mui/lab";
import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { v4 as uuid } from "uuid";
import axios, { endpoints } from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import {
  useDevelopDatasetList,
  useGetDatasetColumns,
} from "src/api/develop/develop-detail";
import ClosableDialog from "src/components/custom-dialog/closable-dialog";
import { notifyProductionImport } from "src/sections/common/AddData/productionImportEvents";
import { getRequestErrorMessage } from "src/utils/errorUtils";
import { CHAT_COLUMNS, chatCells } from "./chatRow";

const NEW = "__new__";

/**
 * `Move to dataset` for a simulated chat: one row with its first message, last
 * reply and whole conversation, in a new dataset or in the matching columns of
 * an existing one. `values`: chatValues() of the chat.
 */
export default function AddChatToDatasetDialog({ values, onClose }) {
  const client = useQueryClient();
  const { data: datasets = [] } = useDevelopDatasetList();
  const [target, setTarget] = useState(NEW);
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const isNew = target === NEW;
  const columnsQ = useGetDatasetColumns(isNew ? null : target, {
    enabled: !isNew,
  });
  // A dataset made by a try whose row failed; the next try adds only the row.
  const made = useRef(null);
  // One row id per dataset, so a repeated request can't add the row twice.
  const rowIds = useRef(new Map());

  const cells = chatCells(
    values,
    isNew
      ? CHAT_COLUMNS.map((c) => ({ name: c.name, data_type: c.type }))
      : columnsQ.data ?? [],
  );
  const reason = isNew
    ? !name.trim() && "Name the new dataset."
    : columnsQ.isLoading
      ? "Reading the columns…"
      : columnsQ.error
        ? "The columns of this dataset could not be read."
        : !cells.length &&
          "This dataset has no input, output or conversation column to fill.";

  const add = async () => {
    setBusy(true);
    setError(null);
    try {
      let datasetId = isNew ? made.current?.id : target;
      if (!datasetId) {
        const created = await axios.post(
          endpoints.develop.createDatasetManually,
          {
            dataset_name: name.trim(),
            number_of_rows: 0,
            number_of_columns: CHAT_COLUMNS.length,
            columns: CHAT_COLUMNS,
          },
        );
        datasetId = created.data.result.dataset_id;
        made.current = { id: datasetId, name: name.trim() };
      }
      if (!rowIds.current.has(datasetId)) rowIds.current.set(datasetId, uuid());
      await axios.post(
        apiPath("/model-hub/develops/{dataset_id}/add_rows/", {
          dataset_id: datasetId,
        }),
        { rows: [{ id: rowIds.current.get(datasetId), cells }] },
      );
      notifyProductionImport(datasetId);
      enqueueSnackbar(
        `Chat added to ${
          isNew
            ? made.current.name
            : datasets.find((d) => d.datasetId === target)?.name ??
              "the dataset"
        }.`,
        { variant: "success" },
      );
      onClose();
    } catch (failure) {
      const message = getRequestErrorMessage(
        failure,
        "Could not add this chat. Try again.",
      );
      setError(
        isNew && made.current
          ? `${made.current.name} was created, but the chat is not in it yet. ${message}`
          : message,
      );
    } finally {
      client.invalidateQueries({ queryKey: ["develop"] });
      setBusy(false);
    }
  };

  return (
    <ClosableDialog open onClose={busy ? undefined : onClose} fullWidth>
      <DialogTitle>Add this chat to a dataset</DialogTitle>
      <DialogContent>
        <Stack spacing={2} sx={{ pt: 1 }}>
          <Typography variant="body2" color="text.secondary">
            {`Adds one row: the first message, the last reply and the conversation${
              isNew || !cells.length
                ? ""
                : `, in ${cells.map((cell) => cell.column_name).join(", ")}`
            }.`}
          </Typography>
          <TextField
            select
            label="Add to"
            value={target}
            disabled={busy || Boolean(made.current)}
            onChange={(event) => {
              setTarget(event.target.value);
              setError(null);
            }}
          >
            <MenuItem value={NEW}>New dataset</MenuItem>
            {datasets.map((dataset) => (
              <MenuItem key={dataset.datasetId} value={dataset.datasetId}>
                {dataset.name}
              </MenuItem>
            ))}
          </TextField>
          {isNew && (
            <TextField
              label="Dataset name"
              value={name}
              disabled={busy || Boolean(made.current)}
              onChange={(event) => setName(event.target.value)}
            />
          )}
          {error && <Alert severity="error">{error}</Alert>}
          {!isNew && reason && !error && (
            <Alert severity="info">{reason}</Alert>
          )}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        <LoadingButton
          variant="contained"
          loading={busy}
          disabled={Boolean(reason)}
          onClick={add}
        >
          Add chat
        </LoadingButton>
      </DialogActions>
    </ClosableDialog>
  );
}

AddChatToDatasetDialog.propTypes = {
  values: PropTypes.shape({
    input: PropTypes.string,
    output: PropTypes.string,
    conversation: PropTypes.object,
  }).isRequired,
  onClose: PropTypes.func.isRequired,
};
