import { getGatewayAuthenticationErrorMessage } from "src/utils/errorUtils";
import { useEffect, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Autocomplete,
  Box,
  Button,
  Checkbox,
  Chip,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControl,
  FormControlLabel,
  FormLabel,
  IconButton,
  MenuItem,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { LoadingButton } from "@mui/lab";
import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import NotificationFilters from "../notification-filters/NotificationFilters";
import { cleanFilters } from "../notification-filters/filterModel";
import {
  useCreateEmailAlert,
  useUpdateEmailAlert,
  useTestEmailAlert,
} from "./hooks/useEmailAlerts";

const EVENT_OPTIONS = [
  { value: "budget.exceeded", label: "Budget exceeded" },
  { value: "error.occurred", label: "Error occurred" },
  { value: "error.rate_spike", label: "Error rate spike" },
  { value: "guardrail.triggered", label: "Guardrail triggered" },
  { value: "latency.spike", label: "Latency spike" },
  { value: "cost.threshold", label: "Cost threshold" },
];

// Request events are sent when the gateway's request log arrives; threshold
// events are evaluated every minute from the org's request logs (R7-ALERTS).
const THRESHOLD_EVENTS = [
  "error.rate_spike",
  "latency.spike",
  "cost.threshold",
];

// The backend's defaults (agentcc/services/alert_dispatcher.py DEFAULT_THRESHOLDS).
const THRESHOLD_DEFAULTS = {
  error_rate_percent: 5,
  latency_ms: 5000,
  cost_usd: 10,
  window_minutes: 5,
  min_requests: 5,
};

const THRESHOLD_FIELDS = [
  {
    key: "error_rate_percent",
    label: "Error rate (%)",
    events: ["error.rate_spike"],
    helperText: "Share of failed requests in the window",
    check: (v) => v > 0 && v <= 100,
    error: "Error rate must be above 0 and at most 100.",
  },
  {
    key: "latency_ms",
    label: "p95 latency (ms)",
    events: ["latency.spike"],
    helperText: "95th percentile latency in the window",
    check: (v) => Number.isInteger(v) && v >= 1,
    error: "p95 latency must be a whole number of milliseconds, at least 1.",
  },
  {
    key: "cost_usd",
    label: "Spend (USD)",
    events: ["cost.threshold"],
    helperText: "Total spend in the window",
    check: (v) => v > 0,
    error: "Spend must be above 0.",
  },
  {
    key: "window_minutes",
    label: "Window (minutes)",
    events: THRESHOLD_EVENTS,
    helperText: "How far back each check looks (1 to 1440)",
    check: (v) => Number.isInteger(v) && v >= 1 && v <= 1440,
    error: "Window must be a whole number of minutes from 1 to 1440.",
  },
  {
    key: "min_requests",
    label: "Minimum requests",
    events: ["error.rate_spike", "latency.spike"],
    helperText:
      "Rate and latency are checked only with at least this many requests",
    check: (v) => Number.isInteger(v) && v >= 1,
    error: "Minimum requests must be a whole number, at least 1.",
  },
];

const thresholdState = (stored) => {
  const values = { ...THRESHOLD_DEFAULTS, ...(stored || {}) };
  return Object.fromEntries(
    THRESHOLD_FIELDS.map((f) => [f.key, String(values[f.key])]),
  );
};

const PROVIDER_OPTIONS = [
  { value: "sendgrid", label: "SendGrid" },
  { value: "resend", label: "Resend" },
  { value: "smtp", label: "SMTP" },
];

// Full timing detail behind the info tip under the event checkboxes.
const EVENT_TIMING_DETAIL =
  "Error occurred, Guardrail triggered and Budget exceeded are sent when the gateway logs the request; Budget exceeded is sent once per budget level per budget period, or, when the gateway does not name the level, once per error code per UTC day. Error rate spike, Latency spike and Cost threshold are checked every minute against your gateway's request logs, and sent again after each cooldown while the threshold is still crossed.";

export default function EmailAlertDialog({ open, onClose, alert }) {
  const isEdit = Boolean(alert);

  const [name, setName] = useState(alert?.name || "");
  const [recipients, setRecipients] = useState(alert?.recipients || []);
  const [events, setEvents] = useState(alert?.events || []);
  const [provider, setProvider] = useState(alert?.provider || "sendgrid");
  const [cooldownMinutes, setCooldownMinutes] = useState(
    alert?.cooldownMinutes ?? alert?.cooldown_minutes ?? 5,
  );
  const [isActive, setIsActive] = useState(alert?.is_active !== false);
  const [filters, setFilters] = useState(alert?.filters || {});
  const [thresholds, setThresholds] = useState(() =>
    thresholdState(alert?.thresholds),
  );

  // Provider config
  const [apiKey, setApiKey] = useState("");
  const [fromEmail, setFromEmail] = useState("");
  const [smtpHost, setSmtpHost] = useState("");
  const [smtpPort, setSmtpPort] = useState(587);
  const [smtpUsername, setSmtpUsername] = useState("");
  const [smtpPassword, setSmtpPassword] = useState("");

  const [error, setError] = useState(null);
  const [testResult, setTestResult] = useState(null);

  const { mutate: createAlert, isPending: isCreating } = useCreateEmailAlert();
  const { mutate: updateAlert, isPending: isUpdating } = useUpdateEmailAlert();
  const { mutate: testAlert, isPending: isTesting } = useTestEmailAlert();

  useEffect(() => {
    if (alert) {
      setName(alert.name || "");
      setRecipients(alert.recipients || []);
      setEvents(alert.events || []);
      setProvider(alert.provider || "sendgrid");
      setCooldownMinutes(alert.cooldownMinutes ?? alert.cooldown_minutes ?? 5);
      setIsActive(alert.is_active !== false);
      setFilters(alert.filters || {});
      setThresholds(thresholdState(alert.thresholds));
      // Provider config is masked, so we don't pre-fill sensitive fields
      const cfg = alert.providerConfig || alert.provider_config || {};
      setFromEmail(cfg.from_email || "");
      if (alert.provider === "smtp") {
        setSmtpHost(cfg.host || "");
        setSmtpPort(cfg.port || 587);
        setSmtpUsername(cfg.username || "");
      }
    } else {
      setName("");
      setRecipients([]);
      setEvents([]);
      setProvider("sendgrid");
      setCooldownMinutes(5);
      setIsActive(true);
      setFilters({});
      setThresholds(thresholdState());
      setApiKey("");
      setFromEmail("");
      setSmtpHost("");
      setSmtpPort(587);
      setSmtpUsername("");
      setSmtpPassword("");
    }
    setError(null);
    setTestResult(null);
  }, [alert, open]);

  const shownThresholds = THRESHOLD_FIELDS.filter((field) =>
    field.events.some((event) => events.includes(event)),
  );

  const setThreshold = (key, value) =>
    setThresholds((prev) => ({ ...prev, [key]: value }));

  const buildProviderConfig = () => {
    if (provider === "sendgrid" || provider === "resend") {
      const config = { from_email: fromEmail };
      if (apiKey) config.api_key = apiKey;
      return config;
    }
    if (provider === "smtp") {
      const config = {
        host: smtpHost,
        port: smtpPort,
        from_email: fromEmail,
        use_tls: true,
      };
      if (smtpUsername) config.username = smtpUsername;
      if (smtpPassword) config.password = smtpPassword;
      return config;
    }
    return {};
  };

  const handleSave = () => {
    setError(null);
    if (!name.trim()) {
      setError("Alert name is required.");
      return;
    }
    if (recipients.length === 0) {
      setError("At least one recipient is required.");
      return;
    }
    if (events.length === 0) {
      setError("Select at least one event type.");
      return;
    }

    // Stored keys the dialog does not show are kept as they are, except a
    // threshold value the backend would refuse (it is never evaluated).
    const thresholdPayload = {};
    for (const [key, value] of Object.entries(alert?.thresholds || {})) {
      const field = THRESHOLD_FIELDS.find((f) => f.key === key);
      if (!field || (typeof value === "number" && field.check(value))) {
        thresholdPayload[key] = value;
      }
    }
    for (const field of shownThresholds) {
      const value = Number(thresholds[field.key]);
      if (thresholds[field.key] === "" || !field.check(value)) {
        setError(field.error);
        return;
      }
      thresholdPayload[field.key] = value;
    }

    const payload = {
      name: name.trim(),
      recipients,
      events,
      thresholds: thresholdPayload,
      provider,
      provider_config: buildProviderConfig(),
      cooldown_minutes: cooldownMinutes,
      is_active: isActive,
      filters: cleanFilters(filters),
    };

    const handler = {
      onSuccess: () => onClose(),
      onError: (err) => {
        setError(
          getGatewayAuthenticationErrorMessage(err) ||
            err?.response?.data?.message ||
            err?.message ||
            "Failed to save alert.",
        );
      },
    };

    if (isEdit) {
      updateAlert({ id: alert.id, ...payload }, handler);
    } else {
      createAlert(payload, handler);
    }
  };

  const handleTest = () => {
    if (!isEdit) return;
    setTestResult(null);
    testAlert(
      { id: alert.id },
      {
        onSuccess: (data) => {
          setTestResult({
            severity: data?.status ? "success" : "error",
            message:
              data?.result?.message || data?.message || "Test completed.",
          });
        },
        onError: (err) => {
          setTestResult({
            severity: "error",
            message:
              getGatewayAuthenticationErrorMessage(err) ||
              err?.response?.data?.message ||
              "Test failed.",
          });
        },
      },
    );
  };

  const toggleEvent = (eventValue) => {
    setEvents((prev) =>
      prev.includes(eventValue)
        ? prev.filter((e) => e !== eventValue)
        : [...prev, eventValue],
    );
  };

  return (
    <ClosableDialog
      open={open}
      onClose={onClose}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 720 } }}
      fullWidth
    >
      <DialogTitle>
        {isEdit ? "Edit email alert" : "New email alert"}
      </DialogTitle>

      <DialogContent dividers>
        <Stack spacing={2.5} sx={{ pt: 1 }}>
          <TextField
            label="Alert name"
            value={name}
            onChange={(e) => setName(e.target.value)}
            size="small"
            fullWidth
            required
            placeholder="e.g. Production error alerts"
          />

          <Autocomplete
            multiple
            freeSolo
            options={[]}
            value={recipients}
            onChange={(_, newValue) => setRecipients(newValue)}
            renderTags={(value, getTagProps) =>
              value.map((option, index) => (
                <Chip
                  variant="outlined"
                  label={option}
                  size="small"
                  {...getTagProps({ index })}
                  key={option}
                />
              ))
            }
            renderInput={(params) => (
              <TextField
                {...params}
                label="Recipients"
                size="small"
                placeholder="Type email and press Enter"
                helperText="Press Enter after each email address"
              />
            )}
          />

          <FormControl component="fieldset" variant="standard">
            <FormLabel
              component="legend"
              sx={{ typography: "m3", color: "text.primary", mb: 1 }}
            >
              Alert events
            </FormLabel>
            <Stack spacing={0.5}>
              {EVENT_OPTIONS.map((opt) => (
                <FormControlLabel
                  key={opt.value}
                  control={
                    <Checkbox
                      size="small"
                      checked={events.includes(opt.value)}
                      onChange={() => toggleEvent(opt.value)}
                    />
                  }
                  label={<Typography typography="s1">{opt.label}</Typography>}
                />
              ))}
            </Stack>
            <Stack
              direction="row"
              alignItems="center"
              gap={0.5}
              sx={{ mt: 0.5 }}
            >
              <Typography typography="s3" color="text.secondary">
                Request events send when the request is logged; spikes and cost
                are checked every minute.
              </Typography>
              <Tooltip title={EVENT_TIMING_DETAIL}>
                <IconButton size="small" aria-label="When alert events send">
                  <Iconify icon="solar:info-circle-linear" width={14} />
                </IconButton>
              </Tooltip>
            </Stack>
          </FormControl>

          <NotificationFilters
            key={`${alert?.id ?? "new"}-${open}`}
            value={filters}
            onChange={setFilters}
            subject="this alert's emails"
            statusNote="Narrows Error occurred only. Filters apply to the events sent when the gateway logs a request."
          />

          {shownThresholds.length > 0 && (
            <Box>
              <Typography
                component="h3"
                typography="m3"
                color="text.primary"
                sx={{ mb: 1 }}
              >
                Thresholds
              </Typography>
              <Stack spacing={2}>
                {shownThresholds.map((field) => (
                  <TextField
                    key={field.key}
                    label={field.label}
                    value={thresholds[field.key]}
                    onChange={(e) => setThreshold(field.key, e.target.value)}
                    size="small"
                    fullWidth
                    type="number"
                    helperText={field.helperText}
                  />
                ))}
              </Stack>
            </Box>
          )}

          <TextField
            select
            label="Email provider"
            value={provider}
            onChange={(e) => setProvider(e.target.value)}
            size="small"
            fullWidth
          >
            {PROVIDER_OPTIONS.map((p) => (
              <MenuItem key={p.value} value={p.value}>
                {p.label}
              </MenuItem>
            ))}
          </TextField>

          {/* Provider-specific config */}
          {(provider === "sendgrid" || provider === "resend") && (
            <Stack spacing={2}>
              <TextField
                label="API key"
                value={apiKey}
                onChange={(e) => setApiKey(e.target.value)}
                size="small"
                fullWidth
                type="password"
                placeholder={isEdit ? "Leave empty to keep current" : ""}
              />
              <TextField
                label="From email"
                value={fromEmail}
                onChange={(e) => setFromEmail(e.target.value)}
                size="small"
                fullWidth
                placeholder="alerts@yourdomain.com"
              />
            </Stack>
          )}

          {provider === "smtp" && (
            <Stack spacing={2}>
              <TextField
                label="SMTP host"
                value={smtpHost}
                onChange={(e) => setSmtpHost(e.target.value)}
                size="small"
                fullWidth
                required
                placeholder="smtp.gmail.com"
              />
              <TextField
                label="SMTP port"
                value={smtpPort}
                onChange={(e) => setSmtpPort(Number(e.target.value))}
                size="small"
                fullWidth
                type="number"
              />
              <TextField
                label="Username"
                value={smtpUsername}
                onChange={(e) => setSmtpUsername(e.target.value)}
                size="small"
                fullWidth
              />
              <TextField
                label="Password"
                value={smtpPassword}
                onChange={(e) => setSmtpPassword(e.target.value)}
                size="small"
                fullWidth
                type="password"
                placeholder={isEdit ? "Leave empty to keep current" : ""}
              />
              <TextField
                label="From email"
                value={fromEmail}
                onChange={(e) => setFromEmail(e.target.value)}
                size="small"
                fullWidth
                placeholder="alerts@yourdomain.com"
              />
            </Stack>
          )}

          <TextField
            label="Cooldown (minutes)"
            value={cooldownMinutes}
            onChange={(e) => setCooldownMinutes(Number(e.target.value))}
            size="small"
            fullWidth
            type="number"
            helperText="At most one email per alert every cooldown period; events in between are sent together in the next email."
          />

          <FormControlLabel
            control={
              <Checkbox
                checked={isActive}
                onChange={(e) => setIsActive(e.target.checked)}
                size="small"
              />
            }
            label={
              <Typography sx={{ typography: "s2" }}>Alert is active</Typography>
            }
          />

          {error && <Alert severity="error">{error}</Alert>}
          {testResult && (
            <Alert severity={testResult.severity}>{testResult.message}</Alert>
          )}
        </Stack>
      </DialogContent>

      <DialogActions sx={{ px: 3, py: 2 }}>
        {isEdit && (
          <LoadingButton
            variant="outlined"
            size="small"
            loading={isTesting}
            onClick={handleTest}
            startIcon={<Iconify icon="solar:letter-linear" />}
            sx={{ mr: "auto" }}
          >
            Send test
          </LoadingButton>
        )}
        <Button variant="outlined" size="small" onClick={onClose}>
          Cancel
        </Button>
        <LoadingButton
          variant="contained"
          color="primary"
          size="small"
          loading={isCreating || isUpdating}
          onClick={handleSave}
        >
          {isEdit ? "Update" : "Create"}
        </LoadingButton>
      </DialogActions>
    </ClosableDialog>
  );
}

EmailAlertDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  alert: PropTypes.object,
};
