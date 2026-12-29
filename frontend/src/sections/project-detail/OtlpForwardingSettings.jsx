import { LoadingButton } from "@mui/lab";
import {
  Box,
  Button,
  FormControlLabel,
  IconButton,
  Switch,
  TextField,
  Typography,
} from "@mui/material";
import PropTypes from "prop-types";
import React, { useEffect, useState } from "react";
import Iconify from "src/components/iconify";
import { useCanManageIntegrations } from "src/sections/settings/integrations/access";
import {
  useGetOtlpForwarding,
  useSaveOtlpForwarding,
  useTestOtlpForwarding,
} from "src/api/project/otlp-forwarding";
import { getInlineActionErrorMessage } from "src/utils/errorUtils";

const emptyRow = () => ({ name: "", value: "" });

const validateOtlpForwarding = ({ endpointUrl, samplingRatio }) => {
  const errors = {};
  const url = (endpointUrl ?? "").trim();
  if (url && !/^https:\/\/[^\s/]+/i.test(url)) {
    errors.endpointUrl = "Endpoint URL must start with https://";
  }
  const ratio = Number(samplingRatio);
  if (samplingRatio === "" || Number.isNaN(ratio) || ratio < 0 || ratio > 1) {
    errors.samplingRatio = "Sampling ratio must be between 0 and 1";
  }
  return errors;
};

