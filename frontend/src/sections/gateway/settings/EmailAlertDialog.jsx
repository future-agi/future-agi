import { getGatewayAuthenticationErrorMessage } from "src/utils/errorUtils";
import { useEffect, useMemo, useState } from "react";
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
  FormHelperText,
  FormLabel,
  IconButton,
  MenuItem,
  Stack,
  Tooltip,
  TextField,
  Typography,
} from "@mui/material";
import { LoadingButton } from "@mui/lab";
import { Controller, useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { isEqual, pickBy } from "lodash";
import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import NotificationFilters from "../notification-filters/NotificationFilters";
import { cleanFilters } from "../notification-filters/filterModel";
import {
  useCreateEmailAlert,
  useUpdateEmailAlert,
  useTestEmailAlert,
} from "./hooks/useEmailAlerts";
import {
  CERTIFICATE_UNVERIFIED,
  EVENT_OPTIONS,
  deliveryUnconfirmed,
  testSeverity,
} from "./emailAlertEvents";
import { smallFieldSx } from "../components/frame/fieldRow";

// Full timing detail behind the info tip under the event checkboxes.
const EVENT_TIMING_DETAIL =
  "Error occurred, Guardrail triggered and Budget exceeded are sent when the gateway logs the request; Budget exceeded is sent once per budget level per budget period, or, when the gateway does not name the level, once per error code per UTC day. Error rate spike, Latency spike and Cost threshold are checked every minute against your gateway's request logs, and sent again after each cooldown while the threshold is still crossed.";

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

const WHOLE_NUMBER = /^\d+$/;
const isEmail = (value) => z.email().safeParse(value).success;
// "Name <address>"; a name with a comma or an @ in it must be quoted. The same
// rule as agentcc/serializers/email_alert.py: Resend and SMTP take this form,
// SendGrid takes only the plain address.
const NAMED_ADDRESS = /^(?:"[^"<>\r\n]*"[ \t]*|[^"<>,@\r\n]*)<([^<>\s]+)>$/;
const isAddressFor = (provider, value) =>
  isEmail(
    provider === "sendgrid" ? value : value.match(NAMED_ADDRESS)?.[1] ?? value,
  );
// A recipient that the alert has stays valid while its provider is the same.
const isRecipientFor = (alert, provider, email) =>
  isAddressFor(provider, email) ||
  (alert?.provider === provider && Boolean(alert.recipients?.includes(email)));
const hasText = (value) => Boolean(value?.trim());

const storedConfigOf = (alert) =>
  alert?.providerConfig || alert?.provider_config || {};

// The server sends a saved password only to the host and port it was saved for.
const sameSmtpServer = (alert, host, port) => {
  const cfg = storedConfigOf(alert);
  return (
    host.trim().toLowerCase() === (cfg.host || "").trim().toLowerCase() &&
    Number(port) === Number(cfg.port || 587)
  );
};

const formValuesFor = (alert) => {
  const cfg = storedConfigOf(alert);
  const smtp = alert?.provider === "smtp";
  return {
    name: alert?.name || "",
    recipients: alert?.recipients || [],
    events: alert?.events || [],
    thresholds: thresholdState(alert?.thresholds),
    provider: alert?.provider || "sendgrid",
    apiKey: "",
    fromEmail: cfg.from_email || "",
    smtpHost: (smtp && cfg.host) || "",
    smtpPort: String((smtp && cfg.port) || 587),
    smtpUsername: (smtp && cfg.username) || "",
    smtpPassword: "",
    cooldownMinutes: String(
      alert?.cooldownMinutes ?? alert?.cooldown_minutes ?? 5,
    ),
    isActive: alert?.is_active !== false,
    filters: alert?.filters || {},
  };
};

const shownThresholdFields = (events) =>
  THRESHOLD_FIELDS.filter((field) =>
    field.events.some((event) => events.includes(event)),
  );

