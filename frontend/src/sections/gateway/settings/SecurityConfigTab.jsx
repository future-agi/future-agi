/* eslint-disable react/prop-types */
import React, { useEffect, useState } from "react";
import {
  Box,
  Stack,
  Typography,
  TextField,
  Switch,
  FormControlLabel,
  Paper,
  Divider,
  Alert,
  MenuItem,
  Chip,
  IconButton,
  Button,
  Link,
} from "@mui/material";
import { Icon } from "@iconify/react";
import { enqueueSnackbar } from "notistack";
import axiosInstance from "src/utils/axios";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import {
  DEFAULT_GATEWAY_LOG_STORAGE_OPTIONS,
  getBillingV2Endpoint,
  normalizeLogStorageMode,
} from "src/sections/settings/BillingV2/retentionConstants";
import { GATEWAY_MONO } from "../utils/fonts";
import { useConfirmRemoval } from "../hooks/useConfirmRemoval";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import { EnterpriseMark } from "src/components/capability-gate";
import {
  CONTACT_URL,
  UPGRADE_CTA,
} from "src/components/oss-upgrade-gate/constants";
import {
  CAPABILITY,
  useOptionalFeatureDenied,
} from "src/hooks/useCapabilities";

const CAPTURE_DISCLOSURE =
  "Full-content capture exports tool inputs and outputs to your organization's collector. It masks secret-named fields and recognized Bearer, sk-, AIza, AKIA/ASIA and JWT formats. Prefix-less Future AGI keys can remain in other text. Other sensitive content may still be exported. Off by default; only an organization Owner or Admin can enable it. Enabling and disabling are audited.";

