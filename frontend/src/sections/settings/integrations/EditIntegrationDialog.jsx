import { useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  Stack,
  TextField,
} from "@mui/material";
import { LoadingButton } from "@mui/lab";
import { ClosableDialog } from "src/components/custom-dialog";
import { useForm, Controller } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import z from "zod";
import Iconify from "src/components/iconify";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";
import { useUpdateConnection } from "src/api/integrations";
import { getInlineActionErrorMessage } from "src/utils/errorUtils";
import {
  EDITABLE_CREDENTIALS,
  EXPORT_PLATFORMS,
  SYNC_INTERVALS,
  platformName,
  reconnectsInEdit,
} from "./constants";
import { outlinedNeutralButtonSx } from "./styles";

const editSchema = z.object({
  display_name: z.string().optional(),
  host_url: z
    .string()
    .optional()
    .refine((val) => !val || /^https?:\/\/.+/.test(val), {
      message: "Must be a valid URL",
    }),
  public_key: z.string().optional(),
  secret_key: z.string().optional(),
  credentials: z.record(z.string()).optional(),
  sync_interval_seconds: z.number(),
});

const REQUIRED_TO_RECONNECT = "Required to reconnect.";

const INTEGRATION_FIELD_LABELS = {
  access_key_id: "Access Key ID",
  api_key: "API key",
  api_secret: "API Secret",
  ca_certificate: "CA certificate",
  credentials: "Credentials",
  display_name: "Display name",
  host_url: "Host URL",
  public_key: "Public key",
  secret_key: "Secret key",
  workspace_id: "Workspace ID",
};

function formatFieldLabel(field) {
  return field
    .split(".")
    .map(
      (part) =>
        INTEGRATION_FIELD_LABELS[part] ||
        part.replace(/_/g, " ").replace(/^./, (char) => char.toUpperCase()),
    )
    .join(".");
}

function formatIntegrationError(error, fallback) {
  const statusCode = Number(
    error?.response?.status ||
      error?.response?.data?.statusCode ||
      error?.status ||
      error?.statusCode,
  );
  const code = error?.response?.data?.code || error?.code;
  const normalizedError =
    statusCode === 403 && code === "support_session"
      ? {
          ...error,
          code: "permission_denied",
          response: error?.response
            ? {
                ...error.response,
                data: { ...error.response.data, code: "permission_denied" },
              }
            : error?.response,
        }
      : error;
  const message = getInlineActionErrorMessage(normalizedError, fallback, {
    allowPermissionDenied: statusCode >= 400 && statusCode < 500,
  });
  return message.replace(
    /(^|[;:]\s+)((?:[a-z][a-z0-9_.]*:\s+)+)/gi,
    (_match, prefix, run) =>
      prefix +
      run.replace(
        /([a-z][a-z0-9_.]*):/gi,
        (_fieldMatch, field) => `${formatFieldLabel(field)}:`,
      ),
  );
}

// Saving reconnects a connection whose saved credentials cannot be read, so
// each credential it requires is entered: a blank one is refused under its
// field, never dropped.
const reconnectSchema = (required) =>
  editSchema.superRefine((values, ctx) => {
    required.forEach(({ path, label }) => {
      const value = path.reduce((obj, key) => obj?.[key], values);
      if (!(value || "").trim()) {
        ctx.addIssue({
          code: "custom",
          path,
          message: `${label} is required to reconnect.`,
        });
      }
    });
  });

// A secret field with its show/hide button.
function SecretAdornment({ shown, onToggle, label }) {
  return (
    <IconButton
      onClick={onToggle}
      edge="end"
      aria-label={shown ? `Hide ${label}` : `Show ${label}`}
    >
      <Iconify icon={shown ? "solar:eye-bold" : "solar:eye-closed-bold"} />
    </IconButton>
  );
}

SecretAdornment.propTypes = {
  shown: PropTypes.bool.isRequired,
  onToggle: PropTypes.func.isRequired,
  label: PropTypes.string.isRequired,
};