const alertSchema = (alert) => {
  const cfg = storedConfigOf(alert);
  const keeps = (provider, secret) =>
    Boolean(alert) && alert.provider === provider && Boolean(cfg[secret]);

  return z
    .object({
      name: z.string(),
      recipients: z.array(z.string()),
      events: z.array(z.string()),
      thresholds: z.record(z.string(), z.string()),
      provider: z.string(),
      apiKey: z.string(),
      fromEmail: z.string(),
      smtpHost: z.string(),
      smtpPort: z.string(),
      smtpUsername: z.string(),
      smtpPassword: z.string(),
      cooldownMinutes: z.string(),
      isActive: z.boolean(),
      filters: z.record(z.string(), z.any()),
    })
    .superRefine((values, ctx) => {
      const fail = (path, message) =>
        ctx.addIssue({ code: "custom", path, message });

      if (!hasText(values.name)) fail(["name"], "Enter an alert name.");
      const badRecipients = values.recipients.filter(
        (email) => !isRecipientFor(alert, values.provider, email),
      );
      if (values.recipients.length === 0) {
        fail(["recipients"], "Add at least one recipient.");
      } else if (badRecipients.length) {
        fail(["recipients"], `Not a valid email: ${badRecipients.join(", ")}`);
      }
      if (values.events.length === 0) {
        fail(["events"], "Select at least one event.");
      }
      shownThresholdFields(values.events).forEach((field) => {
        const text = values.thresholds[field.key] ?? "";
        if (text.trim() === "" || !field.check(Number(text))) {
          fail(["thresholds", field.key], field.error);
        }
      });

      if (values.provider === "smtp") {
        if (!hasText(values.smtpHost))
          fail(["smtpHost"], "Enter the SMTP host.");
        const port = Number(values.smtpPort);
        if (!WHOLE_NUMBER.test(values.smtpPort) || port < 1 || port > 65535) {
          fail(["smtpPort"], "Enter a port from 1 to 65535.");
        }
        const hasUsername = hasText(values.smtpUsername);
        const savedPassword = keeps("smtp", "password");
        const hasPassword =
          hasText(values.smtpPassword) ||
          (savedPassword &&
            sameSmtpServer(alert, values.smtpHost, values.smtpPort));
        // An older alert can hold a username with no password: it sends without a
        // login, and the server keeps it while the username stays.
        const keepsUsernameAlone =
          keeps("smtp", "username") &&
          !savedPassword &&
          values.smtpUsername === cfg.username;
        if (hasUsername && !hasPassword && !keepsUsernameAlone) {
          fail(
            ["smtpPassword"],
            savedPassword
              ? "Enter the password again: the saved one is only sent to the host and port it was saved for."
              : "Enter the password too, or clear the username.",
          );
        }
        if (!hasUsername && hasText(values.smtpPassword)) {
          fail(
            ["smtpUsername"],
            "Enter the username too, or clear the password.",
          );
        }
      } else if (
        !hasText(values.apiKey) &&
        !keeps(values.provider, "api_key")
      ) {
        fail(["apiKey"], "Enter the API key.");
      }
      const fromEmail = values.fromEmail.trim();
      const keepsSender =
        values.provider !== "sendgrid" &&
        keeps(values.provider, "from_email") &&
        fromEmail === cfg.from_email.trim();
      if (!fromEmail) {
        fail(["fromEmail"], "Enter the from email.");
      } else if (!keepsSender && !isAddressFor(values.provider, fromEmail)) {
        fail(["fromEmail"], "Enter a valid email address.");
      }

      if (!WHOLE_NUMBER.test(values.cooldownMinutes)) {
        fail(
          ["cooldownMinutes"],
          "Enter a whole number of minutes, 0 or more.",
        );
      }
    });
};

const buildProviderConfig = (values, alert) => {
  const fromEmail = values.fromEmail.trim();
  if (values.provider === "smtp") {
    const config = {
      host: values.smtpHost.trim(),
      port: Number(values.smtpPort),
      from_email: fromEmail,
      use_tls: true,
    };
    if (values.smtpUsername) config.username = values.smtpUsername;
    if (values.smtpPassword) config.password = values.smtpPassword;
    // An older alert can hold a password with no username: it sends without a
    // login, and the server saves both or neither.
    const saved = storedConfigOf(alert);
    const clearsSavedLogin =
      alert?.provider === "smtp" &&
      (hasText(saved.username) || hasText(saved.password)) &&
      !hasText(values.smtpUsername);
    if (clearsSavedLogin) {
      config.username = "";
      config.password = "";
    }
    return config;
  }
  const config = { from_email: fromEmail };
  if (values.apiKey) config.api_key = values.apiKey;
  return config;
};

