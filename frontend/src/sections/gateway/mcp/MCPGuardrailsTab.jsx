/* eslint-disable react/prop-types */
import React, { useState, useEffect, useMemo, useRef } from "react";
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
import {
  isMCPFirewallConflict,
  useMCPFirewallPatch,
} from "./hooks/useMCPFirewallPatch";
import { getMCPServerId } from "./utils";
import { GATEWAY_MONO } from "../utils/fonts";
import { fieldRowSx } from "../components/frame/fieldRow";
import { AdminButton, AdminSwitch } from "../components/GatewayWriteControls";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import SectionTitle from "./components/SectionTitle";
import {
  applyMcpMergePatch,
  attachStageCheckToken,
  buildFirewallPatch,
  buildGuardrailsMergePatch,
  buildGuardrailsPayload,
  deriveStageState,
  extractOrgGuardrailChecks,
  hasGuardrailsChanged,
  parseFirewallV2Form,
  parseGuardrailsForm,
  removeStageCheckToken,
  resolveMaxBudgetBytes,
} from "./firewall/firewallSchema";
import FirewallSummaryStrip from "./firewall/FirewallSummaryStrip";
import ScanningSection from "./firewall/ScanningSection";
import PolicyRulesSection from "./firewall/PolicyRulesSection";
import FlowControlSection from "./firewall/FlowControlSection";
import ShapingWebhooksSection from "./firewall/ShapingWebhooksSection";

function computeGuardrailsDigest(mcp) {
  const g = mcp?.guardrails || {};
  return JSON.stringify({
    enabled: g.enabled ?? false,
    blocked_tools: g.blocked_tools ?? [],
    allowed_servers: g.allowed_servers ?? [],
    validate_inputs: g.validate_inputs ?? false,
    validate_outputs: g.validate_outputs ?? false,
    tool_rate_limits: g.tool_rate_limits ?? {},
  });
}

function computeFirewallV2Digest(mcp) {
  return JSON.stringify({
    scanning: mcp?.scanning ?? null,
    policy: mcp?.policy ?? null,
    flow_control: mcp?.flow_control ?? null,
    shaping: mcp?.shaping ?? null,
  });
}

