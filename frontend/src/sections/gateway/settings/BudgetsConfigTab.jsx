import { useConfirmRemoval } from "../hooks/useConfirmRemoval";
/* eslint-disable react/prop-types */
import React, { useState } from "react";
import {
  Box,
  Stack,
  Typography,
  TextField,
  Switch,
  FormControlLabel,
  Divider,
  Alert,
  MenuItem,
  Button,
} from "@mui/material";
import { Icon } from "@iconify/react";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import { CARD_QUERY } from "../components/useCardLayout";
import { useAvailableModels } from "../hooks/useAvailableModels";
import { useApiKeys } from "../keys/hooks/useApiKeys";
import {
  ORG_DIALOG_KEYS,
  budgetRows,
  effectiveOrgLimit,
  entryAction,
} from "../budgets/budgetLevels";
import {
  ALERT_PERCENT_ERROR,
  isOrgAlertEntryValid,
  orgBudgetAlert,
  percentFromFraction,
} from "../budgets/alertThreshold";
import { normalizeBudgets } from "../budgets/admission/admissionAliases";
import { formatCostUpperBound } from "../utils/formatters";
import { GATEWAY_MONO } from "../utils/fonts";
import BudgetScopeSection from "./budgets-config/BudgetScopeSection";
import { PERIODS, PRICING_COLUMNS, gridSx } from "./budgets-config/constants";
import {
  ColumnHeader,
  GridScroller,
  LimitField,
  NameCell,
  RemoveButton,
} from "./budgets-config/BudgetGrid";
import ModelAddRow from "./budgets-config/ModelAddRow";
import { useTyped } from "./typedEntries";

export { matchBudgetKeyEntry } from "./budgets-config/matchBudgetKeyEntry";

// The org budget's warn_threshold is stored as the gateway reads it: a
// fraction of the limit in (0, 1]. With none, or one outside that range, the
// gateway alerts at 80% (tenant WarnFraction). The form takes it as a
// percent, like Budgets > Set budget's Alert threshold (%).
const DEFAULT_ALERT_PERCENT = 80;

const SCOPES = [
  {
    levelKey: "teams",
    title: "Team budgets",
    note: "A spend limit for each team.",
    addLabel: "Team name",
    placeholder: "e.g. engineering",
  },
  {
    levelKey: "users",
    title: "User budgets",
    note: "A spend limit for each user.",
    addLabel: "User name",
    placeholder: "e.g. alice",
  },
  {
    levelKey: "keys",
    title: "Key budgets",
    note: "A spend limit for each API key, matched by gateway key ID or key name.",
    addLabel: "API key name",
    placeholder: "e.g. ci-key",
  },
  {
    levelKey: "tags",
    title: "Tag budgets",
    note: 'A spend limit for each request tag, such as project:alpha. A request carries it in the header x-agentcc-tags, or in its metadata as {"project": "alpha"}. In a batch, each call needs it in its own metadata.',
    addLabel: "Tag",
    placeholder: "e.g. project:alpha",
  },
];

const SectionHeading = ({ children, id }) => (
  <Typography
    component="h4"
    id={id}
    typography="s1"
    fontWeight={500}
    color="text.primary"
  >
    {children}
  </Typography>
);

// ---------------------------------------------------------------------------
// The org budget saved from Budgets > Set budget (read here, edited there)
// ---------------------------------------------------------------------------
const DialogOrgBudgets = ({ budgets, effectiveOrgBudget = undefined }) => {
  const rows = budgetRows(budgets, { effectiveOrgBudget }).filter((r) =>
    ORG_DIALOG_KEYS.includes(r.level),
  );
  return (
    <Stack spacing={0.5}>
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
            <Typography typography="s1" fontWeight={500}>
              {row.label}
            </Typography>
            <Typography typography="s1" sx={{ fontFamily: GATEWAY_MONO }}>
              {row.limit > 0 ? formatCostUpperBound(row.limit) : "No limit"}
            </Typography>
            <Typography typography="s1" color="text.secondary">
              {details.join(" · ")}
            </Typography>
          </Stack>
        );
      })}
    </Stack>
  );
};

