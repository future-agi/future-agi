import React, { useEffect, useId, useMemo, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import MenuItem from "@mui/material/MenuItem";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { enqueueSnackbar } from "notistack";

import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";

import { apiErrorMessage } from "../api";
import { useGatewayAdmin } from "../../hooks/useGatewayAdmin";
import {
  useCreateRegistryEntry,
  useUpdateRegistryEntry,
} from "./useMCPRegistry";
import {
  MAX_LENGTH,
  NAME_HELP,
  REVIEW_STATUSES,
  STATUS_HELP,
  TRANSPORTS,
  URL_HELP,
  VERSION_HELP,
  changedFields,
  createBody,
  formOf,
  isComplete,
  serverFieldErrors,
  submitReason,
  validate,
} from "./registryEntry";

// Add an entry to the org's MCP registry, or edit one of the org's own. The
// API stores the entry only: it never connects to the URL.
export default function RegistryEntryDialog({ open, entry, onClose }) {
  const editing = Boolean(entry);
  const { canEdit, disabledReason } = useGatewayAdmin();
  const create = useCreateRegistryEntry();
  const update = useUpdateRegistryEntry();
  const pending = create.isPending || update.isPending;

  const [form, setForm] = useState(() => formOf(entry));
  const [serverErrors, setServerErrors] = useState({});
  const [alert, setAlert] = useState("");

  useEffect(() => {
    if (!open) return;
    setForm(formOf(entry));
    setServerErrors({});
    setAlert("");
  }, [open, entry]);

  const errors = useMemo(() => validate(form), [form]);
  const changes = useMemo(
    () => (editing ? changedFields(entry, form) : null),
    [editing, entry, form],
  );
  const canSubmit =
    canEdit &&
    !pending &&
    isComplete(form) &&
    Object.keys(errors).length === 0 &&
    (!editing || Object.keys(changes).length > 0);
  // Why the button is greyed out, said under the form and read with the
  // button. Not for a Member (the alert says why) or while saving.
  const reason =
    canEdit && !pending
      ? submitReason(form, errors, { editing, changes })
      : null;
  const reasonId = useId();

  const set = (key) => (event) => {
    const { value } = event.target;
    setForm((prev) => ({ ...prev, [key]: value }));
    setServerErrors((prev) => {
      if (!prev[key]) return prev;
      const next = { ...prev };
      delete next[key];
      return next;
    });
  };

  const fieldProps = (key, help) => {
    const message = errors[key] || serverErrors[key];
    return {
      value: form[key],
      onChange: set(key),
      error: Boolean(message),
      helperText: message || help,
      disabled: !canEdit || pending,
      size: "small",
      fullWidth: true,
      inputProps: MAX_LENGTH[key] ? { maxLength: MAX_LENGTH[key] } : undefined,
    };
  };

  const close = () => {
    if (!pending) onClose();
  };

  const save = async () => {
    if (!canSubmit) return;
    setAlert("");
    setServerErrors({});
    try {
      if (editing) {
        const saved = await update.mutateAsync({ id: entry.id, body: changes });
        enqueueSnackbar(`Saved ${saved?.name || form.name.trim()}`, {
          variant: "success",
        });
      } else {
        const body = createBody(form);
        await create.mutateAsync(body);
        enqueueSnackbar(`Added ${body.name}`, { variant: "success" });
      }
      onClose();
    } catch (err) {
      const fields = serverFieldErrors(err);
      setServerErrors(fields);
      if (Object.keys(fields).length === 0)
        setAlert(apiErrorMessage(err, "The entry could not be saved."));
    }
  };

  return (
    <ModalWrapper
      open={open}
      onClose={close}
      onSubmit={save}
      isValid={canSubmit}
      isLoading={pending}
      title={editing ? `Edit ${entry.name}` : "Add registry entry"}
      actionBtnTitle={editing ? "Save changes" : "Add entry"}
      modalWidth="560px"
      actionBtnProps={reason ? { "aria-describedby": reasonId } : undefined}
    >
      <Stack spacing={2} sx={{ pt: 0.5 }}>
        {!canEdit && <Alert severity="info">{disabledReason}</Alert>}
        {alert && <Alert severity="error">{alert}</Alert>}
        <TextField label="Name" required {...fieldProps("name", NAME_HELP)} />
        <TextField
          label="Version"
          required
          {...fieldProps("version", VERSION_HELP)}
        />
        <TextField
          label="Description"
          multiline
          minRows={2}
          maxRows={5}
          {...fieldProps("description", "Optional")}
        />
        <TextField
          label="Remote URL"
          type="url"
          {...fieldProps("remote_url", URL_HELP)}
        />
        <Stack direction={{ xs: "column", sm: "row" }} spacing={2}>
          <TextField select label="Transport" {...fieldProps("transport")}>
            {TRANSPORTS.map((option) => (
              <MenuItem key={option.value} value={option.value}>
                {option.label}
              </MenuItem>
            ))}
          </TextField>
          <TextField
            select
            label="Status"
            {...fieldProps("review_status", STATUS_HELP)}
          >
            {REVIEW_STATUSES.map((option) => (
              <MenuItem key={option.value} value={option.value}>
                {option.label}
              </MenuItem>
            ))}
          </TextField>
        </Stack>
        {reason && (
          <Typography
            id={reasonId}
            component="p"
            typography="s2"
            color="text.secondary"
            data-testid="registry-entry-submit-reason"
          >
            {reason}
          </Typography>
        )}
      </Stack>
    </ModalWrapper>
  );
}

RegistryEntryDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  entry: PropTypes.object,
  onClose: PropTypes.func.isRequired,
};
