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
  TextField,
  Typography,
} from "@mui/material";
import Section from "src/components/section";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import {
  isMCPGuardrailsChanged,
  useUpdateMCPGuardrails,
} from "./hooks/useMCPConfig";
import { getMCPServerId } from "./utils";
import { GATEWAY_MONO } from "../utils/fonts";
import { fieldRowSx } from "../components/frame/fieldRow";
import { AdminButton, AdminSwitch } from "../components/GatewayWriteControls";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import SectionTitle from "./components/SectionTitle";

const MCPGuardrailsTab = ({ config, mcpStatus, gatewayId, onReload }) => {
  const { canEdit } = useGatewayAdmin();
  const updateMutation = useUpdateMCPGuardrails();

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

  const locked = !canEdit || !form.enabled;
  // A limit typed but not added is not in the form yet: saving would drop it.
  const pendingLimit =
    !locked && Boolean(newRateTool.trim() || newRateLimit.trim());

  const handleSave = () => {
    const guardrailConfig = {
      enabled: form.enabled,
      blocked_tools: form.blockedTools,
      allowed_servers: form.allowedServers,
      validate_inputs: form.validateInputs,
      validate_outputs: form.validateOutputs,
      tool_rate_limits: form.toolRateLimits,
    };

    // The form follows the stored settings (the effect above), so what is stored
    // now is what this edit was made on: the server refuses it if that changed.
    updateMutation.mutate(
      { gatewayId, config: guardrailConfig, base: mcpConfig.guardrails },
      {
        onSuccess: () => {
          enqueueSnackbar("MCP guardrails updated", { variant: "success" });
          setIsDirty(false);
        },
        // The alert above the form gives the reason.
        onError: (error) => {
          if (isMCPGuardrailsChanged(error)) onReload?.();
        },
      },
    );
  };

  return (
    <Box>
      {isDirty && (
        <Alert severity="warning" sx={{ mb: 2 }}>
          You have unsaved changes.
        </Alert>
      )}

      {updateMutation.isError && (
        <Alert severity="error" sx={{ mb: 2 }}>
          {isMCPGuardrailsChanged(updateMutation.error)
            ? "Someone changed these settings after you opened them, so nothing was saved. The saved version is shown now: make your change again."
            : updateMutation.error?.message || "Failed to update guardrails"}
        </Alert>
      )}

      <Alert
        severity="info"
        sx={{ mb: 2 }}
        data-testid="mcp-guardrails-enforcement-notice"
      >
        These settings are saved to your organization config. Tool blocking and
        server allow-lists are enforced by gateway policy and key scopes.
      </Alert>

      <Stack spacing={3}>
        <Section variant="panel">
          <Box sx={{ mb: 1 }}>
            <SectionTitle title="General settings" />
          </Box>
          <Stack spacing={1}>
            <FormControlLabel
              control={
                <AdminSwitch
                  checked={form.enabled}
                  onChange={handleToggle("enabled")}
                />
              }
              label="Enable MCP guardrails"
            />
            <FormControlLabel
              control={
                <AdminSwitch
                  checked={form.validateInputs}
                  onChange={handleToggle("validateInputs")}
                  disabled={locked}
                />
              }
              label="Validate tool inputs (check for injection patterns)"
            />
            <FormControlLabel
              control={
                <AdminSwitch
                  checked={form.validateOutputs}
                  onChange={handleToggle("validateOutputs")}
                  disabled={locked}
                />
              }
              label="Validate tool outputs"
            />
          </Stack>
        </Section>

        <Section variant="panel">
          <Box sx={{ mb: 1 }}>
            <SectionTitle title="Blocked tools" />
          </Box>
          <Typography typography="s2" color="text.secondary" sx={{ mb: 2 }}>
            Tools listed here are blocked. Use the namespaced format, like
            &quot;server__toolname&quot;.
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
            disabled={locked}
            renderTags={(value, getTagProps) =>
              value.map((option, index) => (
                <Chip
                  label={option}
                  size="small"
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
                label="Blocked tools"
                placeholder="Type a tool name and press Enter…"
              />
            )}
          />
        </Section>

        <Section variant="panel">
          <Box sx={{ mb: 1 }}>
            <SectionTitle title="Allowed servers" />
          </Box>
          <Typography typography="s2" color="text.secondary" sx={{ mb: 2 }}>
            If set, only tools from these servers will be accessible. Leave
            empty to allow all connected servers.
          </Typography>
          <Autocomplete
            multiple
            freeSolo
            disableCloseOnSelect
            options={configuredServers}
            value={form.allowedServers}
            onChange={(_, newValue) => {
              setForm((prev) => ({ ...prev, allowedServers: newValue }));
              setIsDirty(true);
            }}
            disabled={locked}
            renderTags={(value, getTagProps) =>
              value.map((option, index) => (
                <Chip
                  label={option}
                  size="small"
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
                label="Allowed servers"
                placeholder="Type or select a configured server ID"
              />
            )}
          />
        </Section>

        <Section variant="panel">
          <Box sx={{ mb: 1 }}>
            <SectionTitle title="Per-tool rate limits" />
          </Box>
          <Typography typography="s2" color="text.secondary" sx={{ mb: 2 }}>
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
                    typography="s1"
                    sx={{ fontFamily: GATEWAY_MONO, flex: 1 }}
                  >
                    {tool}
                  </Typography>
                  <Chip
                    label={`${limit}/min`}
                    size="small"
                    variant="outlined"
                  />
                  <IconButton
                    size="small"
                    aria-label={`Remove rate limit for ${tool}`}
                    onClick={() => handleRemoveRateLimit(tool)}
                    disabled={locked}
                  >
                    <Iconify icon="solar:close-linear" width={14} />
                  </IconButton>
                </Stack>
              ))}
            </Stack>
          )}

          <Stack
            direction="row"
            spacing={1}
            alignItems="center"
            sx={fieldRowSx}
          >
            <TextField
              size="small"
              label="Tool name"
              value={newRateTool}
              onChange={(e) => setNewRateTool(e.target.value)}
              disabled={locked}
              placeholder="server__toolname"
              sx={{ flex: 2 }}
            />
            <TextField
              size="small"
              label="Max/min"
              value={newRateLimit}
              onChange={(e) => setNewRateLimit(e.target.value)}
              disabled={locked}
              placeholder="10"
              type="number"
              sx={{ flex: 1 }}
            />
            <Button
              variant="outlined"
              size="small"
              onClick={handleAddRateLimit}
              disabled={locked || !newRateTool.trim() || !newRateLimit.trim()}
            >
              Add
            </Button>
          </Stack>
          {pendingLimit && (
            <Typography
              typography="s2"
              color="text.secondary"
              sx={{ mt: 1 }}
              role="status"
            >
              Add this limit, or clear it, before saving.
            </Typography>
          )}
        </Section>
      </Stack>

      <Box sx={{ mt: 3, display: "flex", justifyContent: "flex-end" }}>
        <AdminButton
          variant="contained"
          color="primary"
          startIcon={<Iconify icon="solar:diskette-linear" width={18} />}
          onClick={handleSave}
          disabled={!isDirty || pendingLimit || updateMutation.isPending}
        >
          {updateMutation.isPending ? "Saving…" : "Save guardrails"}
        </AdminButton>
      </Box>
    </Box>
  );
};

export default MCPGuardrailsTab;
