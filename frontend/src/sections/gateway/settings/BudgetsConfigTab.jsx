import { useConfirmRemoval } from "../hooks/useConfirmRemoval";
/* eslint-disable react/prop-types */
import React, { useId, useState } from "react";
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
  IconButton,
  Chip,
  Collapse,
  Button,
  Autocomplete,
} from "@mui/material";
import Section from "src/components/section";
import { Icon } from "@iconify/react";
import { CARD_QUERY } from "../components/useCardLayout";
import { useAvailableModels } from "../hooks/useAvailableModels";
import { useApiKeys } from "../keys/hooks/useApiKeys";
import { ORG_DIALOG_KEYS, budgetRows } from "../budgets/budgetLevels";
import {
  ALERT_PERCENT_ERROR,
  isOrgAlertEntryValid,
  orgBudgetAlert,
  percentFromFraction,
} from "../budgets/alertThreshold";
import { normalizeBudgets } from "../budgets/admission/admissionAliases";
import { formatCostUpperBound } from "../utils/formatters";
import { GATEWAY_MONO } from "../utils/fonts";

export const matchBudgetKeyEntry = (identifier, apiKeys = []) => {
  const token = String(identifier || "").trim();
  if (!token || !Array.isArray(apiKeys)) return null;
  return (
    apiKeys.find((k) => {
      if (!k) return false;
      // Only the identities the gateway budget plugin matches: the gateway
      // key id and the key name. A Django key UUID or key prefix is refused
      // at save time, so it must not show as a match here either.
      const candidates = [k.gateway_key_id, k.gatewayKeyId, k.name]
        .filter(Boolean)
        .map((c) => String(c).trim());
      return candidates.includes(token);
    }) || null
  );
};

const PERIODS = [
  { value: "daily", label: "Daily" },
  { value: "weekly", label: "Weekly" },
  { value: "monthly", label: "Monthly" },
  { value: "total", label: "Total (no reset)" },
];

// The org budget's warn_threshold is stored as the gateway reads it: a
// fraction of the limit in (0, 1]. With none, or one outside that range, the
// gateway alerts at 80% (tenant WarnFraction). The form takes it as a
// percent, like Budgets > Set budget's Alert threshold (%).
const DEFAULT_ALERT_PERCENT = 80;

// ---------------------------------------------------------------------------
// Per-model sub-budgets within a hierarchy level entry
// ---------------------------------------------------------------------------
const PerModelBudgets = ({ perModel, onUpdate }) => {
  const [requestRemoval, confirmation] = useConfirmRemoval("Save and activate");
  const availableModels = useAvailableModels();
  const entries = perModel || {};
  const [newModelName, setNewModelName] = useState("");

  const handleAdd = () => {
    if (!newModelName.trim()) return;
    onUpdate({ ...entries, [newModelName.trim()]: 0 });
    setNewModelName("");
  };

  const handleChange = (model, value) => {
    onUpdate({ ...entries, [model]: Number(value) || 0 });
  };

  const handleRemove = (model) => {
    requestRemoval(`Per-model budget ${model}`, () => {
      const updated = { ...entries };
      delete updated[model];
      onUpdate(updated);
    });
  };

  return (
    <Box sx={{ pl: 2, pt: 1 }}>
      {confirmation}
      <Typography
        variant="caption"
        color="text.secondary"
        sx={{ mb: 0.5, display: "block" }}
      >
        Per-Model Limits
      </Typography>
      {Object.entries(entries).map(([model, limit]) => (
        <Stack
          key={model}
          direction="row"
          spacing={1}
          alignItems="center"
          sx={{ mb: 0.5 }}
        >
          <Chip
            label={model}
            size="small"
            variant="outlined"
            icon={<Icon icon="solar:bot-linear" width={13} />}
          />
          <TextField
            size="small"
            type="number"
            label="Limit (USD)"
            value={limit || ""}
            onChange={(e) => handleChange(model, e.target.value)}
            sx={{ width: 120 }}
            inputProps={{ step: 0.01, min: 0 }}
          />
          <IconButton
            sx={{ color: "status.danger.fg" }}
            size="small"
            aria-label={`Remove model limit ${model}`}
            onClick={() => handleRemove(model)}
          >
            <Icon icon="solar:close-linear" width={14} />
          </IconButton>
        </Stack>
      ))}
      <Stack direction="row" spacing={1} alignItems="center" sx={{ mt: 0.5 }}>
        <Autocomplete
          freeSolo
          options={availableModels}
          inputValue={newModelName}
          onInputChange={(_, val) => setNewModelName(val)}
          onChange={(_, val) => {
            if (val) {
              setNewModelName(val);
            }
          }}
          renderInput={(params) => (
            <TextField
              {...params}
              size="small"
              placeholder="Model (e.g. gpt-5-mini)"
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  e.preventDefault();
                  handleAdd();
                }
              }}
            />
          )}
          sx={{ width: 220 }}
        />
        <Button
          size="small"
          variant="outlined"
          onClick={handleAdd}
          disabled={!newModelName.trim()}
        >
          Add
        </Button>
      </Stack>
    </Box>
  );
};

