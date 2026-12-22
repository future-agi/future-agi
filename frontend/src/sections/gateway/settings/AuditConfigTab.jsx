/* eslint-disable react/prop-types */
import React, { useState } from "react";
import {
  Box,
  Stack,
  Typography,
  TextField,
  Switch,
  FormControlLabel,
  Checkbox,
  FormControl,
  FormGroup,
  FormLabel,
  Alert,
  MenuItem,
  Chip,
  IconButton,
  Button,
} from "@mui/material";
import { Icon } from "@iconify/react";
import { fieldRowSx } from "../components/frame/fieldRow";
import { EnterpriseMark } from "src/components/capability-gate";
import {
  CONTACT_URL,
  UPGRADE_CTA,
} from "src/components/oss-upgrade-gate/constants";
import {
  CAPABILITY,
  useOptionalFeatureDenied,
} from "src/hooks/useCapabilities";

const SEVERITIES = [
  { value: "info", label: "Info" },
  { value: "warn", label: "Warn" },
  { value: "error", label: "Error" },
  { value: "critical", label: "Critical" },
];

const CATEGORIES = ["request", "guardrail", "budget", "auth", "config"];

const SINK_TYPES = [
  { value: "stdout", label: "Stdout" },
  { value: "file", label: "File" },
  { value: "webhook", label: "Webhook" },
];