// ---------------------------------------------------------------------------
// Main component
// ---------------------------------------------------------------------------
const BudgetsConfigTab = ({
  budgets,
  // The budgets as they are saved, without what is typed since.
  savedBudgets = undefined,
  costTracking,
  onBudgetsChange,
  onCostTrackingChange,
  alertEntry: controlledAlertEntry,
  onAlertEntryChange,
  admissionActive: loadedAdmissionActive = false,
  apiKeys: apiKeysProp,
  gatewayId,
  budgetKeyMatches = undefined,
  budgetKeyMatchesLoading = false,
  budgetKeyMatchesError = false,
  effectiveOrgBudget = undefined,
  // The config read's waiting_tag_budgets.
  waitingTags = undefined,
  // What is typed and not added yet (typedEntries.js), kept by the editor.
  typed: editorTyped = undefined,
  onTypedChange = undefined,
}) => {
  const [requestRemoval, confirmation] = useConfirmRemoval("Save and activate");
  const availableModels = useAvailableModels();
  const {
    data: fetchedApiKeys = [],
    isLoading: fetchedApiKeysLoading = false,
    isError: fetchedApiKeysError = false,
  } = useApiKeys(gatewayId);
  const apiKeys = apiKeysProp ?? fetchedApiKeys;
  const apiKeysLoading = apiKeysProp === undefined && fetchedApiKeysLoading;
  const apiKeysError = apiKeysProp === undefined && fetchedApiKeysError;
  const budgetConfig = budgets || {};
  // Active admission caps keep budgets on. Org Config also says whether the
  // config loaded now has them, for a draft taken before it arrived.
  const admissionActive =
    loadedAdmissionActive ||
    normalizeBudgets(budgetConfig).admission_caps_enabled === true;
  const costConfig = costTracking || {};
  const customPricing =
    costConfig.custom_pricing || costConfig.customPricing || {};
  const [typed, type] = useTyped(editorTyped, onTypedChange);
  const newModel = typed.pricedModel ?? "";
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

  // An organization limit stored without a flag or an action only warns.
  const storedHardLimit = budgetConfig.hard_limit ?? budgetConfig.hardLimit;
  const storedOrgAction =
    entryAction(budgetConfig) ||
    entryAction(budgetConfig.organization ?? budgetConfig.org);
  const hasOrgLimit =
    effectiveOrgLimit(budgetConfig) > 0 || Number(budgetConfig.orgLimit) > 0;
  const hardLimitShown =
    storedHardLimit ??
    (storedOrgAction ? storedOrgAction === "block" : !hasOrgLimit);

  const updateBudget = (key, value) => {
    if (key === "enabled" && value === false && admissionActive) return;
    // A first limit saves the ON that the switch shows. A limit stored without
    // a flag only warns, and an edit of it keeps that: the explicit false also
    // holds while the field is cleared and typed again.
    const hardLimit =
      key === "org_limit" &&
      !dialogOrgBudget &&
      storedHardLimit == null &&
      !storedOrgAction &&
      (hasOrgLimit || value > 0)
        ? { hard_limit: !hasOrgLimit }
        : {};
    onBudgetsChange({ ...budgetConfig, ...hardLimit, [key]: value });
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
    const model = newModel.trim();
    if (!model) return;
    // The prices of a model that is listed already stay.
    if (!Object.prototype.hasOwnProperty.call(customPricing, model))
      updateCost("custom_pricing", {
        ...customPricing,
        [model]: { input_per_mtok: 0, output_per_mtok: 0 },
      });
    type({ pricedModel: "" });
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

  const pricingEntries = Object.entries(customPricing);

  return (
    <Box>
      {confirmation}
      <Typography component="h3" typography="m3" sx={{ mb: 0.5 }}>
        Budgets and cost tracking
      </Typography>

      {/* ===== BUDGETS ===== */}
      <Typography
        typography="s1"
        color="text.secondary"
        component="p"
        sx={{ mb: 1.5 }}
      >
        Spend budgets for the organization, teams, users, API keys and tags;
        requests over a budget are blocked or flagged.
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
        sx={{ mb: 1.5 }}
      />
      {admissionActive && (
        <Alert severity="info" sx={{ mb: 2 }}>
          Deactivate daily admission caps in the Admission cap activation panel
          below before turning per-org budgets off.
        </Alert>
      )}

      {enabled && (
        <Typography
          component="p"
          typography="s3"
          color="text.secondary"
          data-testid="budgets-unpriced-models-note"
          sx={{ mb: 1.5 }}
        >
          Under blocking (hard) budgets, calls to models without a price count
          conservatively (at the highest prior call, or the full budget limit if
          no priced call has been recorded yet). Add model prices under Custom
          pricing below to count them at actual cost.
        </Typography>
      )}

      {enabled && (
        <Box
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            px: 2,
          }}
        >
          {/* Organization budget */}
          <Box sx={{ py: 1.5 }}>
            <Stack
              direction="row"
              alignItems="flex-start"
              justifyContent="space-between"
              spacing={2}
              sx={{ mb: 1 }}
            >
              <Box sx={{ minWidth: 0 }}>
                <SectionHeading>Organization budget</SectionHeading>
                <Typography
                  component="p"
                  typography="s3"
                  color="text.secondary"
                >
                  {dialogOrgBudget
                    ? "Set from Budgets > Set budget; edit or remove it there."
                    : "One spend limit for all traffic in this organization."}
                </Typography>
              </Box>
              <Button
                size="small"
                variant="outlined"
                component={RouterLink}
                href={paths.dashboard.gateway.budgets}
                target="_blank"
                rel="noopener"
                endIcon={<Icon icon="solar:arrow-right-up-linear" />}
                sx={{ flexShrink: 0 }}
              >
                Open Budgets page
              </Button>
            </Stack>
            {dialogOrgBudget && (
              <DialogOrgBudgets
                budgets={budgetConfig}
                effectiveOrgBudget={effectiveOrgBudget}
              />
            )}
            <Stack
              direction="row"
              spacing={2}
              useFlexGap
              flexWrap="wrap"
              sx={{ mt: 1.5 }}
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
                  // Width on the box, so the helper runs its full length.
                  sx={{
                    maxWidth: "100%",
                    "& .MuiInputBase-root": { width: 250, maxWidth: "100%" },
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
                    checked={hardLimitShown}
                    onChange={(e) =>
                      updateBudget("hard_limit", e.target.checked)
                    }
                  />
                }
                label={
                  <Typography typography="s1">
                    Hard limit (block requests when exceeded)
                  </Typography>
                }
                sx={{ mt: 1 }}
              />
            )}
          </Box>

          {SCOPES.map((scope) => (
            <React.Fragment key={scope.levelKey}>
              <Divider />
              <BudgetScopeSection
                {...scope}
                entries={budgetConfig[scope.levelKey]}
                saved={savedBudgets?.[scope.levelKey]}
                onUpdate={(v) => updateBudget(scope.levelKey, v)}
                apiKeys={scope.levelKey === "keys" ? apiKeys : undefined}
                apiKeysLoading={
                  scope.levelKey === "keys" ? apiKeysLoading : false
                }
                apiKeysError={scope.levelKey === "keys" ? apiKeysError : false}
                budgetKeyMatches={
                  scope.levelKey === "keys" ? budgetKeyMatches : undefined
                }
                budgetKeyMatchesLoading={
                  scope.levelKey === "keys" ? budgetKeyMatchesLoading : false
                }
                budgetKeyMatchesError={
                  scope.levelKey === "keys" ? budgetKeyMatchesError : false
                }
                waiting={scope.levelKey === "tags" ? waitingTags : undefined}
                typed={typed}
                onType={type}
              />
            </React.Fragment>
          ))}
        </Box>
      )}

      <Divider sx={{ my: 3 }} />

      {/* ===== COST TRACKING ===== */}
      <Typography component="h3" typography="m3" sx={{ mb: 0.5 }}>
        Custom pricing
      </Typography>
      <Typography
        typography="s1"
        color="text.secondary"
        component="p"
        sx={{ mb: 1.5 }}
      >
        Override default model pricing for cost calculations, for negotiated
        enterprise rates or self-hosted models. Add prices for unpriced models
        here so blocking budgets count them at actual cost.
      </Typography>

      <FormControlLabel
        control={
          <Switch
            checked={costConfig.enabled || false}
            onChange={(e) => updateCost("enabled", e.target.checked)}
          />
        }
        label="Enable custom cost tracking"
        sx={{ mb: 1.5 }}
      />

      {costConfig.enabled && (
        <Box>
          {pricingEntries.length === 0 ? (
            <Typography
              component="p"
              typography="s1"
              color="text.secondary"
              sx={{ mb: 1 }}
            >
              No custom pricing yet. Models use default pricing.
            </Typography>
          ) : (
            <GridScroller>
              <ColumnHeader
                columns={PRICING_COLUMNS}
                labels={["Model", "Input $/MTok", "Output $/MTok", ""]}
              />
              {pricingEntries.map(([model, pricing]) => (
                <Box
                  key={model}
                  sx={{
                    ...gridSx(PRICING_COLUMNS),
                    py: 1,
                    borderBottom: "1px solid",
                    borderColor: "divider",
                  }}
                >
                  <NameCell name={model} mono />
                  <LimitField
                    label="Input $/MTok"
                    value={pricing.input_per_mtok ?? pricing.inputPerMtok ?? ""}
                    onChange={(e) =>
                      handlePricingChange(
                        model,
                        "input_per_mtok",
                        e.target.value,
                      )
                    }
                  />
                  <LimitField
                    label="Output $/MTok"
                    value={
                      pricing.output_per_mtok ?? pricing.outputPerMtok ?? ""
                    }
                    onChange={(e) =>
                      handlePricingChange(
                        model,
                        "output_per_mtok",
                        e.target.value,
                      )
                    }
                  />
                  <RemoveButton
                    label={`Remove custom pricing ${model}`}
                    onClick={() => handleRemovePricing(model)}
                  />
                </Box>
              ))}
            </GridScroller>
          )}

          <ModelAddRow
            options={availableModels}
            value={newModel}
            onChange={(pricedModel) => type({ pricedModel })}
            onAdd={handleAddPricing}
            sx={{ mt: 1.5 }}
          />
        </Box>
      )}
    </Box>
  );
};

export default BudgetsConfigTab;