// ---------------------------------------------------------------------------
// Collapsible section for one hierarchy level (teams, users, keys, tags)
// ---------------------------------------------------------------------------
const BudgetLevelSection = ({
  title,
  icon,
  levelKey,
  entries,
  onUpdate,
  placeholder,
  apiKeys,
}) => {
  const [requestRemoval, confirmation] = useConfirmRemoval("Save and activate");
  const [expanded, setExpanded] = useState(false);
  const bodyId = useId();
  const [newName, setNewName] = useState("");
  const [duplicateError, setDuplicateError] = useState("");
  const items = entries || {};
  const count = Object.keys(items).length;
  const entryLabel = title.toLowerCase().replace(/budgets$/, "budget");

  const handleAdd = () => {
    const name = newName.trim();
    if (!name) return;
    if (Object.prototype.hasOwnProperty.call(items, name)) {
      setDuplicateError(`This ${entryLabel} already exists.`);
      return;
    }
    const updated = { ...items, [name]: { limit: 0 } };
    onUpdate(updated);
    setNewName("");
    setDuplicateError("");
    setExpanded(true);
  };

  const handleRemove = (name) => {
    requestRemoval(`${title}: ${name}`, () => {
      const updated = { ...items };
      delete updated[name];
      if (newName.trim() === name) setDuplicateError("");
      onUpdate(updated);
    });
  };

  const handleEntryChange = (name, field, value) => {
    const updated = { ...items };
    updated[name] = { ...(updated[name] || {}), [field]: value };
    onUpdate(updated);
  };

  return (
    <Paper variant="outlined" sx={{ p: 2 }}>
      {confirmation}
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{ cursor: "pointer" }}
        onClick={() => setExpanded(!expanded)}
      >
        <Icon icon={icon} width={18} />
        <Typography variant="subtitle1" fontWeight="600" sx={{ flex: 1 }}>
          {title}
        </Typography>
        {count > 0 && (
          <Chip label={count} size="small" color="primary" variant="outlined" />
        )}
        <IconButton
          size="small"
          aria-label={title}
          aria-expanded={expanded}
          aria-controls={bodyId}
          onClick={(e) => {
            e.stopPropagation();
            setExpanded(!expanded);
          }}
        >
          <Icon
            icon={
              expanded
                ? "solar:alt-arrow-up-linear"
                : "solar:alt-arrow-down-linear"
            }
            width={18}
          />
        </IconButton>
      </Stack>

      <Collapse in={expanded} id={bodyId}>
        <Box sx={{ mt: 2 }}>
          {count === 0 && (
            <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
              No {title.toLowerCase()} defined.
            </Typography>
          )}

          {Object.entries(items).map(([name, cfg]) => {
            const config = cfg || {};
            const hardValue = config.hard !== undefined ? config.hard : true;
            return (
              <Section
                key={name}
                sx={{
                  py: 1.5,
                  mb: 1.5,
                  borderTop: "1px solid",
                  borderColor: "divider",
                }}
              >
                <Stack
                  direction="row"
                  spacing={1.5}
                  alignItems="center"
                  flexWrap="wrap"
                >
                  <Chip
                    label={name}
                    size="small"
                    color="secondary"
                    variant="outlined"
                  />
                  {levelKey === "keys" &&
                    Array.isArray(apiKeys) &&
                    (() => {
                      const matched = matchBudgetKeyEntry(name, apiKeys);
                      return matched ? (
                        <Typography
                          variant="caption"
                          color="success.main"
                          data-testid={`budget-key-match-${name}`}
                        >
                          matches key{" "}
                          {matched.name || matched.keyPrefix || matched.id}
                        </Typography>
                      ) : (
                        <Typography
                          variant="caption"
                          color="warning.main"
                          data-testid={`budget-key-nomatch-${name}`}
                        >
                          No key matches
                        </Typography>
                      );
                    })()}
                  <TextField
                    size="small"
                    type="number"
                    label="Limit (USD)"
                    value={config.limit || ""}
                    onChange={(e) =>
                      handleEntryChange(
                        name,
                        "limit",
                        Number(e.target.value) || 0,
                      )
                    }
                    sx={{ width: 130 }}
                    inputProps={{ step: 0.01, min: 0 }}
                  />
                  <TextField
                    select
                    size="small"
                    label="Period"
                    value={config.period || ""}
                    onChange={(e) =>
                      handleEntryChange(name, "period", e.target.value)
                    }
                    sx={{ width: 150 }}
                  >
                    <MenuItem value="">
                      <em>Default</em>
                    </MenuItem>
                    {PERIODS.map((p) => (
                      <MenuItem key={p.value} value={p.value}>
                        {p.label}
                      </MenuItem>
                    ))}
                  </TextField>
                  <FormControlLabel
                    control={
                      <Switch
                        size="small"
                        checked={hardValue}
                        onChange={(e) =>
                          handleEntryChange(name, "hard", e.target.checked)
                        }
                      />
                    }
                    label={<Typography variant="caption">Hard</Typography>}
                  />
                  <IconButton
                    sx={{ color: "status.danger.fg" }}
                    size="small"
                    aria-label={`Remove ${entryLabel} ${name}`}
                    onClick={() => handleRemove(name)}
                  >
                    <Icon icon="solar:trash-bin-trash-linear" width={16} />
                  </IconButton>
                </Stack>
                <PerModelBudgets
                  perModel={config.per_model || config.perModel}
                  onUpdate={(pm) => handleEntryChange(name, "per_model", pm)}
                />
              </Section>
            );
          })}

          <Stack
            direction="row"
            spacing={1}
            alignItems="flex-start"
            sx={{ mt: 1 }}
          >
            <TextField
              size="small"
              placeholder={placeholder}
              value={newName}
              onChange={(e) => {
                setNewName(e.target.value);
                if (duplicateError) setDuplicateError("");
              }}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  e.preventDefault();
                  handleAdd();
                }
              }}
              error={Boolean(duplicateError)}
              helperText={duplicateError || undefined}
              sx={{ width: 220 }}
            />
            <Button
              size="small"
              variant="outlined"
              onClick={handleAdd}
              disabled={!newName.trim()}
              sx={{ mt: 0.5 }}
            >
              Add
            </Button>
          </Stack>
        </Box>
      </Collapse>
    </Paper>
  );
};