const MCPGuardrailsTab = ({ config, mcpStatus, gatewayId, onReload }) => {
  const { canEdit } = useGatewayAdmin();
  const updateMutation = useUpdateMCPGuardrails();
  const firewallPatchMutation = useMCPFirewallPatch();

  const mcpConfig = useMemo(() => config?.mcp || {}, [config?.mcp]);

  // Baselines locked while dirty so background refetches never silently wipe
  // unsaved edits or advance expected_version past what the admin edited (P2-A).
  const [baselineGuardrailsMcp, setBaselineGuardrailsMcp] = useState(mcpConfig);
  const [baselineFirewallMcp, setBaselineFirewallMcp] = useState(mcpConfig);
  const [baselineVersion, setBaselineVersion] = useState(config?.version);
  const [remoteChanged, setRemoteChanged] = useState(false);
  const [policyReloadNonce, setPolicyReloadNonce] = useState(0);

  const [form, setForm] = useState(() => parseGuardrailsForm(mcpConfig));
  const [firewallForm, setFirewallForm] = useState(() =>
    parseFirewallV2Form(mcpConfig),
  );
  const [syncNotice, setSyncNotice] = useState("");
  const [legacyConflictSynced, setLegacyConflictSynced] = useState(false);
  const [newRateTool, setNewRateTool] = useState("");
  const [newRateLimit, setNewRateLimit] = useState("");
  const [pendingPolicyDraft, setPendingPolicyDraft] = useState(false);
  const [pendingShapingDraft, setPendingShapingDraft] = useState(false);
  const [invalidShaping, setInvalidShaping] = useState(false);

  const savedGuardrailsDigest = computeGuardrailsDigest(mcpConfig);
  const savedFirewallV2Digest = computeFirewallV2Digest(mcpConfig);

  const firewallPatch = useMemo(
    () => buildFirewallPatch(firewallForm, baselineFirewallMcp),
    [firewallForm, baselineFirewallMcp],
  );

  const guardrailsChanged = hasGuardrailsChanged(form, baselineGuardrailsMcp);
  const firewallChanged = Object.keys(firewallPatch).length > 0;
  const isDirty = guardrailsChanged || firewallChanged;

  const guardrailsDirtyRef = useRef(guardrailsChanged);
  const firewallDirtyRef = useRef(firewallChanged);
  const remoteChangedRef = useRef(remoteChanged);
  guardrailsDirtyRef.current = guardrailsChanged;
  firewallDirtyRef.current = firewallChanged;
  remoteChangedRef.current = remoteChanged;

  const latestMcpConfigRef = useRef(mcpConfig);
  const latestConfigVersionRef = useRef(config?.version);
  const latestGuardrailsDigestRef = useRef(savedGuardrailsDigest);
  const latestFirewallDigestRef = useRef(savedFirewallV2Digest);
  latestMcpConfigRef.current = mcpConfig;
  latestConfigVersionRef.current = config?.version;
  latestGuardrailsDigestRef.current = savedGuardrailsDigest;
  latestFirewallDigestRef.current = savedFirewallV2Digest;

  const prevGuardrailsDigestRef = useRef(savedGuardrailsDigest);
  const prevFirewallDigestRef = useRef(savedFirewallV2Digest);
  const forceSyncGuardrailsRef = useRef(false);
  const inFlightSaveRef = useRef(null);
  const lastSavedGuardrailsDigestRef = useRef(null);
  const lastSavedFirewallDigestRef = useRef(null);

  // Sync legacy guardrails slice only when clean (or after explicit legacy 409 reload);
  // preserve dirty edits on background remote change (P2-A) and ignore echoes of our own save.
  useEffect(() => {
    if (prevGuardrailsDigestRef.current === savedGuardrailsDigest) return;
    prevGuardrailsDigestRef.current = savedGuardrailsDigest;

    if (forceSyncGuardrailsRef.current) {
      forceSyncGuardrailsRef.current = false;
      setBaselineGuardrailsMcp(mcpConfig);
      setForm(parseGuardrailsForm(mcpConfig));
      setLegacyConflictSynced(true);
      if (!firewallDirtyRef.current) {
        setBaselineVersion(config?.version);
        setRemoteChanged(false);
      }
      return;
    }

    if (
      inFlightSaveRef.current?.guardrailsDigest === savedGuardrailsDigest ||
      lastSavedGuardrailsDigestRef.current === savedGuardrailsDigest
    ) {
      lastSavedGuardrailsDigestRef.current = null;
      if (!guardrailsDirtyRef.current) {
        setBaselineGuardrailsMcp(mcpConfig);
        setForm(parseGuardrailsForm(mcpConfig));
      }
      return;
    }

    if (guardrailsDirtyRef.current || remoteChangedRef.current) {
      setRemoteChanged(true);
      return;
    }

    setBaselineGuardrailsMcp(mcpConfig);
    setForm(parseGuardrailsForm(mcpConfig));
    if (!firewallDirtyRef.current) {
      setBaselineVersion(config?.version);
      setRemoteChanged(false);
    }
  }, [savedGuardrailsDigest, mcpConfig, config?.version]);

  // Sync firewall v2 slice only when clean; preserve dirty edits and original expected_version (P2-A)
  // while ignoring refetches caused by our own in-flight or just-completed save.
  useEffect(() => {
    if (prevFirewallDigestRef.current === savedFirewallV2Digest) return;
    prevFirewallDigestRef.current = savedFirewallV2Digest;

    if (
      inFlightSaveRef.current?.firewallDigest === savedFirewallV2Digest ||
      lastSavedFirewallDigestRef.current === savedFirewallV2Digest
    ) {
      lastSavedFirewallDigestRef.current = null;
      if (!firewallDirtyRef.current) {
        setBaselineFirewallMcp(mcpConfig);
        setFirewallForm(parseFirewallV2Form(mcpConfig));
      }
      return;
    }

    if (firewallDirtyRef.current || remoteChangedRef.current) {
      setRemoteChanged(true);
      return;
    }

    setBaselineFirewallMcp(mcpConfig);
    setFirewallForm(parseFirewallV2Form(mcpConfig));
    setPolicyReloadNonce((n) => n + 1);
    if (!guardrailsDirtyRef.current) {
      setBaselineVersion(config?.version);
      setRemoteChanged(false);
    }
  }, [savedFirewallV2Digest, mcpConfig, config?.version]);

  // Keep baselineVersion in sync when neither slice has unsaved edits.
  useEffect(() => {
    if (!guardrailsChanged && !firewallChanged && !remoteChanged) {
      setBaselineVersion(config?.version);
    }
  }, [config?.version, guardrailsChanged, firewallChanged, remoteChanged]);

  const configuredServers = useMemo(() => {
    const statusServers = mcpStatus?.servers || [];
    return statusServers.map((s) => getMCPServerId(s)).filter(Boolean);
  }, [mcpStatus]);

  const orgChecks = useMemo(
    () => extractOrgGuardrailChecks(config?.guardrails),
    [config?.guardrails],
  );
  const maxBudgetBytes = useMemo(
    () => resolveMaxBudgetBytes(config, mcpStatus),
    [config, mcpStatus],
  );

  const argAttachedChecks = useMemo(
    () => deriveStageState(firewallForm.scanning.argumentsTokens).attachedChecks,
    [firewallForm.scanning.argumentsTokens],
  );
  const resultAttachedChecks = useMemo(
    () => deriveStageState(firewallForm.scanning.resultsTokens).attachedChecks,
    [firewallForm.scanning.resultsTokens],
  );

  // P2-3: once a 409 conflict has synced and the admin starts redoing their edit,
  // clear the resolved conflict banner instead of flipping back to "Reload latest".
  const clearSyncedLegacyConflict = () => {
    if (legacyConflictSynced) {
      updateMutation.reset?.();
      setLegacyConflictSynced(false);
    }
  };

  const handleToggle = (field) => (e) => {
    setForm((prev) => ({ ...prev, [field]: e.target.checked }));
    clearSyncedLegacyConflict();
    setSyncNotice("");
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
    clearSyncedLegacyConflict();
    setSyncNotice("");
  };

  const handleRemoveRateLimit = (tool) => {
    setForm((prev) => {
      const updated = { ...prev.toolRateLimits };
      delete updated[tool];
      return { ...prev, toolRateLimits: updated };
    });
    clearSyncedLegacyConflict();
    setSyncNotice("");
  };

  const updateFirewallSection = (section, value) => {
    setFirewallForm((prev) => ({ ...prev, [section]: value }));
    setSyncNotice("");
  };

  const handleAttachOrgCheck = (checkName, stage) => {
    const wantsPre = stage === "pre" || stage === "both";
    const wantsPost = stage === "post" || stage === "both";
    updateFirewallSection("scanning", {
      ...firewallForm.scanning,
      configured: true,
      argumentsTokens: wantsPre
        ? attachStageCheckToken(firewallForm.scanning.argumentsTokens, checkName)
        : firewallForm.scanning.argumentsTokens,
      resultsTokens: wantsPost
        ? attachStageCheckToken(firewallForm.scanning.resultsTokens, checkName)
        : firewallForm.scanning.resultsTokens,
    });
  };

  const handleRemoveOrgCheck = (checkName) => {
    updateFirewallSection("scanning", {
      ...firewallForm.scanning,
      configured: true,
      argumentsTokens: removeStageCheckToken(
        firewallForm.scanning.argumentsTokens,
        checkName,
      ),
      resultsTokens: removeStageCheckToken(
        firewallForm.scanning.resultsTokens,
        checkName,
      ),
    });
  };

  const isSaving =
    updateMutation.isPending || firewallPatchMutation.isPending;
  const formDisabled = !canEdit || isSaving;
  const locked = !canEdit || !form.enabled || isSaving;
  // A limit typed but not added is not in the form yet: saving would drop it.
  const pendingLimit =
    !locked && Boolean(newRateTool.trim() || newRateLimit.trim());
  const hasPendingDraft =
    pendingLimit || pendingPolicyDraft || pendingShapingDraft;

  const handleSave = () => {
    if (!guardrailsChanged && !firewallChanged) return;

    // P1-6: clear any stale error/sync notice from a previous attempt.
    updateMutation.reset?.();
    firewallPatchMutation.reset?.();
    setSyncNotice("");
    setLegacyConflictSynced(false);

    // Preserve legacy update-mcp-guardrails path when only legacy guardrails changed.
    if (guardrailsChanged && !firewallChanged) {
      const guardrailConfig = buildGuardrailsPayload(form);
      // Legacy update-mcp-guardrails replaces mcp.guardrails wholesale (not RFC 7386 merge patch).
      const nextGuardrailsBaseline = {
        ...baselineGuardrailsMcp,
        guardrails: guardrailConfig,
      };
      const expectedGuardrailsDigest = computeGuardrailsDigest(
        nextGuardrailsBaseline,
      );
      inFlightSaveRef.current = {
        guardrailsDigest: expectedGuardrailsDigest,
        firewallDigest: null,
      };
      updateMutation.mutate(
        {
          gatewayId,
          config: guardrailConfig,
          base: baselineGuardrailsMcp.guardrails,
        },
        {
          onSuccess: () => {
            inFlightSaveRef.current = null;
            const refreshedAlready =
              latestGuardrailsDigestRef.current === expectedGuardrailsDigest;
            const committedGuardrails = refreshedAlready
              ? latestMcpConfigRef.current
              : nextGuardrailsBaseline;
            lastSavedGuardrailsDigestRef.current = refreshedAlready
              ? null
              : expectedGuardrailsDigest;
            prevGuardrailsDigestRef.current = latestGuardrailsDigestRef.current;
            setBaselineGuardrailsMcp(committedGuardrails);
            setRemoteChanged(false);
            enqueueSnackbar("MCP guardrails updated", { variant: "success" });
          },
          onError: (error) => {
            inFlightSaveRef.current = null;
            if (isMCPGuardrailsChanged(error)) {
              forceSyncGuardrailsRef.current = true;
              setLegacyConflictSynced(false);
              onReload?.();
            }
          },
        },
      );
      return;
    }

    // P1-1 + P1-2 + P2-A: single atomic update-config patch combining firewall
    // v2 sections (and legacy guardrails with RFC 7386 tombstones if also edited)
    // guarded by the original baselineVersion expected_version.
    const guardrailsMergePatch = guardrailsChanged
      ? buildGuardrailsMergePatch(form, baselineGuardrailsMcp.guardrails)
      : null;
    const atomicPatch = {
      ...firewallPatch,
      ...(guardrailsMergePatch ? { guardrails: guardrailsMergePatch } : {}),
    };
    const nextFirewallBaseline = applyMcpMergePatch(
      baselineFirewallMcp,
      atomicPatch,
    );
    const expectedFirewallDigest = computeFirewallV2Digest(nextFirewallBaseline);
    const nextGuardrailsBaseline = guardrailsMergePatch
      ? applyMcpMergePatch(baselineGuardrailsMcp, {
          guardrails: guardrailsMergePatch,
        })
      : null;
    const expectedGuardrailsDigest = nextGuardrailsBaseline
      ? computeGuardrailsDigest(nextGuardrailsBaseline)
      : null;

    inFlightSaveRef.current = {
      firewallDigest: expectedFirewallDigest,
      guardrailsDigest: expectedGuardrailsDigest,
    };

    firewallPatchMutation.mutate(
      {
        gatewayId,
        patch: atomicPatch,
        expectedVersion: baselineVersion,
      },
      {
        onSuccess: (result) => {
          inFlightSaveRef.current = null;

          const savedVersion = Number.isInteger(result?.version)
            ? result.version
            : Number.isInteger(result?.result?.version)
              ? result.result.version
              : null;
          const latestVersion = Number.isInteger(latestConfigVersionRef.current)
            ? latestConfigVersionRef.current
            : null;
          const hasNewerRemoteVersion =
            savedVersion !== null &&
            latestVersion !== null &&
            latestVersion > savedVersion;

          // Advance local baselines immediately even when react-query refetched
          // config while the save was still resolving (prevents stuck pre-save baselines).
          // If a newer remote version (> savedVersion) already arrived, keep our saved
          // baseline + savedVersion and leave the reload banner visible so a concurrent
          // admin edit is never silently overwritten without a 409 (R4 P2-2).
          const firewallRefreshed =
            !hasNewerRemoteVersion &&
            latestFirewallDigestRef.current === expectedFirewallDigest;
          const committedFirewall = firewallRefreshed
            ? latestMcpConfigRef.current
            : nextFirewallBaseline;
          lastSavedFirewallDigestRef.current =
            firewallRefreshed || hasNewerRemoteVersion
              ? null
              : expectedFirewallDigest;
          prevFirewallDigestRef.current = latestFirewallDigestRef.current;
          setBaselineFirewallMcp(committedFirewall);

          if (nextGuardrailsBaseline) {
            const guardrailsRefreshed =
              !hasNewerRemoteVersion &&
              latestGuardrailsDigestRef.current === expectedGuardrailsDigest;
            const committedGuardrails = guardrailsRefreshed
              ? latestMcpConfigRef.current
              : nextGuardrailsBaseline;
            lastSavedGuardrailsDigestRef.current =
              guardrailsRefreshed || hasNewerRemoteVersion
                ? null
                : expectedGuardrailsDigest;
            prevGuardrailsDigestRef.current = latestGuardrailsDigestRef.current;
            setBaselineGuardrailsMcp(committedGuardrails);
          }

          if (hasNewerRemoteVersion) {
            remoteChangedRef.current = true;
            setRemoteChanged(true);
            setBaselineVersion(savedVersion);
          } else {
            remoteChangedRef.current = false;
            setRemoteChanged(false);
            if (savedVersion !== null) {
              setBaselineVersion(savedVersion);
            } else if (latestVersion !== null) {
              setBaselineVersion(latestVersion);
            }
          }

          if (result?.gateway_synced === false) {
            const detail =
              result?.gateway_warning ||
              "the gateway did not confirm the update yet.";
            setSyncNotice(
              `Saved to organization config; gateway sync is pending: ${detail}`,
            );
            enqueueSnackbar("Saved to config; gateway sync pending", {
              variant: "warning",
            });
            return;
          }
          enqueueSnackbar("MCP guardrails updated", { variant: "success" });
        },
        onError: () => {
          inFlightSaveRef.current = null;
        },
      },
    );
  };

  const handleReloadLatest = () => {
    inFlightSaveRef.current = null;
    forceSyncGuardrailsRef.current = false;
    lastSavedGuardrailsDigestRef.current = null;
    lastSavedFirewallDigestRef.current = null;
    updateMutation.reset?.();
    firewallPatchMutation.reset?.();
    setSyncNotice("");
    setRemoteChanged(false);
    setLegacyConflictSynced(false);
    setBaselineGuardrailsMcp(mcpConfig);
    setBaselineFirewallMcp(mcpConfig);
    setBaselineVersion(config?.version);
    prevGuardrailsDigestRef.current = savedGuardrailsDigest;
    prevFirewallDigestRef.current = savedFirewallV2Digest;
    setForm(parseGuardrailsForm(mcpConfig));
    setFirewallForm(parseFirewallV2Form(mcpConfig));
    setPolicyReloadNonce((n) => n + 1);
    onReload?.();
  };

  const saveError = updateMutation.isError
    ? updateMutation.error
    : firewallPatchMutation.isError
      ? firewallPatchMutation.error
      : null;
  const legacyConflict = Boolean(saveError) && isMCPGuardrailsChanged(saveError);
  const firewallConflict =
    Boolean(saveError) && !legacyConflict && isMCPFirewallConflict(saveError);
  const showConflictReloadAction =
    firewallConflict || (legacyConflict && !legacyConflictSynced);

  return (
    <Box>
      {isDirty && (
        <Alert severity="warning" sx={{ mb: 2 }}>
          You have unsaved changes.
        </Alert>
      )}

      {remoteChanged && (
        <Alert
          severity="warning"
          sx={{ mb: 2 }}
          action={
            <Button color="inherit" size="small" onClick={handleReloadLatest}>
              Reload latest settings
            </Button>
          }
        >
          Settings changed remotely — reload latest settings to see the newest
          saved configuration.
        </Alert>
      )}

      {syncNotice && (
        <Alert severity="warning" sx={{ mb: 2 }}>
          {syncNotice}
        </Alert>
      )}

      {saveError && (
        <Alert
          severity="error"
          sx={{ mb: 2 }}
          action={
            showConflictReloadAction ? (
              <Button
                color="inherit"
                size="small"
                onClick={handleReloadLatest}
              >
                Reload latest settings
              </Button>
            ) : undefined
          }
        >
          {legacyConflict && legacyConflictSynced
            ? "Someone changed these settings after you opened them, so nothing was saved. The saved version is shown now: make your change again."
            : legacyConflict || firewallConflict
              ? "Someone changed these settings after you opened them, so nothing was saved. Reload the latest version and make your change again."
              : saveError?.cause
                ? saveError.message
                : saveError?.response?.data?.message ||
                  saveError?.response?.data?.detail ||
                  saveError?.message ||
                  "Failed to update guardrails"}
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
          orgChecks={orgChecks}
          disabled={formDisabled}
          onChange={(next) => updateFirewallSection("scanning", next)}
        />

        <PolicyRulesSection
          policy={firewallForm.policy}
          configuredServers={configuredServers}
          reloadNonce={policyReloadNonce}
          disabled={formDisabled}
          onChange={(next) => updateFirewallSection("policy", next)}
          onPendingChange={setPendingPolicyDraft}
        />

        <FlowControlSection
          flowControl={firewallForm.flowControl}
          disabled={formDisabled}
          onChange={(next) => updateFirewallSection("flowControl", next)}
        />

        <ShapingWebhooksSection
          shaping={firewallForm.shaping}
          argAttachedChecks={argAttachedChecks}
          resultAttachedChecks={resultAttachedChecks}
          orgChecks={orgChecks}
          maxBudgetBytes={maxBudgetBytes}
          disabled={formDisabled}
          onShapingChange={(next) => updateFirewallSection("shaping", next)}
          onAttachCheck={handleAttachOrgCheck}
          onRemoveCheck={handleRemoveOrgCheck}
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
                  disabled={formDisabled}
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
              clearSyncedLegacyConflict();
              setSyncNotice("");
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
              clearSyncedLegacyConflict();
              setSyncNotice("");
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
