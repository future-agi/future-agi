/* eslint-disable react/prop-types */
import React, { useState, useEffect, useMemo } from "react";
import {
  Alert,
  Autocomplete,
  Box,
  Button,
  Chip,
  FormControlLabel,
  IconButton,
  Stack,
  Switch,
  TextField,
  Typography,
} from "@mui/material";
import Section from "src/components/section";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import { useUpdateMCPGuardrails } from "./hooks/useMCPConfig";
import { getMCPServerId } from "./utils";
import { GATEWAY_MONO } from "../utils/fonts";
import GatewayAdminOnly from "../components/GatewayAdminOnly";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";

const MCPGuardrailsTab = ({ config, mcpStatus, gatewayId }) => {
  const updateMutation = useUpdateMCPGuardrails();
  // The server takes this save from an organization Owner or Admin only.
  // Everybody else reads the stored settings.
  const { canEdit } = useGatewayAdmin();

  const mcpConfig = config?.mcp || {};
  const guardrailsConfig = mcpConfig.guardrails || {};

  const [form, setForm] = useState({
    enabled: false,
    blockedTools: [],
    allowedServers: [],
    validateInputs: false,
    validateOutputs: false,
    toolRateLimits: {},
  });
  const [isDirty, setIsDirty] = useState(false);
  const [newRateTool, setNewRateTool] = useState("");
  const [newRateLimit, setNewRateLimit] = useState("");

  // Compare list contents, not lengths: the tab stays mounted while hidden, so a
  // same-length list change from the server must still refresh the form.
  const savedBlockedToolsKey = JSON.stringify(
    guardrailsConfig.blocked_tools ?? [],
  );
  const savedAllowedServersKey = JSON.stringify(
    guardrailsConfig.allowed_servers ?? [],
  );

  useEffect(() => {
    setForm({
      enabled: guardrailsConfig.enabled || false,
      blockedTools: guardrailsConfig.blocked_tools || [],
      allowedServers: guardrailsConfig.allowed_servers || [],
      validateInputs: guardrailsConfig.validate_inputs || false,
      validateOutputs: guardrailsConfig.validate_outputs || false,
      toolRateLimits: guardrailsConfig.tool_rate_limits || {},
    });
    setIsDirty(false);
  }, [
    guardrailsConfig.enabled,
    savedBlockedToolsKey,
    savedAllowedServersKey,
    guardrailsConfig.validate_inputs,
    guardrailsConfig.validate_outputs,
    JSON.stringify(guardrailsConfig.tool_rate_limits),
  ]);

  const configuredServers = useMemo(() => {
    const statusServers = mcpStatus?.servers || [];
    return statusServers.map((s) => getMCPServerId(s)).filter(Boolean);
  }, [mcpStatus]);

  const handleToggle = (field) => (e) => {
    setForm((prev) => ({ ...prev, [field]: e.target.checked }));
    setIsDirty(true);
  };

  const handleAddRateLimit = () => {
    if (!newRateTool.trim() || !newRateLimit.trim()) return;
    const limit = parseInt(newRateLimit, 10);
    if (isNaN(limit) || limit <= 0) {
      enqueueSnackbar("Rate limit must be a positive number", {
        variant: "warning",
      });
      return;
    }
    setForm((prev) => ({
      ...prev,
      toolRateLimits: { ...prev.toolRateLimits, [newRateTool.trim()]: limit },
    }));
    setNewRateTool("");
    setNewRateLimit("");
    setIsDirty(true);
  };

  const handleRemoveRateLimit = (tool) => {
    setForm((prev) => {
      const updated = { ...prev.toolRateLimits };
      delete updated[tool];
      return { ...prev, toolRateLimits: updated };
    });
    setIsDirty(true);
  };

  const handleSave = () => {
    const guardrailConfig = {
      enabled: form.enabled,
      blocked_tools: form.blockedTools,
      allowed_servers: form.allowedServers,
      validate_inputs: form.validateInputs,
      validate_outputs: form.validateOutputs,
      tool_rate_limits: form.toolRateLimits,
    };

    updateMutation.mutate(
      { gatewayId, config: guardrailConfig },
      {
        onSuccess: () => {
          enqueueSnackbar("MCP guardrails updated", { variant: "success" });
          setIsDirty(false);
        },
        onError: () => {
          enqueueSnackbar("Failed to update guardrails", { variant: "error" });
        },
      },
    );
  };

  return (
    <Box>
      {isDirty && (
        <Alert
          severity="warning"
          sx={{ mb: 2 }}
          action={
            <Button
              size="small"
              variant="contained"
              color="primary"
              onClick={handleSave}
              disabled={updateMutation.isPending}
            >
              {updateMutation.isPending ? "Saving..." : "Save Changes"}
            </Button>
          }
        >
          You have unsaved changes.
        </Alert>
      )}

      {updateMutation.isError && (
        <Alert severity="error" sx={{ mb: 2 }}>
          {updateMutation.error?.message || "Failed to update guardrails"}
        </Alert>
      )}

      <Alert
        severity="info"
        sx={{ mb: 2 }}
        data-testid="mcp-guardrails-enforcement-notice"
      >
        Organization MCP guardrail settings are recorded in your organization
        configuration. Runtime MCP tool blocking and server allow-lists are
        enforced by operator gateway policy and API-key scopes.
      </Alert>

      <Stack spacing={3}>
        <Section variant="panel">
          <Typography variant="subtitle1" fontWeight={600} gutterBottom>
            General Settings
          </Typography>
          <Stack spacing={1}>
            <FormControlLabel
              control={
                <Switch
                  checked={form.enabled}
                  onChange={handleToggle("enabled")}
                  disabled={!canEdit}
                />
              }
              label="Enable MCP Guardrails"
            />
            <FormControlLabel
              control={
                <Switch
                  checked={form.validateInputs}
                  onChange={handleToggle("validateInputs")}
                  disabled={!canEdit || !form.enabled}
                />
              }
              label="Validate tool inputs (check for injection patterns)"
            />
            <FormControlLabel
              control={
                <Switch
                  checked={form.validateOutputs}
                  onChange={handleToggle("validateOutputs")}
                  disabled={!canEdit || !form.enabled}
                />
              }
              label="Validate tool outputs"
            />
          </Stack>
        </Section>

        <Section variant="panel">
          <Typography variant="subtitle1" fontWeight={600} gutterBottom>
            Blocked Tools
          </Typography>
          <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
            Tools in this list will be blocked from execution. Use the
            namespaced format (e.g., &quot;server_toolname&quot;).
          </Typography>
          <Autocomplete
            multiple
            freeSolo
            options={[]}
            value={form.blockedTools}
            onChange={(_, newValue) => {
              setForm((prev) => ({ ...prev, blockedTools: newValue }));
              setIsDirty(true);
            }}
            disabled={!canEdit || !form.enabled}
            renderTags={(value, getTagProps) =>
              value.map((option, index) => (
                <Chip
                  label={option}
                  size="small"
                  color="error"
                  variant="outlined"
                  {...getTagProps({ index })}
                  key={option}
                />
              ))
            }
            renderInput={(params) => (
              <TextField
                {...params}
                size="small"
                placeholder="Type a tool name and press Enter..."
              />
            )}
          />
        </Section>

        <Section variant="panel">
          <Typography variant="subtitle1" fontWeight={600} gutterBottom>
            Allowed Servers
          </Typography>
          <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
            If set, only tools from these servers will be accessible. Leave
            empty to allow all connected servers.
          </Typography>
          <Autocomplete
            multiple
            freeSolo
            options={configuredServers}
            value={form.allowedServers}
            onChange={(_, newValue) => {
              setForm((prev) => ({ ...prev, allowedServers: newValue }));
              setIsDirty(true);
            }}
            disabled={!canEdit || !form.enabled}
            renderTags={(value, getTagProps) =>
              value.map((option, index) => (
                <Chip
                  label={option}
                  size="small"
                  color="primary"
                  variant="outlined"
                  {...getTagProps({ index })}
                  key={option}
                />
              ))
            }
            renderInput={(params) => (
              <TextField
                {...params}
                size="small"
                placeholder="Type or select a configured server ID"
              />
            )}
          />
        </Section>

        <Section variant="panel">
          <Typography variant="subtitle1" fontWeight={600} gutterBottom>
            Per-Tool Rate Limits
          </Typography>
          <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
            Limit how many times a specific tool can be called per minute.
          </Typography>

          {Object.keys(form.toolRateLimits).length > 0 && (
            <Stack spacing={1} sx={{ mb: 2 }}>
              {Object.entries(form.toolRateLimits).map(([tool, limit]) => (
                <Stack
                  key={tool}
                  direction="row"
                  alignItems="center"
                  spacing={1}
                  sx={{
                    px: 1.5,
                    py: 0.75,
                    borderRadius: 1,
                    bgcolor: "action.hover",
                  }}
                >
                  <Typography
                    variant="body2"
                    fontWeight={600}
                    sx={{ fontFamily: GATEWAY_MONO, fontSize: 11, flex: 1 }}
                  >
                    {tool}
                  </Typography>
                  <Chip
                    label={`${limit}/min`}
                    size="small"
                    color="info"
                    variant="outlined"
                  />
                  <IconButton
                    size="small"
                    onClick={() => handleRemoveRateLimit(tool)}
                    disabled={!canEdit || !form.enabled}
                  >
                    <Iconify icon="solar:close-linear" width={14} />
                  </IconButton>
                </Stack>
              ))}
            </Stack>
          )}

          <Stack direction="row" spacing={1} alignItems="flex-start">
            <TextField
              size="small"
              label="Tool Name"
              value={newRateTool}
              onChange={(e) => setNewRateTool(e.target.value)}
              disabled={!canEdit || !form.enabled}
              placeholder="server_toolname"
              sx={{ flex: 2 }}
            />
            <TextField
              size="small"
              label="Max/min"
              value={newRateLimit}
              onChange={(e) => setNewRateLimit(e.target.value)}
              disabled={!canEdit || !form.enabled}
              placeholder="10"
              type="number"
              sx={{ flex: 1 }}
            />
            <Button
              variant="outlined"
              size="small"
              onClick={handleAddRateLimit}
              disabled={
                !form.enabled || !newRateTool.trim() || !newRateLimit.trim()
              }
              sx={{ mt: 0.5 }}
            >
              Add
            </Button>
          </Stack>
        </Section>
      </Stack>

      {!isDirty && (
        <Box sx={{ mt: 3, display: "flex", justifyContent: "flex-end" }}>
          <GatewayAdminOnly allowed={canEdit}>
            <Button
              variant="contained"
              color="primary"
              startIcon={<Iconify icon="solar:diskette-linear" width={18} />}
              onClick={handleSave}
              disabled={!canEdit || updateMutation.isPending}
            >
              {updateMutation.isPending ? "Saving..." : "Save Guardrails"}
            </Button>
          </GatewayAdminOnly>
        </Box>
      )}
    </Box>
  );
};

export default MCPGuardrailsTab;