// ---------------------------------------------------------------------------
// The org budget saved from Budgets > Set budget (read here, edited there)
// ---------------------------------------------------------------------------
const DialogOrgBudgets = ({ budgets }) => {
  const rows = budgetRows(budgets).filter((r) =>
    ORG_DIALOG_KEYS.includes(r.level),
  );
  return (
    <Stack spacing={0.75}>
      {rows.map((row) => {
        const details = [row.period, row.action];
        if (row.action === "throttle") {
          details.push(
            `${row.throttleRpm ?? 1} requests a minute per gateway replica past the limit`,
          );
        }
        // The gateway reads the stored number as a percentage of the limit
        // (config_push._budget_alert_fraction), so 0.8 alerts at 0.8%; shown
        // as the Budgets page "Alert at" column shows it.
        if (row.alertThreshold != null) {
          details.push(`alert at ${row.alertThreshold}%`);
        }
        if (!row.inForce) details.push("not in force");
        return (
          <Stack
            key={row.id}
            direction="row"
            spacing={1}
            alignItems="baseline"
            flexWrap="wrap"
          >
            <Typography variant="body2" fontWeight={500}>
              {row.label}
            </Typography>
            <Typography variant="body2" sx={{ fontFamily: GATEWAY_MONO }}>
              {row.limit > 0 ? formatCostUpperBound(row.limit) : "No limit"}
            </Typography>
            <Typography variant="body2" color="text.secondary">
              {details.join(" \u00b7 ")}
            </Typography>
          </Stack>
        );
      })}
      <Typography variant="caption" color="text.secondary">
        Set from Budgets &gt; Set budget; edit or remove it there.
      </Typography>
    </Stack>
  );
};