const thresholdPayloadFor = (stored, values) => {
  const payload = {};
  for (const [key, value] of Object.entries(stored || {})) {
    const field = THRESHOLD_FIELDS.find((f) => f.key === key);
    if (!field || (typeof value === "number" && field.check(value))) {
      payload[key] = value;
    }
  }
  for (const field of shownThresholdFields(values.events)) {
    payload[field.key] = Number(values.thresholds[field.key]);
  }
  return payload;
};

const payloadFor = (values, alert) => ({
  name: values.name.trim(),
  recipients: values.recipients,
  events: values.events,
  thresholds: thresholdPayloadFor(alert?.thresholds, values),
  provider: values.provider,
  provider_config: buildProviderConfig(values, alert),
  cooldown_minutes: Number(values.cooldownMinutes),
  is_active: values.isActive,
  filters: cleanFilters(values.filters),
});

// What the person changed. The server keeps the rest as it is, also a setting that this
// form does not show, such as TLS, and what somebody else saved meanwhile.
const changesOf = (values, alert) => {
  const payload = payloadFor(values, alert);
  const untouched = payloadFor(formValuesFor(alert), alert);
  untouched.thresholds = alert.thresholds || {};
  if (payload.provider_config.password || payload.provider_config.api_key) {
    // Typed for the server that this form shows. Somebody else can have moved the alert
    // to another one meanwhile, and the server keeps the secret from that one.
    const { host, port } = storedConfigOf(alert);
    payload.shown_connection = {
      provider: alert.provider,
      host: host ?? null,
      port: port ?? null,
    };
  }
  if (payload.provider !== untouched.provider) return payload;
  payload.provider_config = pickBy(
    payload.provider_config,
    (value, key) => !isEqual(value, untouched.provider_config[key]),
  );
  untouched.provider_config = {};
  return pickBy(payload, (value, key) => !isEqual(value, untouched[key]));
};

function FormField({ control, name, helperText, deps, ...props }) {
  return (
    <Controller
      name={name}
      control={control}
      rules={deps ? { deps } : undefined}
      render={({ field, fieldState: { error } }) => (
        <TextField
          {...field}
          {...props}
          size="small"
          fullWidth
          error={Boolean(error)}
          helperText={error?.message ?? helperText}
        />
      )}
    />
  );
}

FormField.propTypes = {
  control: PropTypes.object.isRequired,
  name: PropTypes.string.isRequired,
  helperText: PropTypes.node,
  deps: PropTypes.arrayOf(PropTypes.string),
};

