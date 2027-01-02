import React, { useState, useEffect, useCallback } from "react";
import PropTypes from "prop-types";
import Autocomplete from "@mui/material/Autocomplete";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Checkbox from "@mui/material/Checkbox";
import Chip from "@mui/material/Chip";
import Divider from "@mui/material/Divider";
import FormControlLabel from "@mui/material/FormControlLabel";
import IconButton from "@mui/material/IconButton";
import MenuItem from "@mui/material/MenuItem";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import Section from "src/components/section";
import Iconify from "src/components/iconify";

import { GATEWAY_MONO } from "../../utils/fonts";
import { GatewayStatusChip } from "../../components/frame";
import { AdminSwitch } from "../../components/GatewayWriteControls";
import SectionTitle from "../components/SectionTitle";
import {
  POLICY_ENVS,
  validatePolicyComboDraft,
  validatePolicyRuleDraft,
  validatePolicyWhenExpr,
} from "./firewallSchema";

const RISK_TIERS = [
  {
    key: "read_only",
    label: "Read-only tools",
    hint: "Tools declaring readOnlyHint: true",
  },
  {
    key: "undeclared",
    label: "Write and undeclared tools",
    hint: "Standard write actions or tools without risk annotations",
  },
  {
    key: "destructive",
    label: "Destructive tools",
    hint: "Tools declaring destructiveHint: true",
  },
  {
    key: "destructive_prod",
    label: "Destructive tools in production",
    hint: "Destructive calls running in prod environments",
  },
];

const ACTION_TONES = {
  allow: "healthy",
  approve: "warning",
  deny: "error",
};

const ACTION_LABELS = {
  allow: "Allow",
  approve: "Approve",
  deny: "Deny",
};

const EMPTY_RULE_DRAFT = {
  id: "",
  toolsText: "",
  servers: [],
  env: [],
  when: "",
  action: "approve",
  reason: "",
  shadow: false,
  extraMatch: undefined,
};

const EMPTY_COMBO_DRAFT = {
  id: "",
  first: "",
  second: "",
  action: "deny",
};

function parseToolGlobs(text) {
  return String(text || "")
    .split(/[,\n]/)
    .map((item) => item.trim())
    .filter(Boolean);
}

function mergePendingChip(list, pendingText) {
  const trimmed = String(pendingText || "").trim();
  if (!trimmed) return list;
  return list.includes(trimmed) ? list : [...list, trimmed];
}