// ---------------------------------------------------------------------------
// Main component
// ---------------------------------------------------------------------------
const BudgetsConfigTab = ({
  budgets,
  costTracking,
  onBudgetsChange,
  onCostTrackingChange,
  alertEntry: controlledAlertEntry,
  onAlertEntryChange,
  admissionActive: loadedAdmissionActive = false,
  apiKeys: apiKeysProp,
  gatewayId,
}) => {
  const [requestRemoval, confirmation] = useConfirmRemoval("Save and activate");
  const availableModels = useAvailableModels();
  const { data: fetchedApiKeys = [] } = useApiKeys(gatewayId);
  const apiKeys = apiKeysProp ?? fetchedApiKeys;
  const budgetConfig = budgets || {};
  // Active admission caps keep budgets on. Org Config also says whether the
  // config loaded now has them, for a draft taken before it arrived.
  const admissionActive =
    loadedAdmissionActive ||
    normalizeBudgets(budgetConfig).admission_caps_enabled === true;
  const costConfig = costTracking || {};
  const customPricing =
    costConfig.custom_pricing || costConfig.customPricing || {};
  const [newModel, setNewModel] = useState("");
  const [localAlertEntry, setLocalAlertEntry] = useState(null);
  const alertEntry = onAlertEntryChange
    ? controlledAlertEntry
    : localAlertEntry;
  const setAlertEntry = onAlertEntryChange ?? setLocalAlertEntry;
  const {
    enabled,
    dialogOrgBudget,
    percent: alertPercent,
    valid: alertPercentValid,
  } = orgBudgetAlert(budgetConfig, alertEntry);
  const alertNumber = Number(alertPercent);

  const updateBudget = (key, value) => {
    if (key === "enabled" && value === false && admissionActive) return;
    // The Hard limit switch shows ON when no flag is stored, but the gateway
    // reads a missing hard_limit as warn-only. Save the value it shows.
    const shownHardLimit =
      key !== "enabled" &&
      !dialogOrgBudget &&
      budgetConfig.hard_limit === undefined &&
      budgetConfig.hardLimit === undefined
        ? { hard_limit: true }
        : {};
    onBudgetsChange({ ...budgetConfig, ...shownHardLimit, [key]: value });
  };

  const handleAlertInput = (e) => {
    const { value, validity } = e.target;
    const entry = { value, badInput: validity.badInput };
    setAlertEntry(entry);
    if (isOrgAlertEntryValid(entry)) {
      updateBudget("warn_threshold", Number(value) / 100);
    }
  };

  const updateCost = (key, value) => {
    onCostTrackingChange({ ...costConfig, [key]: value });
  };

  const handleAddPricing = () => {
    if (!newModel.trim()) return;
    const updated = {
      ...customPricing,
      [newModel.trim()]: { input_per_mtok: 0, output_per_mtok: 0 },
    };
    updateCost("custom_pricing", updated);
    setNewModel("");
  };

  const handlePricingChange = (model, field, value) => {
    const updated = { ...customPricing };
    updated[model] = { ...(updated[model] || {}), [field]: Number(value) || 0 };
    updateCost("custom_pricing", updated);
  };

  const handleRemovePricing = (model) => {
    requestRemoval(`Custom price for ${model}`, () => {
      const updated = { ...customPricing };
      delete updated[model];
      updateCost("custom_pricing", updated);
    });
  };

  return (
    <Box>
      {confirmation}
      <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 2 }}>
        <Icon icon="solar:wallet-linear" width={14} />
        <Typography component="h3" variant="subtitle1" fontWeight="600">
          Budgets and cost tracking
        </Typography>
      </Stack>

      {/* ===== BUDGETS ===== */}
      <Typography
        variant="body2"
        color="text.secondary"
        component="p"
        sx={{ mb: 1 }}
      >
        Set spend budgets for the organization, teams, users, keys and tags.
        Requests over a budget are blocked or flagged. This switch does not turn
        on daily admission caps; those are in the Admission cap activation panel
        below.
      </Typography>

      <FormControlLabel
        control={
          <Switch
            checked={enabled || admissionActive}
            disabled={admissionActive}
            onChange={(e) => updateBudget("enabled", e.target.checked)}
          />
        }
        label="Enable per-org budgets"
        sx={{ mb: 2 }}
      />
      {admissionActive && (
        <Alert severity="info" sx={{ mb: 2 }}>
          Deactivate daily admission caps in the Admission cap activation panel
          below before turning per-org budgets off.
        </Alert>
      )}

      {enabled && (
        <Stack spacing={3}>
          {/* Organization budget (existing) */}
          <Paper variant="outlined" sx={{ p: 2 }}>
            <Typography variant="subtitle1" fontWeight="600" gutterBottom>
              Organization budget
            </Typography>
            {dialogOrgBudget && <DialogOrgBudgets budgets={budgetConfig} />}
            <Stack
              direction="row"
              spacing={2}
              flexWrap="wrap"
              sx={dialogOrgBudget ? { mt: 1.5 } : undefined}
            >
              {!dialogOrgBudget && (
                <TextField
                  label="Spend limit (USD)"
                  type="number"
                  size="small"
                  value={budgetConfig.org_limit || budgetConfig.orgLimit || ""}
                  onChange={(e) =>
                    updateBudget("org_limit", Number(e.target.value) || 0)
                  }
                  helperText="0 = unlimited"
                  sx={{ width: 160 }}
                  inputProps={{ step: 0.01, min: 0 }}
                />
              )}
              <TextField
                select
                label="Budget period"
                size="small"
                value={
                  budgetConfig.org_period ||
                  budgetConfig.orgPeriod ||
                  budgetConfig.default_period ||
                  budgetConfig.defaultPeriod ||
                  "monthly"
                }
                onChange={(e) => updateBudget("org_period", e.target.value)}
                sx={{ width: 180 }}
              >
                {PERIODS.map((p) => (
                  <MenuItem key={p.value} value={p.value}>
                    {p.label}
                  </MenuItem>
                ))}
              </TextField>
              {!dialogOrgBudget && (
                <TextField
                  label="Alert threshold (%)"
                  type="number"
                  size="small"
                  value={alertPercent}
                  placeholder={String(DEFAULT_ALERT_PERCENT)}
                  onChange={(e) => {
                    if (e.nativeEvent.type !== "input") handleAlertInput(e);
                  }}
                  error={!alertPercentValid}
                  helperText={
                    !alertPercentValid
                      ? ALERT_PERCENT_ERROR
                      : alertNumber > 0 && alertNumber < 1
                        ? `Alerts at ${alertNumber}% of the limit, not ${percentFromFraction(alertNumber)}%.`
                        : `Percent of the limit: 80 means 80%, 0.8 means 0.8%. Empty = ${DEFAULT_ALERT_PERCENT}%.`
                  }
                  sx={{
                    width: 250,
                    maxWidth: "100%",
                    [`@media ${CARD_QUERY}`]: {
                      "& .MuiOutlinedInput-root": { minHeight: 44 },
                    },
                  }}
                  inputProps={{
                    step: "any",
                    min: 0,
                    max: 100,
                    // A malformed number and a true blank both expose "".
                    // React can skip onChange when only badInput has changed.
                    onInput: handleAlertInput,
                  }}
                />
              )}
            </Stack>
            {!dialogOrgBudget && (
              <FormControlLabel
                control={
                  <Switch
                    size="small"
                    checked={
                      budgetConfig.hard_limit ?? budgetConfig.hardLimit ?? true
                    }
                    onChange={(e) =>
                      updateBudget("hard_limit", e.target.checked)
                    }
                  />
                }
                label={
                  <Typography variant="body2">
                    Hard limit (block requests when exceeded)
                  </Typography>
                }
                sx={{ mt: 1 }}
              />
            )}
          </Paper>

          {/* Hierarchical Budget Levels */}
          <BudgetLevelSection
            title="Team budgets"
            icon="solar:users-group-rounded-linear"
            levelKey="teams"
            entries={budgetConfig.teams}
            onUpdate={(v) => updateBudget("teams", v)}
            placeholder="Team name (e.g. engineering)"
          />
          <BudgetLevelSection
            title="User budgets"
            icon="solar:user-linear"
            levelKey="users"
            entries={budgetConfig.users}
            onUpdate={(v) => updateBudget("users", v)}
            placeholder="User name (e.g. alice)"
          />
          <BudgetLevelSection
            title="Key budgets"
            icon="solar:key-linear"
            levelKey="keys"
            entries={budgetConfig.keys}
            onUpdate={(v) => updateBudget("keys", v)}
            placeholder="API key name (e.g. ci-key)"
            apiKeys={apiKeys}
          />
          <BudgetLevelSection
            title="Tag budgets"
            icon="solar:tag-linear"
            levelKey="tags"
            entries={budgetConfig.tags}
            onUpdate={(v) => updateBudget("tags", v)}
            placeholder="Tag (e.g. project:alpha)"
          />
        </Stack>
      )}

      <Divider sx={{ my: 3 }} />

      {/* ===== COST TRACKING ===== */}
      <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 2 }}>
        <Icon icon="solar:banknote-linear" width={18} />
        <Typography variant="subtitle1" fontWeight="600">
          Custom pricing
        </Typography>
      </Stack>

      <Alert severity="info" sx={{ mb: 2 }}>
        Override default model pricing for cost calculations. Useful for
        negotiated enterprise rates or self-hosted models.
      </Alert>

      <FormControlLabel
        control={
          <Switch
            checked={costConfig.enabled || false}
            onChange={(e) => updateCost("enabled", e.target.checked)}
          />
        }
        label="Enable custom cost tracking"
        sx={{ mb: 2 }}
      />

      {costConfig.enabled && (
        <Stack spacing={2}>
          {Object.keys(customPricing).length === 0 && (
            <Typography variant="body2" color="text.secondary">
              No custom pricing defined. Models will use default pricing.
            </Typography>
          )}

          {Object.entries(customPricing).map(([model, pricing]) => (
            <Paper key={model} variant="outlined" sx={{ p: 1.5 }}>
              <Stack
                direction="row"
                spacing={1.5}
                alignItems="center"
                flexWrap="wrap"
              >
                <Chip
                  label={model}
                  size="small"
                  color="primary"
                  variant="outlined"
                />
                <TextField
                  size="small"
                  type="number"
                  label="Input $/MTok"
                  value={pricing.input_per_mtok ?? pricing.inputPerMtok ?? ""}
                  onChange={(e) =>
                    handlePricingChange(model, "input_per_mtok", e.target.value)
                  }
                  sx={{ width: 140 }}
                  inputProps={{ step: 0.01, min: 0 }}
                />
                <TextField
                  size="small"
                  type="number"
                  label="Output $/MTok"
                  value={pricing.output_per_mtok ?? pricing.outputPerMtok ?? ""}
                  onChange={(e) =>
                    handlePricingChange(
                      model,
                      "output_per_mtok",
                      e.target.value,
                    )
                  }
                  sx={{ width: 140 }}
                  inputProps={{ step: 0.01, min: 0 }}
                />
                <IconButton
                  sx={{ color: "status.danger.fg" }}
                  size="small"
                  aria-label={`Remove custom pricing ${model}`}
                  onClick={() => handleRemovePricing(model)}
                >
                  <Icon icon="solar:trash-bin-trash-linear" width={16} />
                </IconButton>
              </Stack>
            </Paper>
          ))}

          <Stack direction="row" spacing={1}>
            <Autocomplete
              freeSolo
              options={availableModels}
              inputValue={newModel}
              onInputChange={(_, val) => setNewModel(val)}
              onChange={(_, val) => {
                if (val) {
                  setNewModel(val);
                }
              }}
              renderInput={(params) => (
                <TextField
                  {...params}
                  size="small"
                  placeholder="Model name (e.g. gpt-5-mini)"
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      e.preventDefault();
                      handleAddPricing();
                    }
                  }}
                />
              )}
              sx={{ width: 250 }}
            />
          </Stack>
        </Stack>
      )}
    </Box>
  );
};

export default BudgetsConfigTab;
