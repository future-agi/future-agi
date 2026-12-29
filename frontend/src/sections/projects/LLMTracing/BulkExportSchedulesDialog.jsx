import { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  List,
  ListItem,
  MenuItem,
  Stack,
  Switch,
  TextField,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { ClosableDialog, ConfirmDialog } from "src/components/custom-dialog";
import Label from "src/components/label";
import axios, { endpoints } from "src/utils/axios";
import IntegrationAdminOnly from "src/sections/settings/integrations/IntegrationAdminOnly";
import { useCanManageIntegrations } from "src/sections/settings/integrations/access";
import { replayBlockProps } from "src/utils/replay-block";
import {
  SCHEDULE_ADMIN_NOTICE,
  requestErrorMessage,
} from "./exportScheduleAccess";

const ROW_TYPE_LABELS = {
  traces: "Traces",
  spans: "Spans",
  sessions: "Sessions",
};
const INTERVAL_LABELS = { hourly: "Hourly", daily: "Daily" };
const isAwsRegionalEndpoint = (endpoint, region) =>
  Boolean(endpoint && region) &&
  [
    `https://s3.${region}.amazonaws.com`,
    `https://s3.${region}.amazonaws.com.cn`,
  ].includes(endpoint.toLowerCase().replace(/\/+$/, ""));

const DESTINATION_FIELDS = [
  ["bucket", "Bucket"],
  ["region", "Region"],
  ["prefix", "Prefix"],
];

const schedulePath = (id) =>
  `${endpoints.project.createExportSchedule}${encodeURIComponent(id)}/`;

const destinationLabel = ({ type, bucket = "", prefix = "", ...rest } = {}) => {
  if (type === "bigquery")
    return `bigquery://${rest.project_id}.${rest.dataset}.${rest.table}`;
  if (type === "snowflake")
    return `snowflake://${rest.account}/${rest.database}.${rest.schema}.${rest.table}`;
  return `s3://${bucket}/${prefix}`;
};
const isWarehouse = (destination) =>
  ["bigquery", "snowflake"].includes(destination?.type);

// Warehouse settings and write-only secrets, as the create dialog has them.
const WAREHOUSE_FIELDS = {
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
const WAREHOUSE_OPTIONAL = new Set(["location", "role"]);
const WAREHOUSE_SECRETS = {
  bigquery: [["service_account_json", "Service account JSON"]],
  snowflake: [
    ["private_key", "Private key (PEM)"],
    ["private_key_passphrase", "Key passphrase (if encrypted)"],
  ],
};

// last_run_at is the end of the last exported window, not the time of the run.
const exportedLabel = (value) =>
  value
    ? `Exported up to ${new Date(value).toLocaleString()}`
    : "Never exported";

// The newest attempt and the next one, as the server reports them. A due time in
// the past belongs to a window that waits to be repeated or for a place to run,
// so it is not shown.
const progressLabel = ({ enabled, last_status, next_run_at }) => {
  if (last_status === "queued" || last_status === "running")
    return "Exporting now";
  if (!enabled || !next_run_at || new Date(next_run_at) <= new Date())
    return null;
  return `Next run after ${new Date(next_run_at).toLocaleString()}`;
};

// Any save, even with no field changed, makes the saving admin the run
// principal, so a failed schedule can be saved as it is.
const rebindsOnSave = (schedule) => schedule.last_status === "failed";

const replaceSchedule = (list, id, data, fallback) =>
  list.map((item) =>
    item.id === id ? (data?.id ? data : { ...item, ...fallback }) : item,
  );

// A warehouse destination is replaced as a whole (the server does not merge
// it); credentials are sent only when a new secret is entered.
function WarehouseEditForm({ schedule, onSaved, onCancel }) {
  const kind = schedule.destination.type;
  const [interval, setInterval] = useState(schedule.interval);
  const [destination, setDestination] = useState(
    Object.fromEntries(
      WAREHOUSE_FIELDS[kind].map(([key]) => [
        key,
        schedule.destination?.[key] || "",
      ]),
    ),
  );
  const [secrets, setSecrets] = useState({});
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const savingRef = useRef(false);

  const destinationChanged = WAREHOUSE_FIELDS[kind].some(
    ([key]) => destination[key] !== (schedule.destination?.[key] || ""),
  );
  const filled = Object.fromEntries(
    Object.entries(secrets).filter(([, value]) => value),
  );
  // A replacement key needs its main secret; a passphrase alone is not one.
  const mainSecret = WAREHOUSE_SECRETS[kind][0][0];
  const secretsValid =
    !Object.keys(filled).length || Boolean(filled[mainSecret]);
  const changes = {
    ...(interval !== schedule.interval ? { interval } : {}),
    ...(destinationChanged
      ? {
          destination: {
            type: kind,
            ...Object.fromEntries(
              Object.entries(destination).filter(
                ([key, value]) => !(WAREHOUSE_OPTIONAL.has(key) && !value),
              ),
            ),
          },
        }
      : {}),
    ...(Object.keys(filled).length && secretsValid
      ? { credentials: filled }
      : {}),
  };
  const canSave =
    !saving &&
    secretsValid &&
    WAREHOUSE_FIELDS[kind].every(
      ([key]) => WAREHOUSE_OPTIONAL.has(key) || destination[key],
    ) &&
    (Object.keys(changes).length > 0 || rebindsOnSave(schedule));

  const save = async () => {
    if (savingRef.current || !canSave) return;
    savingRef.current = true;
    setSaving(true);
    setError("");
    try {
      const { data } = await axios.patch(schedulePath(schedule.id), changes);
      enqueueSnackbar("Export schedule updated", { variant: "success" });
      const { credentials: _omit, ...visible } = changes;
      onSaved(data, visible);
    } catch (requestError) {
      setError(
        requestErrorMessage(
          requestError,
          "Could not update export schedule. Check the destination and retry.",
        ),
      );
      savingRef.current = false;
      setSaving(false);
    }
  };

  return (
    <>
      <DialogContent>
        <Stack spacing={2} sx={{ pt: 1 }}>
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
          {WAREHOUSE_FIELDS[kind].map(([key, label]) => (
            <TextField
              key={key}
              size="small"
              label={label}
              value={destination[key]}
              onChange={(event) =>
                setDestination({ ...destination, [key]: event.target.value })
              }
            />
          ))}
          <Typography variant="body2" color="text.secondary">
            Leave the secrets empty to keep the stored credentials.
          </Typography>
          {WAREHOUSE_SECRETS[kind].map(([key, label]) => (
            <TextField
              key={key}
              {...replayBlockProps()}
              size="small"
              label={label}
              multiline={key !== "private_key_passphrase"}
              minRows={key !== "private_key_passphrase" ? 3 : undefined}
              autoComplete="off"
              inputProps={{ spellCheck: false }}
              value={secrets[key] || ""}
              onChange={(event) =>
                setSecrets({ ...secrets, [key]: event.target.value })
              }
            />
          ))}
          {error && <Typography role="alert">{error}</Typography>}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onCancel} disabled={saving}>
          Cancel
        </Button>
        <Button variant="contained" onClick={save} disabled={!canSave}>
          Save changes
        </Button>
      </DialogActions>
    </>
  );
}

WarehouseEditForm.propTypes = {
  schedule: PropTypes.object.isRequired,
  onSaved: PropTypes.func.isRequired,
  onCancel: PropTypes.func.isRequired,
};

// Holds the replacement credentials only while the form is mounted.
function ScheduleEditForm({ schedule, onSaved, onCancel }) {
  if (isWarehouse(schedule.destination))
    return (
      <WarehouseEditForm
        schedule={schedule}
        onSaved={onSaved}
        onCancel={onCancel}
      />
    );
  return (
    <S3ScheduleEditForm
      schedule={schedule}
      onSaved={onSaved}
      onCancel={onCancel}
    />
  );
}

ScheduleEditForm.propTypes = {
  schedule: PropTypes.object.isRequired,
  onSaved: PropTypes.func.isRequired,
  onCancel: PropTypes.func.isRequired,
};

function S3ScheduleEditForm({ schedule, onSaved, onCancel }) {
  const [interval, setInterval] = useState(schedule.interval);
  const [destination, setDestination] = useState({
    bucket: schedule.destination?.bucket || "",
    region: schedule.destination?.region || "",
    prefix: schedule.destination?.prefix || "",
  });
  const [credentials, setCredentials] = useState({
    aws_access_key_id: "",
    aws_secret_access_key: "",
  });
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const savingRef = useRef(false);

  const destinationChanged = DESTINATION_FIELDS.some(
    ([key]) => destination[key] !== (schedule.destination?.[key] || ""),
  );
  // An operator endpoint is region-independent and is kept. The AWS regional
  // endpoint of the old region would be refused for a new region, so it is
  // dropped and the server derives the new region's default endpoint.
  const storedEndpoint = schedule.destination?.endpoint_url || "";
  const keptEndpoint =
    destination.region !== schedule.destination?.region &&
    isAwsRegionalEndpoint(storedEndpoint, schedule.destination?.region)
      ? ""
      : storedEndpoint;
  const credentialCount = [
    credentials.aws_access_key_id,
    credentials.aws_secret_access_key,
  ].filter(Boolean).length;
  const changes = {
    ...(interval !== schedule.interval ? { interval } : {}),
    ...(destinationChanged
      ? {
          destination: {
            ...(keptEndpoint ? { endpoint_url: keptEndpoint } : {}),
            // The prefix is sent exactly as typed, trailing "/" included.
            ...destination,
          },
        }
      : {}),
    ...(credentialCount === 2 ? { credentials } : {}),
  };
  const canSave =
    !saving &&
    credentialCount !== 1 &&
    Boolean(destination.bucket && destination.region) &&
    (Object.keys(changes).length > 0 || rebindsOnSave(schedule));

  const save = async () => {
    if (savingRef.current || !canSave) return;
    savingRef.current = true;
    setSaving(true);
    setError("");
    try {
      const { data } = await axios.patch(schedulePath(schedule.id), changes);
      enqueueSnackbar("Export schedule updated", { variant: "success" });
      const { credentials: _omit, ...visible } = changes;
      onSaved(data, visible);
    } catch (requestError) {
      setError(
        requestErrorMessage(
          requestError,
          "Could not update export schedule. Check the destination and retry.",
        ),
      );
      savingRef.current = false;
      setSaving(false);
    }
  };

  return (
    <>
      <DialogContent>
        <Stack spacing={2} sx={{ pt: 1 }}>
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
          {DESTINATION_FIELDS.map(([key, label]) => (
            <TextField
              key={key}
              size="small"
              label={label}
              value={destination[key]}
              onChange={(event) =>
                setDestination({ ...destination, [key]: event.target.value })
              }
            />
          ))}
          <Typography variant="body2" color="text.secondary">
            Leave both keys empty to keep the stored credentials.
          </Typography>
          <TextField
            size="small"
            label="Access key ID"
            autoComplete="off"
            value={credentials.aws_access_key_id}
            onChange={(event) =>
              setCredentials({
                ...credentials,
                aws_access_key_id: event.target.value,
              })
            }
          />
          <TextField
            size="small"
            label="Secret access key"
            type="password"
            autoComplete="new-password"
            value={credentials.aws_secret_access_key}
            helperText={
              credentialCount === 1
                ? "Enter both keys to replace the credentials."
                : undefined
            }
            onChange={(event) =>
              setCredentials({
                ...credentials,
                aws_secret_access_key: event.target.value,
              })
            }
          />
          {error && <Typography role="alert">{error}</Typography>}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onCancel} disabled={saving}>
          Cancel
        </Button>
        <Button variant="contained" onClick={save} disabled={!canSave}>
          Save changes
        </Button>
      </DialogActions>
    </>
  );
}