export default function EmailAlertDialog({ open, onClose, alert }) {
  const isEdit = Boolean(alert);
  const schema = useMemo(() => alertSchema(alert), [alert]);
  const { control, handleSubmit, reset, trigger, watch, formState } = useForm({
    mode: "onTouched",
    resolver: zodResolver(schema),
    defaultValues: formValuesFor(alert),
  });
  const [filtersIncomplete, setFiltersIncomplete] = useState(false);
  const [error, setError] = useState(null);
  const [testResult, setTestResult] = useState(null);

  const { mutate: createAlert, isPending: isCreating } = useCreateEmailAlert();
  const { mutate: updateAlert, isPending: isUpdating } = useUpdateEmailAlert();
  const { mutate: testAlert, isPending: isTesting } = useTestEmailAlert();

  const [savedAlertToCheck, setSavedAlertToCheck] = useState(null);

  useEffect(() => {
    reset(formValuesFor(alert));
    setSavedAlertToCheck(open ? alert : null);
    setError(null);
    setTestResult(null);
  }, [alert, open, reset]);

  useEffect(() => {
    if (savedAlertToCheck) trigger();
  }, [savedAlertToCheck, trigger]);

  const events = watch("events");
  const provider = watch("provider");
  const cooldownMinutes = watch("cooldownMinutes");
  const [smtpHost, smtpPort] = watch(["smtpHost", "smtpPort"]);
  const shownThresholds = shownThresholdFields(events);
  const keepsSecret = (secret) =>
    isEdit &&
    alert.provider === provider &&
    Boolean(storedConfigOf(alert)[secret]);

  const onSubmit = (values) => {
    setError(null);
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
      updateAlert({ id: alert.id, ...changesOf(values, alert) }, handler);
    } else {
      createAlert(payloadFor(values), handler);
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
            severity: data?.status ? testSeverity(data) : "error",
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

  return (
    <ClosableDialog
      open={open}
      onClose={onClose}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 720, ...smallFieldSx } }}
      fullWidth
    >
      <DialogTitle>
        <Typography fontWeight={600}>
          {isEdit ? "Edit email alert" : "New email alert"}
        </Typography>
      </DialogTitle>

      <DialogContent dividers>
        <Stack spacing={2.5} sx={{ pt: 1 }}>
          {alert?.last_error && (
            <Alert severity="error" sx={{ overflowWrap: "anywhere" }}>
              Last delivery failed: {alert.last_error}
            </Alert>
          )}
          {alert?.certificate_unverified && (
            <Alert severity="warning">{CERTIFICATE_UNVERIFIED}</Alert>
          )}
          {alert?.delivery_unconfirmed && (
            <Alert severity="warning">
              {deliveryUnconfirmed(alert.provider)}
            </Alert>
          )}
          <FormField
            control={control}
            name="name"
            label="Alert name"
            required
            placeholder="e.g. Production error alerts"
          />

          <Controller
            name="recipients"
            control={control}
            render={({ field, fieldState: { error: fieldError } }) => (
              <Autocomplete
                multiple
                freeSolo
                autoSelect
                options={[]}
                value={field.value}
                onChange={(_, newValue) =>
                  field.onChange(newValue.map((email) => email.trim()))
                }
                onBlur={field.onBlur}
                renderTags={(value, getTagProps) =>
                  value.map((option, index) => (
                    <Chip
                      variant="outlined"
                      label={option}
                      size="small"
                      color={
                        isRecipientFor(alert, provider, option)
                          ? "default"
                          : "error"
                      }
                      {...getTagProps({ index })}
                      key={option}
                    />
                  ))
                }
                renderInput={(params) => (
                  <TextField
                    {...params}
                    inputRef={field.ref}
                    label="Recipients"
                    required
                    size="small"
                    placeholder="Type email and press Enter"
                    error={Boolean(fieldError)}
                    helperText={
                      fieldError?.message ??
                      "Press Enter after each email address"
                    }
                  />
                )}
              />
            )}
          />

          <Controller
            name="events"
            control={control}
            render={({ field, fieldState: { error: fieldError } }) => (
              <FormControl
                component="fieldset"
                required
                error={Boolean(fieldError)}
                onBlur={field.onBlur}
              >
                <FormLabel
                  component="legend"
                  sx={{
                    typography: "s2",
                    fontWeight: 500,
                    mb: 1,
                    color: "text.primary",
                  }}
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
                          checked={field.value.includes(opt.value)}
                          onChange={() =>
                            field.onChange(
                              field.value.includes(opt.value)
                                ? field.value.filter((e) => e !== opt.value)
                                : [...field.value, opt.value],
                            )
                          }
                        />
                      }
                      label={
                        <Typography sx={{ typography: "s2" }}>
                          {opt.label}
                        </Typography>
                      }
                    />
                  ))}
                </Stack>
                {fieldError && (
                  <FormHelperText sx={{ mx: 0 }}>
                    {fieldError.message}
                  </FormHelperText>
                )}
                <Stack
                  direction="row"
                  alignItems="center"
                  gap={0.5}
                  sx={{ mt: 0.5 }}
                >
                  <Typography typography="s3" color="text.secondary">
                    Request events send when the request is logged; spikes and
                    cost are checked every minute.
                  </Typography>
                  <Tooltip title={EVENT_TIMING_DETAIL}>
                    <IconButton
                      size="small"
                      aria-label="When alert events send"
                    >
                      <Iconify icon="solar:info-circle-linear" width={14} />
                    </IconButton>
                  </Tooltip>
                </Stack>
              </FormControl>
            )}
          />

          <Controller
            name="filters"
            control={control}
            render={({ field }) => (
              <NotificationFilters
                key={`${alert?.id ?? "new"}-${open}`}
                value={field.value}
                onChange={field.onChange}
                onIncompleteChange={setFiltersIncomplete}
                subject="this alert's emails"
                statusNote="Narrows Error occurred only. Filters apply to the events sent when the gateway logs a request."
              />
            )}
          />

          {shownThresholds.length > 0 && (
            <Box>
              <Typography
                sx={{
                  typography: "s2",
                  fontWeight: 500,
                  mb: 1,
                  color: "text.primary",
                }}
              >
                Thresholds
              </Typography>
              <Stack spacing={2}>
                {shownThresholds.map((field) => (
                  <FormField
                    key={field.key}
                    control={control}
                    name={`thresholds.${field.key}`}
                    label={field.label}
                    required
                    type="number"
                    helperText={field.helperText}
                  />
                ))}
              </Stack>
            </Box>
          )}

          <FormField
            control={control}
            name="provider"
            // Which addresses are valid depends on the provider.
            deps={["recipients", "fromEmail"].filter(
              (field) => isEdit || formState.touchedFields[field],
            )}
            select
            label="Email provider"
            required
          >
            {PROVIDER_OPTIONS.map((p) => (
              <MenuItem key={p.value} value={p.value}>
                {p.label}
              </MenuItem>
            ))}
          </FormField>

          {provider === "smtp" ? (
            <Stack spacing={2}>
              <FormField
                control={control}
                name="smtpHost"
                deps={["smtpPassword"]}
                label="SMTP host"
                required
                placeholder="smtp.gmail.com"
              />
              <FormField
                control={control}
                name="smtpPort"
                deps={["smtpPassword"]}
                label="SMTP port"
                required
                type="number"
              />
              <FormField
                control={control}
                name="smtpUsername"
                deps={["smtpPassword"]}
                label="Username"
                helperText="Optional. Fill in both username and password, or neither."
              />
              <FormField
                control={control}
                name="smtpPassword"
                deps={["smtpUsername"]}
                label="Password"
                type="password"
                placeholder={
                  keepsSecret("password") &&
                  sameSmtpServer(alert, smtpHost, smtpPort)
                    ? "Leave empty to keep current"
                    : ""
                }
                helperText="Optional. Fill in both username and password, or neither."
              />
            </Stack>
          ) : (
            <FormField
              control={control}
              name="apiKey"
              label="API key"
              type="password"
              required={!keepsSecret("api_key")}
              placeholder={
                keepsSecret("api_key") ? "Leave empty to keep current" : ""
              }
            />
          )}

          <FormField
            control={control}
            name="fromEmail"
            label="From email"
            required
            placeholder="alerts@yourdomain.com"
            helperText="A sender your email provider has verified."
          />

          <FormField
            control={control}
            name="cooldownMinutes"
            label="Cooldown (minutes)"
            type="number"
            helperText={
              cooldownMinutes === "0"
                ? "No cooldown, sends on every matching event."
                : "At most one email per alert every cooldown period; events in between are sent together in the next email."
            }
          />

          <Controller
            name="isActive"
            control={control}
            render={({ field }) => (
              <FormControlLabel
                control={
                  <Checkbox
                    checked={field.value}
                    onChange={(e) => field.onChange(e.target.checked)}
                    size="small"
                  />
                }
                label={
                  <Typography sx={{ typography: "s2" }}>
                    Alert is active
                  </Typography>
                }
              />
            )}
          />

          {error && <Alert severity="error">{error}</Alert>}
          {testResult && (
            <Alert severity={testResult.severity}>{testResult.message}</Alert>
          )}
        </Stack>
      </DialogContent>

      <DialogActions sx={{ px: 3, py: 2 }}>
        {/* The form is long: the field that keeps the button off can be out of
            sight. */}
        {formState.errors.recipients && (
          <Typography
            typography="s3"
            color="error.main"
            sx={{ mr: "auto", minWidth: 0, overflowWrap: "anywhere" }}
          >
            {`Recipients: ${formState.errors.recipients.message}`}
          </Typography>
        )}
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
          disabled={!formState.isValid || filtersIncomplete}
          onClick={handleSubmit(onSubmit)}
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