function EditDialogContent({ onClose, connection }) {
  const [showSecret, setShowSecret] = useState(false);
  const [shownCredentials, setShownCredentials] = useState({});
  const {
    mutate: updateConnection,
    isPending,
    error,
    reset: resetUpdate,
  } = useUpdateConnection();
  // Saved credentials that cannot be read: Save reconnects the connection
  // with its credentials entered again, where Edit can (reconnectsInEdit);
  // where it can't, Edit offers no credential fields.
  const unreadable = connection?.credentials_unreadable === true;
  const reconnecting = unreadable && reconnectsInEdit(connection);
  // An export replaces its own credentials (EDITABLE_CREDENTIALS); an S3
  // connection is the one Cloud Storage choice the wizard offers.
  const credentialFields =
    (unreadable && !reconnecting) ||
    (connection?.platform === "cloud_storage" &&
      !/\.s3\.[a-z0-9-]+\.amazonaws\.com/.test(connection?.host_url || ""))
      ? []
      : EDITABLE_CREDENTIALS[connection?.platform] || [];

  // An export has no Langfuse key pair, and only PostHog takes a host.
  const isExport = EXPORT_PLATFORMS.includes(connection?.platform);
  const editsHost = !isExport || connection?.platform === "posthog";
  const editsKeyPair = !isExport && (!unreadable || reconnecting);
  const requiredFields = isExport
    ? credentialFields.filter((field) => !field.optional)
    : [
        { key: "public_key", label: "Public Key" },
        { key: "secret_key", label: "Secret Key" },
      ];
  const required = reconnecting
    ? requiredFields.map(({ key, label }) => ({
        path: isExport ? ["credentials", key] : [key],
        label,
      }))
    : [];
  const schema = reconnecting ? reconnectSchema(required) : editSchema;

  const { control, handleSubmit, watch } = useForm({
    resolver: zodResolver(schema),
    defaultValues: {
      display_name: connection?.display_name || "",
      host_url: connection?.host_url || "",
      public_key: "",
      secret_key: "",
      credentials: Object.fromEntries(
        credentialFields.map((field) => [field.key, ""]),
      ),
      sync_interval_seconds: connection?.sync_interval_seconds || 300,
    },
  });

  const clearUpdateError = () => {
    if (error) resetUpdate?.();
  };

  const resetUpdateError = () => resetUpdate?.();

  const publicKey = watch("public_key");
  const secretKey = watch("secret_key");
  const newCredentials = watch("credentials") || {};
  const hasKeyChanges = Boolean(
    publicKey || secretKey || Object.values(newCredentials).some(Boolean),
  );

  const onSubmit = (formData) => {
    const payload = {};

    // Include a changed display name even when blank so the backend can reject
    // it according to its serializer contract instead of silently dropping it.
    if (formData.display_name !== (connection?.display_name || "")) {
      payload.display_name = formData.display_name;
    }
    if (formData.public_key) payload.public_key = formData.public_key;
    if (formData.secret_key) payload.secret_key = formData.secret_key;
    const credentials = Object.fromEntries(
      Object.entries(formData.credentials || {})
        .map(([key, value]) => [key, (value || "").trim()])
        .filter(([, value]) => value),
    );
    if (Object.keys(credentials).length) payload.credentials = credentials;
    if (
      formData.host_url &&
      formData.host_url !== (connection?.host_url || "")
    ) {
      payload.host_url = formData.host_url;
    }
    if (
      formData.sync_interval_seconds !==
      (connection?.sync_interval_seconds || 300)
    ) {
      payload.sync_interval_seconds = formData.sync_interval_seconds;
    }

    if (Object.keys(payload).length === 0) {
      onClose();
      return;
    }

    updateConnection(
      { id: connection.id, data: payload },
      { onSuccess: () => onClose() },
    );
  };

  return (
    <form onSubmit={handleSubmit(onSubmit, resetUpdateError)}>
      <DialogContent>
        <Stack spacing={2.5} sx={{ mt: 1 }}>
          <FormTextFieldV2
            control={control}
            fieldName="display_name"
            label="Display Name"
            onChange={clearUpdateError}
            fullWidth
            size="small"
          />
          {editsHost && (
            <FormTextFieldV2
              control={control}
              fieldName="host_url"
              label="Host URL"
              onChange={clearUpdateError}
              fullWidth
              size="small"
            />
          )}
          {editsKeyPair && (
            <>
              <FormTextFieldV2
                control={control}
                fieldName="public_key"
                label="Public Key"
                onChange={clearUpdateError}
                fullWidth
                size="small"
                placeholder={
                  reconnecting
                    ? undefined
                    : connection?.public_key_display ||
                      "Leave blank to keep current"
                }
                helperText={reconnecting ? REQUIRED_TO_RECONNECT : undefined}
              />
              <FormTextFieldV2
                control={control}
                fieldName="secret_key"
                label="Secret Key"
                onChange={clearUpdateError}
                fullWidth
                size="small"
                type={showSecret ? "text" : "password"}
                placeholder={
                  reconnecting ? undefined : "Leave blank to keep current"
                }
                helperText={reconnecting ? REQUIRED_TO_RECONNECT : undefined}
                InputProps={{
                  endAdornment: (
                    <IconButton
                      onClick={() => setShowSecret(!showSecret)}
                      edge="end"
                    >
                      <Iconify
                        icon={
                          showSecret
                            ? "solar:eye-bold"
                            : "solar:eye-closed-bold"
                        }
                      />
                    </IconButton>
                  ),
                }}
              />
            </>
          )}

          {isExport &&
            credentialFields.map((field) => (
              <FormTextFieldV2
                key={field.key}
                control={control}
                fieldName={`credentials.${field.key}`}
                label={field.label}
                onChange={clearUpdateError}
                fullWidth
                size="small"
                autoComplete="off"
                placeholder={
                  reconnecting
                    ? undefined
                    : "Leave blank to keep the current one"
                }
                helperText={
                  reconnecting
                    ? field.optional || REQUIRED_TO_RECONNECT
                    : undefined
                }
                type={
                  field.secret && !shownCredentials[field.key]
                    ? "password"
                    : "text"
                }
                InputProps={
                  field.secret
                    ? {
                        endAdornment: (
                          <SecretAdornment
                            label={field.label}
                            shown={Boolean(shownCredentials[field.key])}
                            onToggle={() =>
                              setShownCredentials((shown) => ({
                                ...shown,
                                [field.key]: !shown[field.key],
                              }))
                            }
                          />
                        ),
                      }
                    : undefined
                }
              />
            ))}

          {hasKeyChanges && (
            <Alert severity="info">
              {isExport
                ? `The new credentials are checked with ${platformName(connection.platform)} before they are saved.`
                : "Changing API keys will re-validate the connection."}
            </Alert>
          )}

          <Controller
            name="sync_interval_seconds"
            control={control}
            render={({ field }) => (
              <TextField
                {...field}
                select
                label="Sync Interval"
                fullWidth
                size="small"
                SelectProps={{ native: true }}
                onChange={(e) => {
                  clearUpdateError();
                  field.onChange(Number(e.target.value));
                }}
              >
                {SYNC_INTERVALS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </TextField>
            )}
          />

          {error && (
            <Alert severity="error">
              {formatIntegrationError(error, "Failed to update integration")}
            </Alert>
          )}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button
          size="small"
          variant="outlined"
          onClick={onClose}
          sx={outlinedNeutralButtonSx}
        >
          Cancel
        </Button>
        <LoadingButton
          type="submit"
          variant="contained"
          color="primary"
          size="small"
          loading={isPending}
        >
          Save Changes
        </LoadingButton>
      </DialogActions>
    </form>
  );
}

EditDialogContent.propTypes = {
  onClose: PropTypes.func.isRequired,
  connection: PropTypes.object.isRequired,
};

export default function EditIntegrationDialog({ open, onClose, connection }) {
  return (
    <ClosableDialog
      open={open}
      onClose={onClose}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 720 } }}
      fullWidth
    >
      <DialogTitle>Edit Integration</DialogTitle>
      {open && <EditDialogContent onClose={onClose} connection={connection} />}
    </ClosableDialog>
  );
}

EditIntegrationDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  connection: PropTypes.object.isRequired,
};
