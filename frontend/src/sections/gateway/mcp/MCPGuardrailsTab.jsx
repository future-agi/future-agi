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
import { useMCPFirewallPatch } from "./hooks/useMCPFirewallPatch";
import { getMCPServerId } from "./utils";
import { GATEWAY_MONO } from "../utils/fonts";
import { fieldRowSx } from "../components/frame/fieldRow";
import { AdminButton, AdminSwitch } from "../components/GatewayWriteControls";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import SectionTitle from "./components/SectionTitle";
import {
  buildFirewallPatch,
  buildGuardrailsPayload,
  hasGuardrailsChanged,
  parseFirewallV2Form,
  parseGuardrailsForm,
} from "./firewall/firewallSchema";
import FirewallSummaryStrip from "./firewall/FirewallSummaryStrip";
import ScanningSection from "./firewall/ScanningSection";
import PolicyRulesSection from "./firewall/PolicyRulesSection";
import FlowControlSection from "./firewall/FlowControlSection";
import ShapingWebhooksSection from "./firewall/ShapingWebhooksSection";

const MCPGuardrailsTab = ({ config, mcpStatus, gatewayId, onReload }) => {
  const { canEdit } = useGatewayAdmin();
  const updateMutation = useUpdateMCPGuardrails();
  const firewallPatchMutation = useMCPFirewallPatch();

  const mcpConfig = useMemo(() => config?.mcp || {}, [config?.mcp]);
  const guardrailsConfig = mcpConfig.guardrails || {};

  const [form, setForm] = useState(() => parseGuardrailsForm(mcpConfig));
  const [firewallForm, setFirewallForm] = useState(() =>
    parseFirewallV2Form(mcpConfig),
  );
  const [hasUnsavedEdits, setHasUnsavedEdits] = useState(false);
  const [newRateTool, setNewRateTool] = useState("");
  const [newRateLimit, setNewRateLimit] = useState("");
  const [pendingPolicyDraft, setPendingPolicyDraft] = useState(false);
  const [pendingShapingDraft, setPendingShapingDraft] = useState(false);
  const [invalidShaping, setInvalidShaping] = useState(false);

  // Compare full serialized contents so same-length updates from the server
  // refresh the form cleanly while the tab stays mounted.
  const savedGuardrailsKey = JSON.stringify({
    enabled: guardrailsConfig.enabled ?? false,
    blocked_tools: guardrailsConfig.blocked_tools ?? [],
    allowed_servers: guardrailsConfig.allowed_servers ?? [],
    validate_inputs: guardrailsConfig.validate_inputs ?? false,
    validate_outputs: guardrailsConfig.validate_outputs ?? false,
    tool_rate_limits: guardrailsConfig.tool_rate_limits ?? {},
  });
  const savedFirewallV2Key = JSON.stringify({
    scanning: mcpConfig.scanning ?? null,
    policy: mcpConfig.policy ?? null,
    flow_control: mcpConfig.flow_control ?? null,
    shaping: mcpConfig.shaping ?? null,
  });

  useEffect(() => {
    setForm(parseGuardrailsForm(mcpConfig));
    setFirewallForm(parseFirewallV2Form(mcpConfig));
    setHasUnsavedEdits(false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [savedGuardrailsKey, savedFirewallV2Key]);

  const configuredServers = useMemo(() => {
    const statusServers = mcpStatus?.servers || [];
    return statusServers.map((s) => getMCPServerId(s)).filter(Boolean);
  }, [mcpStatus]);

  const handleToggle = (field) => (e) => {
    setForm((prev) => ({ ...prev, [field]: e.target.checked }));
    setHasUnsavedEdits(true);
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
    setHasUnsavedEdits(true);
  };

  const handleRemoveRateLimit = (tool) => {
    setForm((prev) => {
      const updated = { ...prev.toolRateLimits };
      delete updated[tool];
      return { ...prev, toolRateLimits: updated };
    });
    setHasUnsavedEdits(true);
  };

  const updateFirewallSection = (section, value) => {
    setFirewallForm((prev) => ({ ...prev, [section]: value }));
    setHasUnsavedEdits(true);
  };

  const guardrailsChanged = useMemo(
    () => hasGuardrailsChanged(form, mcpConfig),
    [form, mcpConfig],
  );
  const firewallPatch = useMemo(
    () => buildFirewallPatch(firewallForm, mcpConfig),
    [firewallForm, mcpConfig],
  );
  const firewallChanged = Object.keys(firewallPatch).length > 0;
  const isDirty = hasUnsavedEdits && (guardrailsChanged || firewallChanged);

  const locked = !canEdit || !form.enabled;
  // A limit typed but not added is not in the form yet: saving would drop it.
  const pendingLimit =
    !locked && Boolean(newRateTool.trim() || newRateLimit.trim());
  const hasPendingDraft =
    pendingLimit || pendingPolicyDraft || pendingShapingDraft;
  const isSaving =
    updateMutation.isPending || firewallPatchMutation.isPending;

  const handleSave = () => {
    if (!guardrailsChanged && !firewallChanged) return;

    const onAllSaved = () => {
      enqueueSnackbar("MCP guardrails updated", { variant: "success" });
      setHasUnsavedEdits(false);
    };

    const saveFirewallV2 = () => {
      firewallPatchMutation.mutate(
        { gatewayId, patch: firewallPatch },
        { onSuccess: onAllSaved },
      );
    };

    if (!guardrailsChanged) {
      saveFirewallV2();
      return;
    }

    const guardrailConfig = buildGuardrailsPayload(form);
    // The form follows the stored settings (the effect above), so what is stored
    // now is what this edit was made on: the server refuses it if that changed.
    updateMutation.mutate(
      { gatewayId, config: guardrailConfig, base: mcpConfig.guardrails },
      {
        onSuccess: () => {
          if (firewallChanged) {
            saveFirewallV2();
            return;
          }
          onAllSaved();
        },
        // The alert above the form gives the reason.
        onError: (error) => {
          if (isMCPGuardrailsChanged(error)) onReload?.();
        },
      },
    );
  };

  const saveError = updateMutation.isError
    ? updateMutation.error
    : firewallPatchMutation.isError
      ? firewallPatchMutation.error
      : null;

  return (
    <Box>
      {isDirty && (
        <Alert severity="warning" sx={{ mb: 2 }}>
          You have unsaved changes.
        </Alert>
      )}

      {saveError && (
        <Alert severity="error" sx={{ mb: 2 }}>
          {isMCPGuardrailsChanged(saveError)
            ? "Someone changed these settings after you opened them, so nothing was saved. The saved version is shown now: make your change again."
            : saveError?.message || "Failed to update guardrails"}
        </Alert>
      )}

      <Alert
        severity="info"
        sx={{ mb: 2 }}
        data-testid="mcp-guardrails-enforcement-notice"
      >
        These settings are saved to your organization config. Firewall scanning,
        policy rules, taint flow control, tool blocking, and server allow-lists
        are enforced by the MCP gateway.
      </Alert>

      <FirewallSummaryStrip firewall={firewallForm} />

      <Stack spacing={3}>
        <ScanningSection
          scanning={firewallForm.scanning}
          disabled={!canEdit}
          onChange={(next) => updateFirewallSection("scanning", next)}
        />

        <PolicyRulesSection
          policy={firewallForm.policy}
          configuredServers={configuredServers}
          disabled={!canEdit}
          onChange={(next) => updateFirewallSection("policy", next)}
          onPendingChange={setPendingPolicyDraft}
        />

        <FlowControlSection
          flowControl={firewallForm.flowControl}
          disabled={!canEdit}
          onChange={(next) => updateFirewallSection("flowControl", next)}
        />

        <ShapingWebhooksSection
          shaping={firewallForm.shaping}
          webhooks={firewallForm.scanning.webhooks}
          disabled={!canEdit}
          onShapingChange={(next) => updateFirewallSection("shaping", next)}
          onWebhooksChange={(webhooks) =>
            updateFirewallSection("scanning", {
              ...firewallForm.scanning,
              webhooks,
            })
          }
          onValidationChange={setInvalidShaping}
          onPendingChange={setPendingShapingDraft}
        />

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
              setHasUnsavedEdits(true);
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
              setHasUnsavedEdits(true);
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
          disabled={!isDirty || hasPendingDraft || invalidShaping || isSaving}
        >
          {isSaving ? "Saving…" : "Save guardrails"}
        </AdminButton>
      </Box>
    </Box>
  );
};

export default MCPGuardrailsTab;