const SecurityConfigTab = ({
  ipAcl = undefined,
  privacy = undefined,
  toolPolicy = undefined,
  onIpAclChange,
  onPrivacyChange,
  onToolPolicyChange,
  ipAclOff = null,
  // The storage mode the gateway config read reports: the one in force.
  effectiveLogStorageMode = undefined,
  onLogStorageSaved = undefined,
}) => {
  const [requestRemoval, confirmation] = useConfirmRemoval("Save and activate");
  const aclConfig = ipAcl || {};
  const privacyConfig = privacy || {};
  const { canEdit, disabledReason } = useGatewayAdmin();
  const toolConfig = toolPolicy || {};
  const dataMaskingDenied = useOptionalFeatureDenied(CAPABILITY.DATA_MASKING);

  // Gateway request log storage mode (reachable in Standalone and Cloud).
  // Empty until it is known: never a mode that may not be the one in force.
  const [logStorageMode, setLogStorageMode] = useState(
    effectiveLogStorageMode
      ? normalizeLogStorageMode(effectiveLogStorageMode)
      : "",
  );
  const [logStorageSaving, setLogStorageSaving] = useState(false);

  useEffect(() => {
    // The retention read knows only a mode the organization chose. It says Off
    // for one that never chose and still stores its logs by default.
    if (effectiveLogStorageMode) {
      setLogStorageMode(normalizeLogStorageMode(effectiveLogStorageMode));
      return undefined;
    }
    let active = true;
    const retentionUrl = getBillingV2Endpoint("retention");
    if (!retentionUrl) return undefined;
    axiosInstance
      .get(retentionUrl)
      .then((res) => {
        if (!active) return;
        const payload = res?.data?.result ?? res?.data ?? {};
        if (typeof payload.gateway_log_storage_mode === "string") {
          const mode = normalizeLogStorageMode(
            payload.gateway_log_storage_mode,
          );
          // Its Off may only mean that no mode was chosen: leave it unknown.
          if (mode !== "off") setLogStorageMode(mode);
        }
      })
      .catch(() => {
        // The mode stays unknown, and the control empty.
      });
    return () => {
      active = false;
    };
  }, [effectiveLogStorageMode]);

  const handleLogStorageModeChange = async (event) => {
    const nextMode = event.target.value;
    const prevMode = logStorageMode;
    const updateUrl = getBillingV2Endpoint("retentionUpdate");
    if (!updateUrl || !canEdit) return;
    setLogStorageMode(nextMode);
    setLogStorageSaving(true);
    try {
      await axiosInstance.post(updateUrl, {
        gateway_log_storage_mode: nextMode,
      });
      enqueueSnackbar("Gateway request log storage updated", {
        variant: "success",
      });
      onLogStorageSaved?.();
    } catch (error) {
      setLogStorageMode(prevMode);
      enqueueSnackbar(
        getSafeActionErrorMessage(
          error,
          "Failed to update gateway request log storage",
        ),
        { variant: "error" },
      );
    } finally {
      setLogStorageSaving(false);
    }
  };

  // IP ACL state
  const [newAllowIP, setNewAllowIP] = useState("");
  const [newDenyIP, setNewDenyIP] = useState("");

  // Privacy state
  const [newPatternName, setNewPatternName] = useState("");
  const [newPatternRegex, setNewPatternRegex] = useState("");

  // Tool policy state
  const [newAllowTool, setNewAllowTool] = useState("");
  const [newDenyTool, setNewDenyTool] = useState("");

  // IP ACL handlers
  const updateAcl = (key, value) =>
    onIpAclChange({ ...aclConfig, [key]: value });
  const allowList = aclConfig.allow || [];
  const denyList = aclConfig.deny || [];

  const addIP = (listKey, value, setter) => {
    if (!value.trim()) return;
    const current = aclConfig[listKey] || [];
    if (!current.includes(value.trim())) {
      updateAcl(listKey, [...current, value.trim()]);
    }
    setter("");
  };

  const removeIP = (listKey, idx) => {
    requestRemoval(`IP ${aclConfig[listKey]?.[idx]} from ${listKey}`, () => {
      const current = [...(aclConfig[listKey] || [])];
      current.splice(idx, 1);
      updateAcl(listKey, current);
    });
  };

  // Privacy handlers
  const updatePrivacy = (key, value) =>
    onPrivacyChange({ ...privacyConfig, [key]: value });
  const patterns =
    privacyConfig.redact_patterns || privacyConfig.redactPatterns || [];

  const addPattern = () => {
    if (!newPatternName.trim() || !newPatternRegex.trim()) return;
    const updated = [
      ...patterns,
      { name: newPatternName.trim(), pattern: newPatternRegex.trim() },
    ];
    updatePrivacy("redact_patterns", updated);
    setNewPatternName("");
    setNewPatternRegex("");
  };

  const removePattern = (idx) => {
    requestRemoval(
      `Redaction pattern ${patterns[idx]?.name || idx + 1}`,
      () => {
        const updated = [...patterns];
        updated.splice(idx, 1);
        updatePrivacy("redact_patterns", updated);
      },
    );
  };

  // Tool policy handlers
  const updateTool = (key, value) =>
    onToolPolicyChange({ ...toolConfig, [key]: value });
  const toolAllow = toolConfig.allow || [];
  const toolDeny = toolConfig.deny || [];

  const addTool = (listKey, value, setter) => {
    if (!value.trim()) return;
    const current = toolConfig[listKey] || [];
    if (!current.includes(value.trim())) {
      updateTool(listKey, [...current, value.trim()]);
    }
    setter("");
  };

  const removeTool = (listKey, idx) => {
    requestRemoval(`Tool ${toolConfig[listKey]?.[idx]} from ${listKey}`, () => {
      const current = [...(toolConfig[listKey] || [])];
      current.splice(idx, 1);
      updateTool(listKey, current);
    });
  };

  return (
    <Box>
      {confirmation}
      <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 2 }}>
        <Icon icon="solar:shield-keyhole-linear" width={22} />
        <Typography variant="h6">Security</Typography>
      </Stack>

      {/* ===== IP ACL ===== */}
      {/* Shown only where the gateway applies an organization's IP ACL;
          `ipAclOff` is its reason (or true) when it does not. A stored list
          is kept unchanged on save. */}
      {ipAclOff ? (
        <Typography
          typography="s2"
          color="text.secondary"
          sx={{ mb: 3 }}
          data-testid="ip-acl-off"
        >
          {typeof ipAclOff === "string"
            ? `IP access control is off on this gateway: ${ipAclOff}.`
            : "IP access control is off on this gateway."}
        </Typography>
      ) : (
        <Paper variant="outlined" sx={{ p: 2, mb: 3 }}>
          <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 1 }}>
            <Icon icon="solar:global-linear" width={18} />
            <Typography variant="subtitle1" fontWeight="600">
              IP Access Control
            </Typography>
          </Stack>

          <Alert severity="info" sx={{ mb: 2 }}>
            Restrict API access by client IP address. Deny list takes precedence
            over allow list. Supports CIDR notation (e.g. 10.0.0.0/8).
          </Alert>

          <FormControlLabel
            control={
              <Switch
                checked={aclConfig.enabled || false}
                onChange={(e) => updateAcl("enabled", e.target.checked)}
              />
            }
            label="Enable IP ACL"
            sx={{ mb: 2 }}
          />

          {aclConfig.enabled && (
            <Stack spacing={2}>
              <Typography variant="body2" fontWeight={500}>
                Allow list
              </Typography>
              <Typography variant="caption" color="text.secondary">
                Only IPs/CIDRs in this list are allowed. Leave empty to allow
                all.
              </Typography>
              <Stack direction="row" spacing={0.5} flexWrap="wrap">
                {allowList.map((ip, i) => (
                  <Chip
                    key={i}
                    label={ip}
                    size="small"
                    color="success"
                    variant="outlined"
                    onDelete={() => removeIP("allow", i)}
                  />
                ))}
              </Stack>
              <Stack direction="row" spacing={1}>
                <TextField
                  size="small"
                  placeholder="IP or CIDR"
                  value={newAllowIP}
                  onChange={(e) => setNewAllowIP(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      e.preventDefault();
                      addIP("allow", newAllowIP, setNewAllowIP);
                    }
                  }}
                  sx={{ width: 220 }}
                />
                <Button
                  size="small"
                  variant="outlined"
                  onClick={() => addIP("allow", newAllowIP, setNewAllowIP)}
                >
                  Add
                </Button>
              </Stack>

              <Divider />

              <Typography variant="body2" fontWeight={500}>
                Deny list
              </Typography>
              <Typography variant="caption" color="text.secondary">
                IPs/CIDRs in this list are always blocked, even if in the allow
                list.
              </Typography>
              <Stack direction="row" spacing={0.5} flexWrap="wrap">
                {denyList.map((ip, i) => (
                  <Chip
                    key={i}
                    label={ip}
                    size="small"
                    color="error"
                    variant="outlined"
                    onDelete={() => removeIP("deny", i)}
                  />
                ))}
              </Stack>
              <Stack direction="row" spacing={1}>
                <TextField
                  size="small"
                  placeholder="IP or CIDR"
                  value={newDenyIP}
                  onChange={(e) => setNewDenyIP(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      e.preventDefault();
                      addIP("deny", newDenyIP, setNewDenyIP);
                    }
                  }}
                  sx={{ width: 220 }}
                />
                <Button
                  size="small"
                  variant="outlined"
                  onClick={() => addIP("deny", newDenyIP, setNewDenyIP)}
                >
                  Add
                </Button>
              </Stack>
            </Stack>
          )}
        </Paper>
      )}

      {/* ===== GATEWAY REQUEST LOG STORAGE ===== */}
      <Paper
        variant="outlined"
        sx={{ p: 2, mb: 3 }}
        data-testid="gateway-log-storage-section"
      >
        <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 1 }}>
          <Icon icon="solar:database-linear" width={18} />
          <Typography variant="subtitle1" fontWeight="600">
            Gateway Request Log Storage
          </Typography>
        </Stack>
        <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
          Control whether gateway requests are stored for Logs, Sessions, and
          Analytics. Changes take effect immediately for new requests.
        </Typography>
        <TextField
          select
          size="small"
          label="Log storage mode"
          value={logStorageMode}
          onChange={handleLogStorageModeChange}
          disabled={!canEdit || logStorageSaving}
          inputProps={{ "data-testid": "gateway-log-storage-mode-select" }}
          sx={{ minWidth: 320 }}
        >
          {DEFAULT_GATEWAY_LOG_STORAGE_OPTIONS.map((option) => (
            <MenuItem key={option.key} value={option.key}>
              {option.key === "off"
                ? "Off: do not store request logs"
                : option.label}
            </MenuItem>
          ))}
        </TextField>
      </Paper>

      {/* ===== PRIVACY ===== */}
      <Paper variant="outlined" sx={{ p: 2, mb: 3 }}>
        <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 1 }}>
          <Icon icon="solar:eye-closed-linear" width={18} />
          <Typography variant="subtitle1" fontWeight="600">
            Privacy & PII Redaction
          </Typography>
          {dataMaskingDenied && <EnterpriseMark />}
        </Stack>

        <FormControlLabel
          control={
            <Switch
              checked={
                (privacyConfig.trace_content ?? privacyConfig.traceContent) ===
                true
              }
              disabled={!canEdit}
              inputProps={{
                "aria-describedby": "tool-span-capture-disclosure",
              }}
              onChange={(event) => {
                if (canEdit) {
                  const next = {
                    ...privacyConfig,
                    trace_content: event.target.checked,
                  };
                  delete next.traceContent;
                  onPrivacyChange(next);
                }
              }}
            />
          }
          label="Export full tool span content"
        />
        <Typography
          id="tool-span-capture-disclosure"
          variant="body2"
          color="text.secondary"
          sx={{ mb: 1 }}
        >
          {CAPTURE_DISCLOSURE}
        </Typography>
        <Typography
          variant="caption"
          color="text.secondary"
          sx={{ display: "block", mb: 2 }}
        >
          {disabledReason ||
            "Save to apply. Export also requires the operator's body-capture setting, full content mode and retention that permits bodies."}
        </Typography>

        {dataMaskingDenied ? (
          <Alert
            severity="info"
            sx={{ mb: 2 }}
            action={
              <Link
                color="inherit"
                href={CONTACT_URL}
                target="_blank"
                rel="noopener"
                underline="always"
                typography="s2"
                sx={{ display: "inline-flex", alignItems: "center", gap: 0.5 }}
              >
                {UPGRADE_CTA}
                <Icon icon="solar:arrow-right-up-linear" width={14} />
              </Link>
            }
          >
            Privacy &amp; PII redaction requires an Enterprise license. Upgrade
            to unlock data masking in AI Gateway logs.
          </Alert>
        ) : (
          <Alert severity="info" sx={{ mb: 2 }}>
            Control PII redaction in request/response logging. Define custom
            regex patterns to mask sensitive data.
          </Alert>
        )}

        <FormControlLabel
          control={
            <Switch
              checked={privacyConfig.enabled || false}
              disabled={dataMaskingDenied && !privacyConfig.enabled}
              onChange={(e) => updatePrivacy("enabled", e.target.checked)}
            />
          }
          label="Enable privacy mode"
          sx={{ mb: 2 }}
        />

        {privacyConfig.enabled && (
          <Stack spacing={2}>
            <TextField
              select
              size="small"
              label="Redaction mode"
              value={privacyConfig.mode || "patterns"}
              onChange={(e) => updatePrivacy("mode", e.target.value)}
              sx={{ width: 200 }}
            >
              <MenuItem value="full">Full (redact all PII)</MenuItem>
              <MenuItem value="patterns">Patterns (custom regex only)</MenuItem>
              <MenuItem value="none">None (logging only)</MenuItem>
            </TextField>

            <Typography variant="body2" fontWeight={400}>
              Redact patterns
            </Typography>

            {patterns.length === 0 && (
              <Typography variant="body2" color="text.secondary">
                No custom patterns. Add regex patterns to mask specific data.
              </Typography>
            )}

            {patterns.map((p, idx) => (
              <Stack key={idx} direction="row" spacing={1} alignItems="center">
                <Chip
                  label={p.name}
                  size="small"
                  color="secondary"
                  variant="outlined"
                />
                <Typography variant="caption" sx={{ fontFamily: GATEWAY_MONO }}>
                  {p.pattern}
                </Typography>
                <IconButton
                  sx={{ color: "status.danger.fg" }}
                  size="small"
                  aria-label={`Remove PII pattern ${p.name || idx + 1}`}
                  onClick={() => removePattern(idx)}
                >
                  <Icon icon="solar:trash-bin-trash-linear" width={14} />
                </IconButton>
              </Stack>
            ))}

            <Stack direction="row" spacing={1}>
              <TextField
                size="small"
                placeholder="Pattern name"
                value={newPatternName}
                onChange={(e) => setNewPatternName(e.target.value)}
                sx={{ width: 150 }}
              />
              <TextField
                size="small"
                placeholder="Regex pattern"
                value={newPatternRegex}
                onChange={(e) => setNewPatternRegex(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    addPattern();
                  }
                }}
                sx={{ width: 250 }}
              />
              <Button size="small" variant="outlined" onClick={addPattern}>
                Add
              </Button>
            </Stack>
          </Stack>
        )}

        <Box sx={{ mt: 2 }}>
          <TextField
            size="small"
            type="number"
            label="Request log retention (days)"
            value={
              privacyConfig.retention?.request_log_days ??
              privacyConfig.retention?.requestLogDays ??
              ""
            }
            disabled={!canEdit}
            inputProps={{ min: 1, max: 36500 }}
            InputLabelProps={{ shrink: true }}
            helperText="Keep forever by default; must cover your longest budget period."
            onChange={(event) => {
              if (!canEdit) return;
              const raw = event.target.value;
              const nextRetention = { ...(privacyConfig.retention || {}) };
              delete nextRetention.requestLogDays;
              if (raw === "") {
                nextRetention.request_log_days = null;
              } else {
                const parsed = Number(raw);
                if (!Number.isFinite(parsed)) return;
                nextRetention.request_log_days = parsed;
              }
              onPrivacyChange({
                ...privacyConfig,
                retention: nextRetention,
              });
            }}
            sx={{ width: 260 }}
          />
        </Box>
      </Paper>

      {/* ===== TOOL POLICY ===== */}
      <Paper variant="outlined" sx={{ p: 2 }}>
        <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 1 }}>
          <Icon icon="solar:toolbox-linear" width={18} />
          <Typography variant="subtitle1" fontWeight="600">
            Tool / Function calling Policy
          </Typography>
        </Stack>

        <Alert severity="info" sx={{ mb: 2 }}>
          Control which tools/functions can be used in requests. Strip or reject
          requests with unauthorized tools.
        </Alert>

        <FormControlLabel
          control={
            <Switch
              checked={toolConfig.enabled || false}
              onChange={(e) => updateTool("enabled", e.target.checked)}
            />
          }
          label="Enable tool policy"
          sx={{ mb: 2 }}
        />

        {toolConfig.enabled && (
          <Stack spacing={2}>
            <Stack direction="row" spacing={2}>
              <TextField
                select
                size="small"
                label="Default action"
                value={
                  toolConfig.default_action ||
                  toolConfig.defaultAction ||
                  "strip"
                }
                onChange={(e) => updateTool("default_action", e.target.value)}
                sx={{ width: 160 }}
              >
                <MenuItem value="strip">Strip (remove tools)</MenuItem>
                <MenuItem value="reject">Reject (return error)</MenuItem>
              </TextField>
              <TextField
                size="small"
                type="number"
                label="Max tools per request"
                value={
                  toolConfig.max_tools_per_request ??
                  toolConfig.maxToolsPerRequest ??
                  ""
                }
                onChange={(e) =>
                  updateTool(
                    "max_tools_per_request",
                    Number(e.target.value) || 0,
                  )
                }
                helperText="0 = unlimited"
                sx={{ width: 180 }}
              />
            </Stack>

            <Typography variant="body2" fontWeight={500}>
              Allowed tools
            </Typography>
            <Stack direction="row" spacing={0.5} flexWrap="wrap">
              {toolAllow.map((t, i) => (
                <Chip
                  key={i}
                  label={t}
                  size="small"
                  color="success"
                  variant="outlined"
                  onDelete={() => removeTool("allow", i)}
                />
              ))}
            </Stack>
            <Stack direction="row" spacing={1}>
              <TextField
                size="small"
                placeholder="Tool/function name"
                value={newAllowTool}
                onChange={(e) => setNewAllowTool(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    addTool("allow", newAllowTool, setNewAllowTool);
                  }
                }}
                sx={{ width: 250 }}
              />
              <Button
                size="small"
                variant="outlined"
                onClick={() => addTool("allow", newAllowTool, setNewAllowTool)}
              >
                Add
              </Button>
            </Stack>

            <Divider />

            <Typography variant="body2" fontWeight={500}>
              Denied tools
            </Typography>
            <Stack direction="row" spacing={0.5} flexWrap="wrap">
              {toolDeny.map((t, i) => (
                <Chip
                  key={i}
                  label={t}
                  size="small"
                  color="error"
                  variant="outlined"
                  onDelete={() => removeTool("deny", i)}
                />
              ))}
            </Stack>
            <Stack direction="row" spacing={1}>
              <TextField
                size="small"
                placeholder="Tool/function name"
                value={newDenyTool}
                onChange={(e) => setNewDenyTool(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    addTool("deny", newDenyTool, setNewDenyTool);
                  }
                }}
                sx={{ width: 250 }}
              />
              <Button
                size="small"
                variant="outlined"
                onClick={() => addTool("deny", newDenyTool, setNewDenyTool)}
              >
                Add
              </Button>
            </Stack>
          </Stack>
        )}
      </Paper>
    </Box>
  );
};

export default SecurityConfigTab;