S3ScheduleEditForm.propTypes = {
  schedule: PropTypes.object.isRequired,
  onSaved: PropTypes.func.isRequired,
  onCancel: PropTypes.func.isRequired,
};

// Mounted only while open, so typed credentials are discarded on close.
export default function BulkExportSchedulesDialog({ projectId, onClose }) {
  // Every member reads the schedules; changing, pausing or removing one is
  // open only to the roles the API allows.
  const canManage = useCanManageIntegrations();
  const [schedules, setSchedules] = useState([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [actionError, setActionError] = useState("");
  const [attempt, setAttempt] = useState(0);
  const [pending, setPending] = useState({});
  const [editing, setEditing] = useState(null);
  const [deleting, setDeleting] = useState(null);
  const [deletePending, setDeletePending] = useState(false);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setLoadError("");
    axios
      .get(endpoints.project.createExportSchedule, {
        params: { project_id: projectId },
      })
      .then(({ data }) => {
        if (!cancelled) setSchedules(data?.results || []);
      })
      .catch(() => {
        if (!cancelled) setLoadError("Could not load export schedules.");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [projectId, attempt]);

  const toggle = async (schedule) => {
    if (!canManage || pending[schedule.id]) return;
    const enabled = !schedule.enabled;
    setPending((value) => ({ ...value, [schedule.id]: true }));
    setActionError("");
    try {
      const { data } = await axios.patch(schedulePath(schedule.id), {
        enabled,
      });
      setSchedules((list) =>
        replaceSchedule(list, schedule.id, data, { enabled }),
      );
    } catch (requestError) {
      setActionError(
        requestErrorMessage(
          requestError,
          "Could not update export schedule. Please retry.",
        ),
      );
    } finally {
      setPending((value) => ({ ...value, [schedule.id]: false }));
    }
  };

  const confirmDelete = async () => {
    if (!canManage || !deleting || deletePending) return;
    setDeletePending(true);
    setActionError("");
    try {
      await axios.delete(schedulePath(deleting.id));
      setSchedules((list) => list.filter((item) => item.id !== deleting.id));
      setDeleting(null);
    } catch (requestError) {
      setActionError(
        requestErrorMessage(
          requestError,
          "Could not delete export schedule. Please retry.",
        ),
      );
      setDeleting(null);
    } finally {
      setDeletePending(false);
    }
  };

  const editingSchedule = schedules.find((item) => item.id === editing);
  const waitsToRetry = schedules.some(
    (item) => item.enabled && item.last_status === "failed",
  );

  return (
    <ClosableDialog
      open
      onClose={onClose}
      fullWidth
      maxWidth="sm"
      aria-labelledby="bulk-export-schedules-title"
    >
      <DialogTitle id="bulk-export-schedules-title">
        {editingSchedule ? "Edit export schedule" : "Export schedules"}
      </DialogTitle>
      {editingSchedule ? (
        <ScheduleEditForm
          schedule={editingSchedule}
          onCancel={() => setEditing(null)}
          onSaved={(data, changes) => {
            setSchedules((list) =>
              replaceSchedule(list, editingSchedule.id, data, changes),
            );
            setEditing(null);
          }}
        />
      ) : (
        <>
          <DialogContent>
            {!canManage && (
              <Typography typography="s3" color="text.secondary" sx={{ mb: 1 }}>
                {SCHEDULE_ADMIN_NOTICE}
              </Typography>
            )}
            {loading && (
              <Typography role="status">Loading export schedules…</Typography>
            )}
            {!loading && loadError && (
              <Stack spacing={1} alignItems="flex-start">
                <Typography role="alert">{loadError}</Typography>
                <Button onClick={() => setAttempt((value) => value + 1)}>
                  Retry
                </Button>
              </Stack>
            )}
            {!loading && !loadError && !schedules.length && (
              <Typography color="text.secondary">
                No export schedules yet.
              </Typography>
            )}
            {!loading && !loadError && schedules.length > 0 && (
              <List disablePadding>
                {schedules.map((schedule) => (
                  <ListItem
                    key={schedule.id}
                    divider
                    disableGutters
                    sx={{ gap: 1, flexWrap: "wrap" }}
                  >
                    <Stack sx={{ flex: 1, minWidth: 200 }}>
                      <Typography variant="body2">
                        {destinationLabel(schedule.destination)}
                      </Typography>
                      <Typography variant="caption" color="text.secondary">
                        {[
                          ROW_TYPE_LABELS[schedule.row_type] ||
                            schedule.row_type,
                          INTERVAL_LABELS[schedule.interval] ||
                            schedule.interval,
                          String(schedule.format || "").toUpperCase(),
                          exportedLabel(schedule.last_run_at),
                          progressLabel(schedule),
                        ]
                          .filter(Boolean)
                          .join(" · ")}
                      </Typography>
                      {schedule.last_status === "failed" && (
                        <Stack
                          direction="column"
                          spacing={0.25}
                          sx={{ mt: 0.5 }}
                        >
                          <Stack
                            direction="row"
                            spacing={1}
                            alignItems="center"
                          >
                            <Label color="error">Last run failed</Label>
                            {canManage && (
                              <Typography
                                variant="caption"
                                color="text.secondary"
                              >
                                Save the schedule to run it as you.
                              </Typography>
                            )}
                          </Stack>
                          <Typography variant="caption" color="error.main">
                            {`Last attempt failed: ${
                              schedule.last_error ||
                              "Export could not be completed."
                            }`}
                          </Typography>
                        </Stack>
                      )}
                    </Stack>
                    <IntegrationAdminOnly allowed={canManage}>
                      <FormControlLabel
                        label={schedule.enabled ? "Enabled" : "Disabled"}
                        control={
                          <Switch
                            size="small"
                            checked={Boolean(schedule.enabled)}
                            disabled={
                              !canManage || Boolean(pending[schedule.id])
                            }
                            onChange={() => toggle(schedule)}
                            inputProps={{
                              role: "switch",
                              "aria-label": `Enabled: ${destinationLabel(
                                schedule.destination,
                              )}`,
                            }}
                          />
                        }
                      />
                    </IntegrationAdminOnly>
                    <IntegrationAdminOnly allowed={canManage}>
                      <Button
                        size="small"
                        disabled={!canManage}
                        onClick={() => {
                          setActionError("");
                          setEditing(schedule.id);
                        }}
                        aria-label={`Edit ${destinationLabel(
                          schedule.destination,
                        )}`}
                      >
                        Edit
                      </Button>
                    </IntegrationAdminOnly>
                    <IntegrationAdminOnly allowed={canManage}>
                      <Button
                        size="small"
                        color="error"
                        disabled={!canManage}
                        onClick={() => setDeleting(schedule)}
                        aria-label={`Delete ${destinationLabel(
                          schedule.destination,
                        )}`}
                      >
                        Delete
                      </Button>
                    </IntegrationAdminOnly>
                  </ListItem>
                ))}
              </List>
            )}
            {!loading && !loadError && canManage && waitsToRetry && (
              <Typography
                variant="caption"
                component="p"
                color="text.secondary"
                sx={{ mt: 1 }}
              >
                A failed export is tried again after a wait of up to one day.
                Once the cause is fixed, switch its schedule off and on to try
                again without the wait.
              </Typography>
            )}
            {actionError && (
              <Typography role="alert" sx={{ mt: 1 }}>
                {actionError}
              </Typography>
            )}
          </DialogContent>
          <DialogActions>
            <Button onClick={onClose}>Close</Button>
          </DialogActions>
        </>
      )}
      <ConfirmDialog
        open={Boolean(deleting)}
        onClose={() => setDeleting(null)}
        closeDisabled={deletePending}
        title="Delete export schedule?"
        content={
          deleting
            ? `Scheduled exports to ${destinationLabel(
                deleting.destination,
              )} will stop. This cannot be undone.`
            : ""
        }
        action={
          <Button
            variant="contained"
            color="error"
            onClick={confirmDelete}
            disabled={deletePending}
          >
            Delete
          </Button>
        }
      />
    </ClosableDialog>
  );
}

BulkExportSchedulesDialog.propTypes = {
  projectId: PropTypes.string.isRequired,
  onClose: PropTypes.func.isRequired,
};