export default function PolicyRulesSection({
  policy,
  configuredServers,
  reloadNonce = 0,
  disabled,
  onChange,
  onPendingChange,
}) {
  const [ruleDraft, setRuleDraft] = useState(EMPTY_RULE_DRAFT);
  // P2-H: track edited rule by stable rule ID rather than array index.
  const [editingRuleId, setEditingRuleId] = useState(null);
  const [serverInputValue, setServerInputValue] = useState("");
  const [ruleError, setRuleError] = useState("");
  const [comboDraft, setComboDraft] = useState(EMPTY_COMBO_DRAFT);
  const [comboError, setComboError] = useState("");

  const isEditing = editingRuleId !== null;
  const liveWhenError = validatePolicyWhenExpr(ruleDraft.when);

  const resetRuleEditor = useCallback(() => {
    setRuleDraft(EMPTY_RULE_DRAFT);
    setEditingRuleId(null);
    setServerInputValue("");
    setRuleError("");
  }, []);

  // P2-H: close the rule editor automatically on remote reload or if the rule disappears.
  useEffect(() => {
    if (reloadNonce > 0) {
      resetRuleEditor();
    }
  }, [reloadNonce, resetRuleEditor]);

  useEffect(() => {
    if (
      editingRuleId !== null &&
      !policy.rules.some((rule) => rule.id === editingRuleId)
    ) {
      resetRuleEditor();
    }
  }, [editingRuleId, policy.rules, resetRuleEditor]);

  const hasPendingRule = Boolean(
    !disabled &&
      (isEditing ||
        ruleDraft.id.trim() ||
        ruleDraft.toolsText.trim() ||
        ruleDraft.when.trim() ||
        ruleDraft.reason.trim() ||
        ruleDraft.servers.length > 0 ||
        serverInputValue.trim() ||
        ruleDraft.env.length > 0),
  );
  const hasPendingCombo = Boolean(
    !disabled &&
      (comboDraft.id.trim() ||
        comboDraft.first.trim() ||
        comboDraft.second.trim()),
  );

  useEffect(() => {
    onPendingChange?.(hasPendingRule || hasPendingCombo);
  }, [hasPendingRule, hasPendingCombo, onPendingChange]);

  const updateTier = (tierKey, value) => {
    onChange({
      ...policy,
      defaultTierEnabled: true,
      defaultTier: {
        ...policy.defaultTier,
        [tierKey]: value,
      },
    });
  };

  // P2-1: commit any unsubmitted text in Servers input on blur or submit.
  const commitServerInput = () => {
    const trimmed = serverInputValue.trim();
    if (!trimmed) return;
    setRuleDraft((prev) => ({
      ...prev,
      servers: mergePendingChip(prev.servers, trimmed),
    }));
    setServerInputValue("");
  };

  const handleSubmitRule = () => {
    const tools = parseToolGlobs(ruleDraft.toolsText);
    const mergedServers = mergePendingChip(ruleDraft.servers, serverInputValue);
    const nextRule = {
      id: ruleDraft.id.trim(),
      tools,
      servers: mergedServers,
      env: ruleDraft.env,
      when: ruleDraft.when.trim(),
      action: ruleDraft.action,
      reason: ruleDraft.reason.trim(),
      shadow: Boolean(ruleDraft.shadow),
      ...(ruleDraft.extraMatch ? { extraMatch: ruleDraft.extraMatch } : {}),
    };
    const otherIds = policy.rules
      .filter((r) => r.id !== editingRuleId)
      .map((r) => r.id);
    const error = validatePolicyRuleDraft(nextRule, otherIds);
    if (error) {
      setRuleError(error);
      return;
    }

    const nextRules = isEditing
      ? policy.rules.map((r) => (r.id === editingRuleId ? nextRule : r))
      : [...policy.rules, nextRule];
    onChange({
      ...policy,
      rules: nextRules,
    });
    resetRuleEditor();
  };

  const handleEditRule = (rule) => {
    if (!rule) return;
    setRuleDraft({
      id: rule.id,
      toolsText: rule.tools.join(", "),
      servers: rule.servers || [],
      env: rule.env || [],
      when: rule.when || "",
      action: rule.action,
      reason: rule.reason || "",
      shadow: Boolean(rule.shadow),
      extraMatch: rule.extraMatch,
    });
    setEditingRuleId(rule.id);
    setServerInputValue("");
    setRuleError("");
  };

  // P2-2: reorder rules (first match wins).
  const handleMoveRule = (index, delta) => {
    const target = index + delta;
    if (target < 0 || target >= policy.rules.length) return;
    const next = [...policy.rules];
    const [moved] = next.splice(index, 1);
    next.splice(target, 0, moved);
    onChange({ ...policy, rules: next });
  };

  const handleRemoveRule = (id) => {
    onChange({
      ...policy,
      rules: policy.rules.filter((rule) => rule.id !== id),
    });
  };

  const handleToggleRuleShadow = (id, checked) => {
    onChange({
      ...policy,
      rules: policy.rules.map((rule) =>
        rule.id === id ? { ...rule, shadow: checked } : rule,
      ),
    });
  };

  const handleAddCombo = () => {
    const nextCombo = {
      id: comboDraft.id.trim(),
      first: comboDraft.first.trim(),
      second: comboDraft.second.trim(),
      within: "run",
      action: comboDraft.action,
    };
    const error = validatePolicyComboDraft(
      nextCombo,
      policy.combos.map((c) => c.id),
    );
    if (error) {
      setComboError(error);
      return;
    }
    onChange({
      ...policy,
      combos: [...policy.combos, nextCombo],
    });
    setComboDraft(EMPTY_COMBO_DRAFT);
    setComboError("");
  };

  const handleRemoveCombo = (id) => {
    onChange({
      ...policy,
      combos: policy.combos.filter((combo) => combo.id !== id),
    });
  };

  const toggleDraftEnv = (envName, checked) => {
    setRuleDraft((prev) => ({
      ...prev,
      env: checked
        ? [...prev.env, envName]
        : prev.env.filter((item) => item !== envName),
    }));
  };

  return (
    <Section variant="panel">
      <Box sx={{ mb: 1 }}>
        <SectionTitle title="Policy rules and risk tiers" />
      </Box>
      <Typography typography="s2" color="text.secondary" sx={{ mb: 2 }}>
        Set fallback actions by tool risk tier, author ordered tool-glob rules
        with argument predicates, and block dangerous two-tool sequences within
        a run.
      </Typography>

      <Stack
        direction={{ xs: "column", sm: "row" }}
        alignItems={{ xs: "flex-start", sm: "center" }}
        justifyContent="space-between"
        spacing={1}
        sx={{ mb: 1 }}
      >
        <Box>
          <Typography
            typography="s1"
            color="text.primary"
            fontWeight="fontWeightMedium"
          >
            Default risk tiers
          </Typography>
          <Typography typography="s2" color="text.secondary">
            {policy.defaultTierEnabled
              ? "Applied whenever no policy rule or combo matches a tool call."
              : "Not enforced — enable to apply fallback risk tiers when no rule matches."}
          </Typography>
        </Box>
        <Stack direction="row" spacing={1.5} alignItems="center">
          <GatewayStatusChip
            tone={policy.defaultTierEnabled ? "healthy" : "neutral"}
            label={policy.defaultTierEnabled ? "Enforced" : "Not enforced"}
          />
          <FormControlLabel
            control={
              <AdminSwitch
                checked={Boolean(policy.defaultTierEnabled)}
                onChange={(e) =>
                  onChange({
                    ...policy,
                    defaultTierEnabled: e.target.checked,
                  })
                }
                disabled={disabled}
              />
            }
            label="Enable default risk tiers"
            sx={{ mr: 0 }}
          />
        </Stack>
      </Stack>

      <Stack
        spacing={1}
        sx={{
          mb: 3,
          p: 1.5,
          borderRadius: 1,
          border: "1px solid",
          borderColor: "divider",
        }}
      >
        {RISK_TIERS.map((tier) => (
          <Stack
            key={tier.key}
            direction={{ xs: "column", sm: "row" }}
            alignItems={{ xs: "stretch", sm: "center" }}
            justifyContent="space-between"
            spacing={1}
            sx={{ py: 0.5 }}
          >
            <Box>
              <Typography typography="s1" color="text.primary">
                {tier.label}
              </Typography>
              <Typography typography="s2" color="text.secondary">
                {tier.hint}
              </Typography>
            </Box>
            <TextField
              select
              size="small"
              label={tier.label}
              value={policy.defaultTier[tier.key]}
              onChange={(e) => updateTier(tier.key, e.target.value)}
              disabled={disabled || !policy.defaultTierEnabled}
              sx={{ minWidth: 160 }}
            >
              <MenuItem value="allow">Allow</MenuItem>
              <MenuItem value="approve">Require approval</MenuItem>
              <MenuItem value="deny">Deny</MenuItem>
            </TextField>
          </Stack>
        ))}
      </Stack>

      <Divider sx={{ my: 2.5 }} />

      <Typography
        typography="s1"
        color="text.primary"
        fontWeight="fontWeightMedium"
        sx={{ mb: 1 }}
      >
        Policy rules
      </Typography>
      <Typography typography="s2" color="text.secondary" sx={{ mb: 2 }}>
        Evaluated top to bottom — first matching rule wins before falling back
        to risk tiers. Add an optional argument condition in{" "}
        <Box component="span" sx={{ fontFamily: GATEWAY_MONO }}>
          when
        </Box>
        .
      </Typography>

      {policy.rules.length > 0 && (
        <Stack spacing={1} sx={{ mb: 2 }}>
          {policy.rules.map((rule, index) => (
            <Stack
              key={rule.id}
              direction={{ xs: "column", md: "row" }}
              alignItems={{ xs: "flex-start", md: "center" }}
              justifyContent="space-between"
              spacing={1}
              sx={{
                px: 1.5,
                py: 1,
                borderRadius: 1,
                bgcolor: "action.hover",
              }}
              data-testid={`policy-rule-row-${rule.id}`}
            >
              <Box sx={{ flex: 1, minWidth: 0 }}>
                <Stack
                  direction="row"
                  spacing={1}
                  alignItems="center"
                  flexWrap="wrap"
                  useFlexGap
                >
                  <Typography typography="s1" sx={{ fontFamily: GATEWAY_MONO }}>
                    {rule.id}
                  </Typography>
                  <GatewayStatusChip
                    tone={ACTION_TONES[rule.action] || "neutral"}
                    label={ACTION_LABELS[rule.action] || rule.action}
                  />
                  {rule.shadow && (
                    <Chip label="Shadow" size="small" variant="outlined" />
                  )}
                  {rule.tools.map((glob) => (
                    <Chip
                      key={glob}
                      label={glob}
                      size="small"
                      variant="outlined"
                      sx={{ fontFamily: GATEWAY_MONO }}
                    />
                  ))}
                  {rule.servers.map((srv) => (
                    <Chip
                      key={srv}
                      label={`server:${srv}`}
                      size="small"
                      variant="outlined"
                    />
                  ))}
                  {rule.env.map((envName) => (
                    <Chip
                      key={envName}
                      label={`env:${envName}`}
                      size="small"
                      variant="outlined"
                    />
                  ))}
                </Stack>
                {rule.when && (
                  <Typography
                    typography="s2"
                    color="text.secondary"
                    sx={{ fontFamily: GATEWAY_MONO, mt: 0.5 }}
                  >
                    when: {rule.when}
                  </Typography>
                )}
                {rule.reason && (
                  <Typography
                    typography="s2"
                    color="text.secondary"
                    sx={{ mt: 0.25 }}
                  >
                    {rule.reason}
                  </Typography>
                )}
              </Box>
              <Stack direction="row" spacing={0.5} alignItems="center">
                <FormControlLabel
                  control={
                    <AdminSwitch
                      size="small"
                      checked={Boolean(rule.shadow)}
                      onChange={(e) =>
                        handleToggleRuleShadow(rule.id, e.target.checked)
                      }
                      disabled={disabled}
                    />
                  }
                  label="Shadow"
                  sx={{ mr: 0.5 }}
                />
                <IconButton
                  size="small"
                  aria-label={`Move policy rule ${rule.id} up`}
                  onClick={() => handleMoveRule(index, -1)}
                  disabled={disabled || index === 0}
                >
                  <Iconify icon="solar:alt-arrow-up-linear" width={14} />
                </IconButton>
                <IconButton
                  size="small"
                  aria-label={`Move policy rule ${rule.id} down`}
                  onClick={() => handleMoveRule(index, 1)}
                  disabled={disabled || index === policy.rules.length - 1}
                >
                  <Iconify icon="solar:alt-arrow-down-linear" width={14} />
                </IconButton>
                <IconButton
                  size="small"
                  aria-label={`Edit policy rule ${rule.id}`}
                  onClick={() => handleEditRule(rule)}
                  disabled={disabled}
                >
                  <Iconify icon="solar:pen-linear" width={14} />
                </IconButton>
                <IconButton
                  size="small"
                  aria-label={`Remove policy rule ${rule.id}`}
                  onClick={() => handleRemoveRule(rule.id)}
                  disabled={disabled}
                >
                  <Iconify icon="solar:close-linear" width={14} />
                </IconButton>
              </Stack>
            </Stack>
          ))}
        </Stack>
      )}

      <Box
        sx={{
          p: 1.5,
          borderRadius: 1,
          border: "1px dashed",
          borderColor: "divider",
          mb: 3,
        }}
      >
        <Stack spacing={1.5}>
          <Stack direction={{ xs: "column", sm: "row" }} spacing={1}>
            <TextField
              size="small"
              label="Rule ID"
              placeholder="block-external-email"
              value={ruleDraft.id}
              onChange={(e) => {
                setRuleDraft((prev) => ({ ...prev, id: e.target.value }));
                setRuleError("");
              }}
              disabled={disabled}
              sx={{ flex: 1 }}
            />
            <TextField
              size="small"
              label="Tool globs"
              placeholder="gmail__send_*, github__delete_*"
              value={ruleDraft.toolsText}
              onChange={(e) => {
                setRuleDraft((prev) => ({
                  ...prev,
                  toolsText: e.target.value,
                }));
                setRuleError("");
              }}
              disabled={disabled}
              sx={{ flex: 2 }}
            />
            <TextField
              select
              size="small"
              label="Rule action"
              value={ruleDraft.action}
              onChange={(e) =>
                setRuleDraft((prev) => ({ ...prev, action: e.target.value }))
              }
              disabled={disabled}
              sx={{ minWidth: 150 }}
            >
              <MenuItem value="allow">Allow</MenuItem>
              <MenuItem value="approve">Require approval</MenuItem>
              <MenuItem value="deny">Deny</MenuItem>
            </TextField>
          </Stack>

          <Stack direction={{ xs: "column", sm: "row" }} spacing={1}>
            <TextField
              size="small"
              label="When condition (optional)"
              placeholder='!args.to.endsWith("@acme.com")'
              value={ruleDraft.when}
              onChange={(e) => {
                setRuleDraft((prev) => ({ ...prev, when: e.target.value }));
                setRuleError("");
              }}
              disabled={disabled}
              error={Boolean(liveWhenError)}
              helperText={
                liveWhenError ||
                "Variables: args.<field>, tool, server, agent, step, env"
              }
              inputProps={{ style: { fontFamily: GATEWAY_MONO } }}
              sx={{ flex: 1 }}
            />
            <TextField
              size="small"
              label="Rule reason"
              placeholder="Require approval for external recipients"
              value={ruleDraft.reason}
              onChange={(e) =>
                setRuleDraft((prev) => ({ ...prev, reason: e.target.value }))
              }
              disabled={disabled}
              sx={{ flex: 1 }}
            />
          </Stack>

          <Stack
            direction={{ xs: "column", md: "row" }}
            spacing={1.5}
            alignItems={{ xs: "stretch", md: "center" }}
          >
            <Autocomplete
              multiple
              freeSolo
              size="small"
              options={configuredServers}
              value={ruleDraft.servers}
              inputValue={serverInputValue}
              onInputChange={(_, value) => setServerInputValue(value)}
              onChange={(_, servers) => {
                setRuleDraft((prev) => ({ ...prev, servers }));
                setServerInputValue("");
              }}
              disabled={disabled}
              sx={{ flex: 1 }}
              renderInput={(params) => (
                <TextField
                  {...params}
                  size="small"
                  label="Servers (optional)"
                  placeholder="All servers"
                  onBlur={commitServerInput}
                />
              )}
            />
            <Stack direction="row" spacing={0.5} alignItems="center">
              <Typography
                typography="s2"
                color="text.secondary"
                sx={{ mr: 0.5 }}
              >
                Env:
              </Typography>
              {POLICY_ENVS.map((envName) => (
                <FormControlLabel
                  key={envName}
                  control={
                    <Checkbox
                      size="small"
                      checked={ruleDraft.env.includes(envName)}
                      onChange={(e) =>
                        toggleDraftEnv(envName, e.target.checked)
                      }
                      disabled={disabled}
                    />
                  }
                  label={envName}
                  sx={{ mr: 0.5 }}
                />
              ))}
            </Stack>
            <FormControlLabel
              control={
                <AdminSwitch
                  size="small"
                  checked={ruleDraft.shadow}
                  onChange={(e) =>
                    setRuleDraft((prev) => ({
                      ...prev,
                      shadow: e.target.checked,
                    }))
                  }
                  disabled={disabled}
                />
              }
              label="Shadow rule"
              sx={{ mr: 0 }}
            />
            <Stack direction="row" spacing={1}>
              {hasPendingRule && (
                <Button
                  size="small"
                  variant="text"
                  onClick={resetRuleEditor}
                  disabled={disabled}
                >
                  {isEditing ? "Cancel edit" : "Clear"}
                </Button>
              )}
              <Button
                variant="outlined"
                size="small"
                onClick={handleSubmitRule}
                disabled={
                  disabled ||
                  !ruleDraft.id.trim() ||
                  !ruleDraft.toolsText.trim() ||
                  Boolean(liveWhenError)
                }
              >
                {isEditing ? "Update rule" : "Add rule"}
              </Button>
            </Stack>
          </Stack>

          {ruleError && (
            <Typography typography="s2" color="error.main" role="alert">
              {ruleError}
            </Typography>
          )}
          {hasPendingRule && !ruleError && (
            <Typography typography="s2" color="text.secondary">
              {isEditing
                ? "Click Update rule, or Cancel edit, before saving."
                : "Click Add rule, or clear the draft, before saving."}
            </Typography>
          )}
        </Stack>
      </Box>

      <Divider sx={{ my: 2.5 }} />

      <Typography
        typography="s1"
        color="text.primary"
        fontWeight="fontWeightMedium"
        sx={{ mb: 1 }}
      >
        Dangerous two-tool sequences (combos)
      </Typography>
      <Typography typography="s2" color="text.secondary" sx={{ mb: 2 }}>
        Deny or require approval when an agent invokes two sensitive tools in
        order during the same run.
      </Typography>

      {policy.combos.length > 0 && (
        <Stack spacing={1} sx={{ mb: 2 }}>
          {policy.combos.map((combo) => (
            <Stack
              key={combo.id}
              direction={{ xs: "column", sm: "row" }}
              alignItems={{ xs: "flex-start", sm: "center" }}
              justifyContent="space-between"
              spacing={1}
              sx={{
                px: 1.5,
                py: 0.75,
                borderRadius: 1,
                bgcolor: "action.hover",
              }}
              data-testid={`policy-combo-row-${combo.id}`}
            >
              <Stack
                direction="row"
                spacing={1}
                alignItems="center"
                flexWrap="wrap"
                useFlexGap
              >
                <Typography typography="s1" sx={{ fontFamily: GATEWAY_MONO }}>
                  {combo.id}
                </Typography>
                <Chip
                  label={combo.first}
                  size="small"
                  variant="outlined"
                  sx={{ fontFamily: GATEWAY_MONO }}
                />
                <Typography typography="s2" color="text.secondary">
                  then
                </Typography>
                <Chip
                  label={combo.second}
                  size="small"
                  variant="outlined"
                  sx={{ fontFamily: GATEWAY_MONO }}
                />
                <Typography typography="s2" color="text.secondary">
                  within run
                </Typography>
                <GatewayStatusChip
                  tone={ACTION_TONES[combo.action] || "error"}
                  label={ACTION_LABELS[combo.action] || combo.action}
                />
              </Stack>
              <IconButton
                size="small"
                aria-label={`Remove sequence rule ${combo.id}`}
                onClick={() => handleRemoveCombo(combo.id)}
                disabled={disabled}
              >
                <Iconify icon="solar:close-linear" width={14} />
              </IconButton>
            </Stack>
          ))}
        </Stack>
      )}

      <Stack spacing={1}>
        <Stack direction={{ xs: "column", md: "row" }} spacing={1}>
          <TextField
            size="small"
            label="Sequence ID"
            placeholder="no-mail-to-slack"
            value={comboDraft.id}
            onChange={(e) => {
              setComboDraft((prev) => ({ ...prev, id: e.target.value }));
              setComboError("");
            }}
            disabled={disabled}
            sx={{ flex: 1 }}
          />
          <TextField
            size="small"
            label="First tool glob"
            placeholder="gmail__read_*"
            value={comboDraft.first}
            onChange={(e) => {
              setComboDraft((prev) => ({ ...prev, first: e.target.value }));
              setComboError("");
            }}
            disabled={disabled}
            sx={{ flex: 1.2 }}
          />
          <TextField
            size="small"
            label="Second tool glob"
            placeholder="slack__post_*"
            value={comboDraft.second}
            onChange={(e) => {
              setComboDraft((prev) => ({ ...prev, second: e.target.value }));
              setComboError("");
            }}
            disabled={disabled}
            sx={{ flex: 1.2 }}
          />
          <TextField
            select
            size="small"
            label="Sequence action"
            value={comboDraft.action}
            onChange={(e) =>
              setComboDraft((prev) => ({ ...prev, action: e.target.value }))
            }
            disabled={disabled}
            sx={{ minWidth: 150 }}
          >
            <MenuItem value="deny">Deny</MenuItem>
            <MenuItem value="approve">Require approval</MenuItem>
          </TextField>
          {hasPendingCombo && (
            <Button
              size="small"
              variant="text"
              onClick={() => {
                setComboDraft(EMPTY_COMBO_DRAFT);
                setComboError("");
              }}
              disabled={disabled}
            >
              Clear
            </Button>
          )}
          <Button
            variant="outlined"
            size="small"
            onClick={handleAddCombo}
            disabled={
              disabled ||
              !comboDraft.id.trim() ||
              !comboDraft.first.trim() ||
              !comboDraft.second.trim()
            }
          >
            Add sequence
          </Button>
        </Stack>
        {comboError && (
          <Typography typography="s2" color="error.main" role="alert">
            {comboError}
          </Typography>
        )}
        {hasPendingCombo && !comboError && (
          <Typography typography="s2" color="text.secondary">
            Click Add sequence, or clear the fields, before saving.
          </Typography>
        )}
      </Stack>
    </Section>
  );
}

PolicyRulesSection.propTypes = {
  policy: PropTypes.shape({
    defaultTierEnabled: PropTypes.bool.isRequired,
    defaultTier: PropTypes.shape({
      read_only: PropTypes.string.isRequired,
      undeclared: PropTypes.string.isRequired,
      destructive: PropTypes.string.isRequired,
      destructive_prod: PropTypes.string.isRequired,
    }).isRequired,
    rules: PropTypes.arrayOf(PropTypes.object).isRequired,
    combos: PropTypes.arrayOf(PropTypes.object).isRequired,
  }).isRequired,
  configuredServers: PropTypes.arrayOf(PropTypes.string).isRequired,
  reloadNonce: PropTypes.number,
  disabled: PropTypes.bool,
  onChange: PropTypes.func.isRequired,
  onPendingChange: PropTypes.func,
};
