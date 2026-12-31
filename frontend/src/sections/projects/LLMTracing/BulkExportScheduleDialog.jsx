import { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { ClosableDialog } from "src/components/custom-dialog";
import axios, { endpoints } from "src/utils/axios";
import { replayBlockProps } from "src/utils/replay-block";
import { useCanManageIntegrations } from "src/sections/settings/integrations/access";
import BulkExportOptions from "./BulkExportOptions";
import { fetchExportColumns } from "./bulkExportCatalog";
import {
  SCHEDULE_ADMIN_NOTICE,
  requestErrorMessage,
} from "./exportScheduleAccess";

// Non-secret settings per destination type, sent as `destination`.
const DESTINATION_FIELDS = {
  s3: [
    ["bucket", "Bucket"],
    ["region", "Region"],
    ["prefix", "Prefix"],
  ],
  bigquery: [
    ["project_id", "GCP project ID"],
    ["dataset", "Dataset"],
    ["table", "Table"],
    ["location", "Location (optional, e.g. EU)"],
  ],
  snowflake: [
    ["account", "Account"],
    ["user", "User"],
    ["warehouse", "Warehouse"],
    ["database", "Database"],
    ["schema", "Schema"],
    ["table", "Table"],
    ["role", "Role (optional)"],
  ],
};
const OPTIONAL_FIELDS = new Set(["prefix", "location", "role"]);
// Write-only secrets per destination type, sent as `credentials`.
const SECRET_FIELDS = {
  s3: [
    ["aws_access_key_id", "Access key ID", false],
    ["aws_secret_access_key", "Secret access key", true],
  ],
  bigquery: [["service_account_json", "Service account JSON", true]],
  snowflake: [
    ["private_key", "Private key (PEM)", true],
    ["private_key_passphrase", "Key passphrase (if encrypted)", true],
  ],
};
const OPTIONAL_SECRETS = new Set(["private_key_passphrase"]);
// The rows of one run; the 15 minutes and the two intervals are the server's
// SETTLE_DELAY and window_start (futureagi/tracer/services/export_schedule.py).
const WINDOW_HINTS = {
  hourly:
    "Each run exports the rows that started since the last run, up to 15 minutes before it starts. The first run covers the first full hour from now. If this view has a date range, no run goes back further than that range (at least two hours), so rows can be left out after failed runs or a pause.",
  daily:
    "Each run exports the rows that started since the last run, up to 15 minutes before it starts. The first run covers the first full day from now. If this view has a date range, no run goes back further than that range (at least two days), so rows can be left out after failed runs or a pause.",
};

// Mounted only while open, so cancelled changes and destination secrets are discarded.
export default function BulkExportScheduleDialog({
  schedule,
  projectId,
  rowType,
  filters,
  format,
  initialFields,
  initialCompression,
  onApply,
  onClose,
}) {
  // Export options stay open to every member; creating or testing a schedule
  // is open only to the roles the API allows.
  const canManage = useCanManageIntegrations();
  const readOnly = schedule && !canManage;
  const [fields, setFields] = useState(
    initialFields.length ? initialFields : null,
  );
  const [compression, setCompression] = useState(initialCompression);
  const [columns, setColumns] = useState([]);
  const [pickAgain, setPickAgain] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const savingRef = useRef(false);
  const [interval, setInterval] = useState("daily");
  const [fileFormat, setFileFormat] = useState(format);
  const [destinationType, setDestinationType] = useState("s3");
  const [destination, setDestination] = useState({});
  const [credentials, setCredentials] = useState({});
  const [connection, setConnection] = useState(null);
  const [testing, setTesting] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const catalogFilters = JSON.stringify(filters);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError("");
    fetchExportColumns(projectId, rowType, catalogFilters)
      .then((nextColumns) => {
        if (cancelled) return;
        setColumns(nextColumns);
        const known = new Set(nextColumns.map((c) => c.id));
        setFields((current) => {
          if (!current) return current;
          const kept = current.filter((id) => known.has(id));
          if (!kept.length) setPickAgain(true);
          return kept;
        });
      })
      .catch(() => {
        if (!cancelled) setError("Could not load export fields. Please retry.");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [projectId, rowType, catalogFilters, attempt]);

  const warehouse = destinationType !== "s3";
  const destinationPayload = () => {
    const payload = warehouse ? { type: destinationType } : {};
    for (const [key] of DESTINATION_FIELDS[destinationType]) {
      // An optional field left empty is omitted: "" would fail validation.
      if (warehouse && OPTIONAL_FIELDS.has(key) && !destination[key]) continue;
      payload[key] = destination[key] || "";
    }
    return payload;
  };
  const credentialsPayload = () =>
    Object.fromEntries(
      SECRET_FIELDS[destinationType]
        .filter(([key]) => !OPTIONAL_SECRETS.has(key) || credentials[key])
        .map(([key]) => [key, credentials[key] || ""]),
    );
  const latestType = useRef(destinationType);
  const changeDestinationType = (value) => {
    latestType.current = value;
    // Never carry one destination's secrets into another's request.
    setDestinationType(value);
    setDestination({});
    setCredentials({});
    setConnection(null);
  };
  const testConnection = async () => {
    if (readOnly) return;
    const sentType = destinationType;
    setTesting(true);
    setConnection(null);
    try {
      const { data } = await axios.post(
        endpoints.project.testExportScheduleConnection,
        {
          project_id: projectId,
          destination: destinationPayload(),
          credentials: credentialsPayload(),
        },
      );
      if (sentType !== latestType.current) return;
      setConnection(
        data.ok
          ? { ok: true, message: "Connection succeeded" }
          : { ok: false, message: data.error },
      );
    } catch (requestError) {
      setConnection({
        ok: false,
        message: requestErrorMessage(
          requestError,
          "Could not test the connection. Check the settings and retry.",
        ),
      });
    } finally {
      setTesting(false);
    }
  };

  const submit = async () => {
    if (
      savingRef.current ||
      readOnly ||
      (fields !== null && fields.length === 0)
    )
      return;
    if (!schedule) {
      onApply(fields || [], compression);
      onClose();
      return;
    }
    savingRef.current = true;
    setSaving(true);
    setError("");
    try {
      await axios.post(endpoints.project.createExportSchedule, {
        project_id: projectId,
        row_type: rowType,
        filters,
        // Warehouses load uncompressed Parquet only.
        format: warehouse ? "parquet" : fileFormat,
        fields: fields || [],
        compression: warehouse ? "none" : compression,
        interval,
        // The prefix is sent exactly as typed, trailing "/" included.
        destination: destinationPayload(),
        credentials: credentialsPayload(),
      });
      enqueueSnackbar("Export schedule created", { variant: "success" });
      onClose();
    } catch (requestError) {
      setError(
        requestErrorMessage(
          requestError,
          "Could not create export schedule. Check the destination and retry.",
        ),
      );
    } finally {
      savingRef.current = false;
      setSaving(false);
    }
  };
  const missingDestination =
    schedule &&
    (DESTINATION_FIELDS[destinationType].some(
      ([key]) => !OPTIONAL_FIELDS.has(key) && !destination[key],
    ) ||
      SECRET_FIELDS[destinationType].some(
        ([key]) => !OPTIONAL_SECRETS.has(key) && !credentials[key],
      ));

  return (
    <ClosableDialog
      open
      onClose={saving ? undefined : onClose}
      fullWidth
      maxWidth="sm"
      aria-labelledby="bulk-export-options-title"
    >
      <DialogTitle id="bulk-export-options-title">
        {schedule ? "Schedule export" : "Export options"}
      </DialogTitle>
      <DialogContent>
        <Stack spacing={2} sx={{ pt: 1 }}>
          {readOnly && (
            <Typography typography="s3" color="text.secondary">
              {SCHEDULE_ADMIN_NOTICE}
            </Typography>
          )}
          {loading ? (
            <Typography role="status">Loading export fields…</Typography>
          ) : (
            <BulkExportOptions
              columns={columns}
              fields={fields}
              compression={compression}
              onFieldsChange={setFields}
              onCompressionChange={setCompression}
            />
          )}
          {pickAgain && Array.isArray(fields) && fields.length === 0 && (
            <Typography variant="caption" role="status">
              The fields picked before are not in this view any more. Pick
              fields again.
            </Typography>
          )}
          {schedule && (
            <>
              <TextField
                select
                size="small"
                label="Interval"
                value={interval}
                onChange={(event) => setInterval(event.target.value)}
              >
                <MenuItem value="hourly">Hourly</MenuItem>
                <MenuItem value="daily">Daily</MenuItem>
              </TextField>
              <Typography variant="body2" color="text.secondary">
                {WINDOW_HINTS[interval]}
              </Typography>
              <TextField
                select
                size="small"
                label="Destination"
                value={destinationType}
                onChange={(event) => changeDestinationType(event.target.value)}
              >
                <MenuItem value="s3">Amazon S3</MenuItem>
                <MenuItem value="bigquery">BigQuery</MenuItem>
                <MenuItem value="snowflake">Snowflake</MenuItem>
              </TextField>
              {!warehouse && (
                <TextField
                  select
                  size="small"
                  label="File format"
                  value={fileFormat}
                  onChange={(event) => setFileFormat(event.target.value)}
                >
                  <MenuItem value="csv">CSV</MenuItem>
                  <MenuItem value="parquet">Parquet</MenuItem>
                </TextField>
              )}
              {warehouse && (
                <Typography variant="body2" color="text.secondary">
                  Rows are appended as uncompressed Parquet. The table is
                  created if it does not exist.
                </Typography>
              )}
              {DESTINATION_FIELDS[destinationType].map(([key, label]) => (
                <TextField
                  key={`${destinationType}-${key}`}
                  size="small"
                  label={label}
                  value={destination[key] || ""}
                  onChange={(event) => {
                    setConnection(null);
                    setDestination({
                      ...destination,
                      [key]: event.target.value,
                    });
                  }}
                />
              ))}
              {SECRET_FIELDS[destinationType].map(([key, label, secret]) => (
                <TextField
                  {...replayBlockProps()}
                  key={`${destinationType}-${key}`}
                  size="small"
                  label={label}
                  type={
                    secret && destinationType === "s3" ? "password" : "text"
                  }
                  multiline={secret && destinationType !== "s3"}
                  minRows={secret && destinationType !== "s3" ? 3 : undefined}
                  autoComplete={
                    secret && destinationType === "s3" ? "new-password" : "off"
                  }
                  inputProps={
                    destinationType !== "s3" ? { spellCheck: false } : undefined
                  }
                  value={credentials[key] || ""}
                  onChange={(event) => {
                    setConnection(null);
                    setCredentials({
                      ...credentials,
                      [key]: event.target.value,
                    });
                  }}
                />
              ))}
              {warehouse && (
                <Stack direction="row" spacing={2} alignItems="center">
                  <Button
                    variant="outlined"
                    size="small"
                    onClick={testConnection}
                    disabled={readOnly || testing || missingDestination}
                  >
                    Test connection
                  </Button>
                  {connection && (
                    <Typography
                      role="status"
                      variant="body2"
                      color={connection.ok ? "success.main" : "error.main"}
                    >
                      {connection.message}
                    </Typography>
                  )}
                </Stack>
              )}
            </>
          )}
          {error && <Typography role="alert">{error}</Typography>}
          {!loading && !columns.length && (
            <Button onClick={() => setAttempt((value) => value + 1)}>
              Retry fields
            </Button>
          )}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} disabled={saving}>
          Cancel
        </Button>
        <Button
          variant="contained"
          onClick={submit}
          disabled={
            readOnly ||
            loading ||
            !columns.length ||
            saving ||
            missingDestination ||
            (fields !== null && fields.length === 0)
          }
        >
          {schedule ? "Create schedule" : "Apply options"}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

BulkExportScheduleDialog.propTypes = {
  schedule: PropTypes.bool.isRequired,
  projectId: PropTypes.string.isRequired,
  rowType: PropTypes.string.isRequired,
  filters: PropTypes.object.isRequired,
  format: PropTypes.string.isRequired,
  initialFields: PropTypes.arrayOf(PropTypes.string).isRequired,
  initialCompression: PropTypes.string.isRequired,
  onApply: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
};