const AuditConfigTab = ({ audit, onChange }) => {
  const config = audit || {};
  const categories = config.categories || [];
  const sinks = config.sinks || [];
  const auditLogsDenied = useOptionalFeatureDenied(CAPABILITY.AUDIT_LOGS);

  const [newHeaderKey, setNewHeaderKey] = useState("");
  const [newHeaderValue, setNewHeaderValue] = useState("");

  const update = (key, value) => {
    onChange({ ...config, [key]: value });
  };

  // Category handlers
  const handleToggleCategory = (cat) => {
    const updated = categories.includes(cat)
      ? categories.filter((c) => c !== cat)
      : [...categories, cat];
    update("categories", updated);
  };

  // Sink handlers
  const handleAddSink = () => {
    update("sinks", [...sinks, { type: "stdout" }]);
  };

  const handleSinkChange = (idx, field, value) => {
    const updated = [...sinks];
    updated[idx] = { ...updated[idx], [field]: value };
    update("sinks", updated);
  };

  const handleRemoveSink = (idx) => {
    const updated = [...sinks];
    updated.splice(idx, 1);
    update("sinks", updated);
  };

  const handleAddHeader = (sinkIdx) => {
    if (!newHeaderKey.trim()) return;
    const sink = sinks[sinkIdx];
    const headers = {
      ...(sink.headers || {}),
      [newHeaderKey.trim()]: newHeaderValue,
    };
    handleSinkChange(sinkIdx, "headers", headers);
    setNewHeaderKey("");
    setNewHeaderValue("");
  };

  const handleRemoveHeader = (sinkIdx, key) => {
    const sink = sinks[sinkIdx];
    const headers = { ...(sink.headers || {}) };
    delete headers[key];
    handleSinkChange(sinkIdx, "headers", headers);
  };

  return (
    <Box>
      <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 1 }}>
        <Typography variant="m3" component="h3">
          Audit logging
        </Typography>
        {auditLogsDenied && <EnterpriseMark />}
      </Stack>

      {auditLogsDenied ? (
        <Alert
          severity="info"
          sx={{ mb: 2 }}
          action={
            <Button
              size="small"
              variant="outlined"
              href={CONTACT_URL}
              target="_blank"
              rel="noopener noreferrer"
            >
              {UPGRADE_CTA}
            </Button>
          }
        >
          Audit log export sinks require Future AGI Enterprise.
        </Alert>
      ) : (
        <Typography
          variant="s1"
          color="text.secondary"
          component="p"
          sx={{ mb: 2 }}
        >
          Choose which events are logged, the minimum severity and where audit
          logs are sent.
        </Typography>
      )}

      <FormControlLabel
        control={
          <Switch
            checked={config.enabled || false}
            disabled={auditLogsDenied}
            onChange={(e) => update("enabled", e.target.checked)}
          />
        }
        label="Enable per-org audit logging"
        sx={{ mb: 2 }}
      />

      {config.enabled && (
        <Stack spacing={3}>
          {/* ===== MIN SEVERITY ===== */}
          <TextField
            select
            size="small"
            label="Minimum severity"
            value={config.min_severity || config.minSeverity || "info"}
            onChange={(e) => update("min_severity", e.target.value)}
            // Width on the box, so the helper runs its full length.
            sx={{ "& .MuiInputBase-root": { width: 200 } }}
            helperText="Only log events at or above this severity"
          >
            {SEVERITIES.map((s) => (
              <MenuItem key={s.value} value={s.value}>
                {s.label}
              </MenuItem>
            ))}
          </TextField>

          {/* ===== CATEGORIES ===== */}
          <FormControl component="fieldset" variant="standard">
            <FormLabel component="legend">
              <Typography variant="label_md" color="text.primary">
                Event categories
              </Typography>
            </FormLabel>
            <Typography variant="s3" color="text.secondary" component="p">
              Leave all unselected to log every category.
            </Typography>
            <FormGroup row>
              {CATEGORIES.map((cat) => (
                <FormControlLabel
                  key={cat}
                  control={
                    <Checkbox
                      size="small"
                      checked={categories.includes(cat)}
                      onChange={() => handleToggleCategory(cat)}
                    />
                  }
                  label={<Typography variant="s1">{cat}</Typography>}
                />
              ))}
            </FormGroup>
          </FormControl>

          {/* ===== SINKS ===== */}
          <Box>
            <Stack
              direction="row"
              justifyContent="space-between"
              alignItems="center"
              sx={{ mb: 1 }}
            >
              <Typography variant="m3" component="h4">
                Audit sinks
              </Typography>
              <Button
                size="small"
                variant="outlined"
                onClick={handleAddSink}
                startIcon={<Icon icon="solar:add-linear" width={14} />}
              >
                Add sink
              </Button>
            </Stack>

            {sinks.length === 0 && (
              <Typography variant="s1" color="text.secondary">
                No sinks configured. Add sinks to define where audit logs are
                sent.
              </Typography>
            )}

            {sinks.map((sink, idx) => (
              <Box
                key={idx}
                sx={{ py: 1.5, borderTop: "1px solid", borderColor: "divider" }}
              >
                <Stack spacing={1.5}>
                  <Stack
                    direction="row"
                    spacing={1.5}
                    alignItems="center"
                    flexWrap="wrap"
                    sx={fieldRowSx}
                  >
                    <TextField
                      select
                      size="small"
                      label="Type"
                      value={sink.type || "stdout"}
                      onChange={(e) =>
                        handleSinkChange(idx, "type", e.target.value)
                      }
                      sx={{ width: 140 }}
                    >
                      {SINK_TYPES.map((st) => (
                        <MenuItem key={st.value} value={st.value}>
                          {st.label}
                        </MenuItem>
                      ))}
                    </TextField>

                    {sink.type === "file" && (
                      <TextField
                        size="small"
                        label="File path"
                        value={sink.path || ""}
                        onChange={(e) =>
                          handleSinkChange(idx, "path", e.target.value)
                        }
                        sx={{ flex: 1, minWidth: 250 }}
                        placeholder="/var/log/audit.jsonl"
                      />
                    )}

                    {sink.type === "webhook" && (
                      <TextField
                        size="small"
                        label="Webhook URL"
                        value={sink.url || ""}
                        onChange={(e) =>
                          handleSinkChange(idx, "url", e.target.value)
                        }
                        sx={{ flex: 1, minWidth: 250 }}
                        placeholder="https://..."
                      />
                    )}

                    <IconButton
                      size="small"
                      aria-label={`Remove sink ${idx + 1}`}
                      onClick={() => handleRemoveSink(idx)}
                    >
                      <Icon icon="solar:trash-bin-trash-linear" width={16} />
                    </IconButton>
                  </Stack>

                  {/* Webhook headers */}
                  {sink.type === "webhook" && (
                    <Box sx={{ pl: 2 }}>
                      <Typography
                        variant="label_md"
                        color="text.primary"
                        sx={{ mb: 0.5, display: "block" }}
                      >
                        Headers
                      </Typography>
                      {Object.entries(sink.headers || {}).map(([key, val]) => (
                        <Stack
                          key={key}
                          direction="row"
                          spacing={1}
                          alignItems="center"
                          sx={{ mb: 0.5 }}
                        >
                          <Chip
                            label={`${key}: ${val}`}
                            size="small"
                            variant="outlined"
                            onDelete={() => handleRemoveHeader(idx, key)}
                          />
                        </Stack>
                      ))}
                      <Stack
                        direction="row"
                        spacing={1}
                        alignItems="center"
                        sx={{ ...fieldRowSx, mt: 0.5 }}
                      >
                        <TextField
                          size="small"
                          label="Header name"
                          value={newHeaderKey}
                          onChange={(e) => setNewHeaderKey(e.target.value)}
                          sx={{ width: 150 }}
                        />
                        <TextField
                          size="small"
                          label="Header value"
                          value={newHeaderValue}
                          onChange={(e) => setNewHeaderValue(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.key === "Enter") {
                              e.preventDefault();
                              handleAddHeader(idx);
                            }
                          }}
                          sx={{ width: 200 }}
                        />
                        <Button
                          size="small"
                          variant="outlined"
                          onClick={() => handleAddHeader(idx)}
                        >
                          Add
                        </Button>
                      </Stack>
                    </Box>
                  )}
                </Stack>
              </Box>
            ))}
          </Box>
        </Stack>
      )}
    </Box>
  );
};

export default AuditConfigTab;