const OtlpForwardingSettings = ({ projectId }) => {
  // Changing where a project's spans go is open to the roles the API allows
  // (futureagi/tracer/views/otlp_forwarding.py): an organization Owner or
  // Admin, or an Admin of this workspace. Every other role reads it.
  const canManage = useCanManageIntegrations();
  const { data: config } = useGetOtlpForwarding(projectId);
  const { mutate: save, isPending: isSaving } =
    useSaveOtlpForwarding(projectId);
  const {
    mutate: sendTest,
    isPending: isTesting,
    data: testResult,
    error: testError,
  } = useTestOtlpForwarding(projectId);

  const [endpointUrl, setEndpointUrl] = useState("");
  const [enabled, setEnabled] = useState(false);
  const [samplingRatio, setSamplingRatio] = useState("1");
  const [rows, setRows] = useState([]);
  const [headersTouched, setHeadersTouched] = useState(false);
  const [submitted, setSubmitted] = useState(false);
  const [saveError, setSaveError] = useState("");

  useEffect(() => {
    if (!config) return;
    setEndpointUrl(config.endpoint_url ?? "");
    setEnabled(Boolean(config.enabled));
    setSamplingRatio(String(config.sampling_ratio ?? 1));
    setRows([]);
    setHeadersTouched(false);
  }, [config]);

  const errors = validateOtlpForwarding({ endpointUrl, samplingRatio });
  const hasHeaders = Boolean(config?.has_headers);

  const updateRow = (index, patch) => {
    setHeadersTouched(true);
    setRows((prev) =>
      prev.map((r, i) => (i === index ? { ...r, ...patch } : r)),
    );
  };

  const handleSave = () => {
    if (!canManage) return;
    setSubmitted(true);
    setSaveError("");
    if (Object.keys(errors).length || !endpointUrl.trim()) return;
    const payload = {
      endpoint_url: endpointUrl.trim(),
      enabled,
      sampling_ratio: Number(samplingRatio),
    };
    if (headersTouched) {
      payload.headers = rows
        .filter((r) => r.name.trim())
        .reduce((acc, r) => ({ ...acc, [r.name.trim()]: r.value }), {});
    }
    save(payload, {
      onError: (err) =>
        setSaveError(
          getInlineActionErrorMessage(
            err,
            "Could not save trace forwarding settings",
            { allowPermissionDenied: true },
          ),
        ),
    });
  };

  const showUrlError = submitted && !endpointUrl.trim();
  const urlError =
    errors.endpointUrl ||
    (showUrlError ? "Endpoint URL is required" : undefined);

  let testMessage = null;
  if (testResult) {
    testMessage = testResult.ok
      ? `Test span delivered${testResult.status_code ? ` (HTTP ${testResult.status_code})` : ""}`
      : `Test failed: ${testResult.error || "unknown error"}${testResult.status_code ? ` (HTTP ${testResult.status_code})` : ""}`;
  } else if (testError) {
    testMessage = getInlineActionErrorMessage(
      testError,
      "Test failed: could not reach the server",
      { allowPermissionDenied: true },
    );
  }

  return (
    <Box
      data-testid="otlp-forwarding-settings"
      sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
    >
      <Typography typography="m3" color="text.primary">
        Trace forwarding (OTLP)
      </Typography>
      <Typography typography="s3" color="text.secondary">
        Send a copy of this project&apos;s traces to your own OTLP/HTTP
        endpoint. Spans are forwarded after privacy masking.
      </Typography>
      {!canManage && (
        <Typography typography="s3" color="text.secondary">
          Only an organization Owner or Admin, or an Admin of this workspace,
          can change where this project&apos;s spans are forwarded.
        </Typography>
      )}
      <TextField
        size="small"
        label="Endpoint URL"
        placeholder="https://otel.example.com/v1/traces"
        value={endpointUrl}
        onChange={(e) => setEndpointUrl(e.target.value)}
        disabled={!canManage}
        error={Boolean(urlError)}
        helperText={urlError}
        fullWidth
      />
      <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
        <Typography typography="s1" color="text.primary">
          Headers
        </Typography>
        {hasHeaders && !headersTouched && (
          <Typography typography="s3" color="text.secondary">
            N/A - saved headers hidden. Add headers below to replace them.
            Changing the endpoint URL needs the headers again.
          </Typography>
        )}
        {rows.map((row, index) => (
          <Box key={index} sx={{ display: "flex", gap: 1 }}>
            <TextField
              size="small"
              placeholder="Header name"
              inputProps={{ "aria-label": `Header name ${index + 1}` }}
              value={row.name}
              onChange={(e) => updateRow(index, { name: e.target.value })}
              disabled={!canManage}
            />
            <TextField
              size="small"
              type="password"
              placeholder="Header value"
              autoComplete="off"
              inputProps={{ "aria-label": `Header value ${index + 1}` }}
              value={row.value}
              onChange={(e) => updateRow(index, { value: e.target.value })}
              disabled={!canManage}
              fullWidth
            />
            <IconButton
              size="small"
              aria-label={`Remove header ${index + 1}`}
              disabled={!canManage}
              onClick={() => {
                setHeadersTouched(true);
                setRows((prev) => prev.filter((_, i) => i !== index));
              }}
            >
              <Iconify icon="solar:trash-bin-trash-linear" width={14} />
            </IconButton>
          </Box>
        ))}
        <Box sx={{ display: "flex", gap: 1 }}>
          <Button
            size="small"
            variant="outlined"
            disabled={!canManage}
            onClick={() => {
              setHeadersTouched(true);
              setRows((prev) => [...prev, emptyRow()]);
            }}
          >
            Add header
          </Button>
          {hasHeaders && !headersTouched && (
            <Button
              size="small"
              variant="outlined"
              disabled={!canManage}
              onClick={() => {
                setHeadersTouched(true);
                setRows([]);
              }}
            >
              Clear saved headers
            </Button>
          )}
        </Box>
      </Box>
      <TextField
        size="small"
        label="Sampling ratio"
        type="number"
        inputProps={{ min: 0, max: 1, step: 0.1 }}
        value={samplingRatio}
        onChange={(e) => setSamplingRatio(e.target.value)}
        disabled={!canManage}
        error={Boolean(errors.samplingRatio)}
        helperText={errors.samplingRatio || "1 forwards every trace, 0 none"}
      />
      <FormControlLabel
        control={
          <Switch
            checked={enabled}
            onChange={(e) => setEnabled(e.target.checked)}
            disabled={!canManage}
          />
        }
        label="Enabled"
      />
      {saveError && (
        <Typography typography="s3" color="error.main">
          {saveError}
        </Typography>
      )}
      <Box sx={{ display: "flex", gap: 1, alignItems: "center" }}>
        <LoadingButton
          size="small"
          variant="contained"
          color="primary"
          loading={isSaving}
          disabled={!canManage}
          onClick={handleSave}
        >
          Save
        </LoadingButton>
        <LoadingButton
          size="small"
          variant="outlined"
          loading={isTesting}
          disabled={!canManage || !config?.endpoint_url}
          onClick={() => sendTest()}
        >
          Send test span
        </LoadingButton>
      </Box>
      {testMessage && (
        <Typography
          role="status"
          typography="s3"
          color={testResult?.ok ? "text.primary" : "error.main"}
        >
          {testMessage}
        </Typography>
      )}
    </Box>
  );
};

OtlpForwardingSettings.propTypes = {
  projectId: PropTypes.string,
};

export default OtlpForwardingSettings;
