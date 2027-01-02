import { routingValueProblems } from "./routingValueProblems";
/* eslint-disable react/prop-types */
import Section from "src/components/section";
import React, { useState } from "react";
import {
  Stack,
  Box,
  Typography,
  MenuItem,
  FormControlLabel,
  ToggleButton,
  Collapse,
  Divider,
} from "@mui/material";
import Iconify from "src/components/iconify";
// Mutations use the same Owner/Admin gate as the save action. Disclosure
// headers remain ordinary controls, so every reader can inspect the config.
import {
  AdminButton as Button,
  AdminSwitch as Switch,
  AdminTextField as TextField,
  AdminChip as Chip,
  AdminIconButton as IconButton,
  AdminSlider as Slider,
  AdminToggleButtonGroup as ToggleButtonGroup,
} from "../components/GatewayWriteControls";
import FallbackChainEditor from "./FallbackChainEditor";
import {
  fallbackChainsOn,
  NO_ROUTING_STRATEGY,
  retryOnTimeout,
  ROUTING_STRATEGY_CHOICES,
  routingStrategyChoice,
} from "../fallbacks/fallbackSwitches";
import { RETRY_DEFAULTS } from "../fallbacks/retryDefaults";
import { useAvailableModels } from "../hooks/useAvailableModels";
import { storedRoutingOnly } from "./routingNotApplied";
import { isModelTimeout, lowerTimeoutLimits } from "./modelTimeoutLimits";
import { useConfirmRemoval } from "../hooks/useConfirmRemoval";
import {
  PROVIDER_LOCK_FAILOVER_NOTE,
  PROVIDER_RULES_REACH_NOTE,
} from "../constants/routing";
import { atFieldSx, fieldRowSx } from "../components/frame/fieldRow";
import {
  fallbackField,
  statusCode,
  useOfferedModels,
  useTyped,
} from "./typedEntries";

// ---------- Section wrapper for collapsible cards ----------
// The header is a button that says whether the section is open; Enter or
// Space toggles it, and its icons keep their size at phone width.
const ConfigSection = ({
  title,
  subtitle,
  icon,
  children,
  defaultOpen = false,
}) => {
  const [open, setOpen] = useState(defaultOpen);
  const toggle = () => setOpen((v) => !v);
  return (
    <Section variant="panel" className="MuiCard-root">
      <Box
        role="button"
        tabIndex={0}
        aria-expanded={open}
        sx={{
          cursor: "pointer",
          userSelect: "none",
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "primary.main",
            outlineOffset: -2,
          },
        }}
        onClick={toggle}
        onKeyDown={(e) => {
          if (e.key !== "Enter" && e.key !== " ") return;
          e.preventDefault();
          toggle();
        }}
      >
        <Stack
          direction="row"
          justifyContent="space-between"
          alignItems="center"
          spacing={1}
        >
          <Stack direction="row" alignItems="center" spacing={1} minWidth={0}>
            <Iconify
              icon={icon}
              width={18}
              sx={{ color: "text.secondary", flexShrink: 0 }}
            />
            <Stack minWidth={0}>
              <Typography variant="subtitle2">{title}</Typography>
              {subtitle && (
                <Typography variant="caption" color="text.secondary">
                  {subtitle}
                </Typography>
              )}
            </Stack>
          </Stack>
          <Iconify
            icon={
              open ? "solar:alt-arrow-up-linear" : "solar:alt-arrow-down-linear"
            }
            width={18}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          />
        </Stack>
      </Box>
      <Collapse in={open}>
        <Divider sx={{ my: 2 }} />
        <Box onClick={(e) => e.stopPropagation()}>{children}</Box>
      </Collapse>
    </Section>
  );
};

// The text of a status code field. Not a number field: a browser reports what
// is no number there as empty, so it would go without a word.
const statusCodeProps = (value, example) => {
  const wrong = value.trim() !== "" && statusCode(value) === null;
  return {
    error: wrong,
    helperText: wrong ? "Use error status codes from 400 to 599." : example,
    inputProps: { inputMode: "numeric" },
  };
};

// ---------- Main component ----------
// `managedOffered` false: the deployment offers no managed models, so no
// fallback can go to one. `gatewayConfig` is the gateway's config read, for
// the limits that stand above a model timeout.
const RoutingConfigTab = ({
  routing,
  onChange,
  managedOffered = true,
  gatewayConfig,
  saved,
  // What is typed and not added yet (typedEntries.js), kept by the editor.
  typed: editorTyped = undefined,
  onTypedChange = undefined,
}) => {
  const [requestRemoval, confirmation] = useConfirmRemoval("Save and activate");
  const availableModels = useAvailableModels();
  const config = routing || {};
  const problems = routingValueProblems(config, saved);
  const fieldProblem = (key, hint) => ({
    error: Boolean(problems[key]),
    helperText: problems[key] || hint,
  });
  const fallbacks = config.model_fallbacks || config.modelFallbacks || {};
  const unusedPrimary = availableModels.find(
    (model) =>
      model.trim() && !Object.prototype.hasOwnProperty.call(fallbacks, model),
  );

  const handleChange = (field, value) => {
    onChange({ ...config, [field]: value });
  };

  const handleNestedChange = (section, field, value) => {
    const current = config[section] || {};
    onChange({ ...config, [section]: { ...current, [field]: value } });
  };

  // None clears the stored strategy (the org's keys then use the first of
  // its providers by ID); clicking the chosen button again changes nothing.
  const handleStrategyChange = (_, value) => {
    if (!value) return;
    if (value === NO_ROUTING_STRATEGY) {
      const rest = { ...config };
      delete rest.strategy;
      onChange(rest);
      return;
    }
    handleChange("strategy", value);
  };

  // Fallback chain handlers
  const handleFallbackChange = (primaryModel, newFallbacks, oldPrimary) => {
    if (
      !primaryModel.trim() ||
      (primaryModel !== oldPrimary &&
        Object.prototype.hasOwnProperty.call(fallbacks, primaryModel))
    )
      return;
    // Rename in place: a collision must never replace another chain.
    const updated = Object.fromEntries(
      Object.entries(fallbacks).map(([primary, backups]) =>
        primary === oldPrimary
          ? [primaryModel, newFallbacks]
          : [primary, backups],
      ),
    );
    onChange({ ...config, model_fallbacks: updated });
  };

  const handleAddChain = () => {
    if (!unusedPrimary) return;
    onChange({
      ...config,
      model_fallbacks: { ...fallbacks, [unusedPrimary]: [] },
    });
  };

  const handleRemoveChain = (primary) => {
    const updated = { ...fallbacks };
    delete updated[primary];
    onChange({ ...config, model_fallbacks: updated });
    type({ [fallbackField(primary)]: "" });
  };

  const fallbackEntries = Object.entries(fallbacks);
  // The default model, conditional routes, race mode, scheduled completions,
  // access groups and traffic mirroring: stored values this gateway does not
  // run. They are not shown, one line says they are stored, and a save keeps
  // them unchanged (the draft is never cleared of them).
  const stored = storedRoutingOnly(config);

  // Complexity config
  const complexity = config.complexity || {};
  const complexityTiers = complexity.tiers || {};
  const complexityWeights = complexity.weights || {};

  const handleComplexityTierChange = (tierName, field, value) => {
    const tiers = { ...complexityTiers };
    tiers[tierName] = { ...(tiers[tierName] || {}), [field]: value };
    handleNestedChange("complexity", "tiers", tiers);
  };

  const handleAddComplexityTier = () => {
    const tiers = { ...complexityTiers };
    let index = 1;
    while (Object.prototype.hasOwnProperty.call(tiers, `tier_${index}`))
      index += 1;
    const name = `tier_${index}`;
    tiers[name] = { max_score: 50, model: "", provider: "" };
    handleNestedChange("complexity", "tiers", tiers);
  };

  const handleRemoveComplexityTier = (name) => {
    requestRemoval(`Complexity tier ${name}`, () => {
      const tiers = { ...complexityTiers };
      delete tiers[name];
      handleNestedChange("complexity", "tiers", tiers);
    });
  };

  // Adaptive config
  const adaptive = config.adaptive || {};
  const signalWeights = adaptive.signal_weights || adaptive.signalWeights || {};

  // Provider lock config
  const storedLock = config.provider_lock || config.providerLock;
  const dataPolicy = config.data_policy || config.dataPolicy;
  const providerLock = storedLock || {};
  const rulesOnAllEndpoints =
    config.provider_rules_all_endpoints ?? config.providerRulesAllEndpoints;

  // An organization's first provider rule holds on every endpoint. A stored
  // rule keeps the reach it has.
  const handleProviderLockSwitch = (enabled) => {
    const next = { ...config, provider_lock: { ...storedLock, enabled } };
    if (enabled && !storedLock && !dataPolicy && rulesOnAllEndpoints == null) {
      next.provider_rules_all_endpoints = true;
    }
    onChange(next);
  };

  // ---------- Provider lock list handlers ----------
  const [typed, type] = useTyped(editorTyped, onTypedChange);
  const newAllowed = typed.allowedProvider ?? "";
  const newDenied = typed.deniedProvider ?? "";

  const handleAddToList = (listField, value, field) => {
    if (!value.trim()) return;
    const current = providerLock[listField] || [];
    if (!current.includes(value.trim())) {
      handleNestedChange("provider_lock", listField, [
        ...current,
        value.trim(),
      ]);
    }
    type({ [field]: "" });
  };

  const handleRemoveFromList = (listField, idx) => {
    requestRemoval(
      `Provider ${providerLock[listField]?.[idx]} from ${listField}`,
      () => {
        const current = [...(providerLock[listField] || [])];
        current.splice(idx, 1);
        handleNestedChange("provider_lock", listField, current);
      },
    );
  };

  // Circuit breaker config
  const circuitBreaker = config.circuit_breaker || config.circuitBreaker || {};
  const newCBStatusCode = typed.breakerCode ?? "";

  const handleAddCBStatusCode = () => {
    const code = statusCode(newCBStatusCode);
    if (code === null) return;
    const current =
      circuitBreaker.on_status_codes || circuitBreaker.onStatusCodes || [];
    if (!current.includes(code)) {
      handleNestedChange("circuit_breaker", "on_status_codes", [
        ...current,
        code,
      ]);
    }
    type({ breakerCode: "" });
  };

  const handleRemoveCBStatusCode = (idx) => {
    requestRemoval(
      `Circuit breaker status code ${(circuitBreaker.on_status_codes || circuitBreaker.onStatusCodes || [])[idx]}`,
      () => {
        const current = [
          ...(circuitBreaker.on_status_codes ||
            circuitBreaker.onStatusCodes ||
            []),
        ];
        current.splice(idx, 1);
        handleNestedChange("circuit_breaker", "on_status_codes", current);
      },
    );
  };

  // Retry config
  const retryConfig = config.retry || {};
  const newRetryStatusCode = typed.retryCode ?? "";

  const handleAddRetryStatusCode = () => {
    const code = statusCode(newRetryStatusCode);
    if (code === null) return;
    const current =
      retryConfig.on_status_codes || retryConfig.onStatusCodes || [];
    if (!current.includes(code)) {
      handleNestedChange("retry", "on_status_codes", [...current, code]);
    }
    type({ retryCode: "" });
  };

  const handleRemoveRetryStatusCode = (idx) => {
    requestRemoval(
      `Retry status code ${(retryConfig.on_status_codes || retryConfig.onStatusCodes || [])[idx]}`,
      () => {
        const current = [
          ...(retryConfig.on_status_codes || retryConfig.onStatusCodes || []),
        ];
        current.splice(idx, 1);
        handleNestedChange("retry", "on_status_codes", current);
      },
    );
  };

  // Model timeouts config
  const modelTimeouts = config.model_timeouts || config.modelTimeouts || {};
  const newTimeoutModel = typed.timeoutModel ?? "";
  const timeoutModels = useOfferedModels(availableModels, newTimeoutModel, () =>
    type({ timeoutModel: "" }),
  );
  const newTimeoutValue = typed.timeout ?? "";
  const timeoutUnreadable =
    newTimeoutValue.trim() !== "" && !isModelTimeout(newTimeoutValue);

  const handleAddModelTimeout = () => {
    if (!newTimeoutModel.trim() || !isModelTimeout(newTimeoutValue)) return;
    const updated = {
      ...modelTimeouts,
      [newTimeoutModel.trim()]: newTimeoutValue.trim(),
    };
    handleChange("model_timeouts", updated);
    type({ timeoutModel: "", timeout: "" });
  };

  const handleRemoveModelTimeout = (model) => {
    requestRemoval(`Model timeout ${model}`, () => {
      const updated = { ...modelTimeouts };
      delete updated[model];
      handleChange("model_timeouts", updated);
    });
  };

  return (
    <Stack spacing={2}>
      {confirmation}
      {/* ===================== BASIC STRATEGY ===================== */}
      <ConfigSection
        title="Routing strategy"
        subtitle="How requests are spread across your providers that serve a model"
        icon="solar:transfer-horizontal-linear"
        defaultOpen
      >
        <ToggleButtonGroup
          value={routingStrategyChoice(config)}
          exclusive
          onChange={handleStrategyChange}
          size="small"
          sx={{ mb: 2, flexWrap: "wrap" }}
        >
          {ROUTING_STRATEGY_CHOICES.map((s) => (
            <ToggleButton key={s.value} value={s.value}>
              {s.label}
            </ToggleButton>
          ))}
        </ToggleButtonGroup>

        <Stack direction="row" spacing={2} alignItems="center" flexWrap="wrap">
          <FormControlLabel
            control={
              <Switch
                size="small"
                inputProps={{ "aria-label": "Fallback enabled" }}
                checked={fallbackChainsOn(config)}
                onChange={(e) =>
                  handleChange("fallback_enabled", e.target.checked)
                }
              />
            }
            label={<Typography variant="body2">Fallback enabled</Typography>}
          />
          <Typography variant="caption" color="text.secondary">
            Until you turn it on or off, fallback chains run whenever one
            exists.{" "}
            {managedOffered
              ? "For your organization's API keys, strategy, retry, provider failover and circuit breakers use only your own providers; a model fallback can go to a Future AGI model after your organization turns Future AGI credits on."
              : "For your organization's API keys, strategy, retry, provider failover, circuit breakers and model fallbacks use only your own providers."}
          </Typography>
        </Stack>
      </ConfigSection>

      {/* ===================== FALLBACK CHAINS ===================== */}
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="center"
        flexWrap="wrap"
        useFlexGap
        gap={1}
      >
        <Typography typography="m3" component="h3">
          Model fallback chains
        </Typography>
        <Button
          size="small"
          variant="outlined"
          startIcon={<Iconify icon="solar:add-linear" width={16} />}
          onClick={handleAddChain}
          disabled={!unusedPrimary}
        >
          Add fallback chain
        </Button>
      </Stack>
      {!unusedPrimary && (
        <Typography variant="caption" color="text.secondary">
          {availableModels.length
            ? "Every available model already has a chain. Edit an existing chain or remove one to use its primary."
            : "No available primary models. Check your provider models before adding a chain."}
        </Typography>
      )}

      {fallbackEntries.length === 0 ? (
        <Typography typography="s1" color="text.secondary">
          No fallback chains configured. Add one to define model fallback
          behavior.
        </Typography>
      ) : (
        <Typography typography="s1" color="text.secondary">
          Choose a model as New fallback. It is saved at the end of its chain;
          select Add fallback to choose one more.
        </Typography>
      )}

      {fallbackEntries.map(([primary, fbs]) => (
        <FallbackChainEditor
          key={primary}
          primaryModel={primary}
          fallbacks={fbs}
          models={availableModels}
          usedPrimaries={Object.keys(fallbacks)}
          onChange={(newPrimary, newFbs) =>
            handleFallbackChange(newPrimary, newFbs, primary)
          }
          onRemoveChain={() => handleRemoveChain(primary)}
          typed={editorTyped}
          onTypedChange={onTypedChange}
        />
      ))}

      <Divider sx={{ my: 1 }} />
      <Typography typography="m3" component="h3">
        Advanced routing
      </Typography>

      {/* ===================== COMPLEXITY ROUTING ===================== */}
      <ConfigSection
        title="Complexity routing"
        subtitle="Route prompts to different models based on estimated complexity"
        icon="solar:chart-2-linear"
      >
        <Stack spacing={2}>
          <FormControlLabel
            control={
              <Switch
                size="small"
                checked={complexity.enabled || false}
                onChange={(e) =>
                  handleNestedChange("complexity", "enabled", e.target.checked)
                }
              />
            }
            label={
              <Typography variant="body2">Enable complexity routing</Typography>
            }
          />

          {complexity.enabled && (
            <>
              <TextField
                size="small"
                label="Default tier"
                value={complexity.default_tier || complexity.defaultTier || ""}
                onChange={(e) =>
                  handleNestedChange(
                    "complexity",
                    "default_tier",
                    e.target.value,
                  )
                }
                sx={{ maxWidth: 200 }}
                helperText="Fallback tier when score cannot be determined"
              />

              <Typography variant="body2" fontWeight={500}>
                Scoring weights
              </Typography>
              <Stack direction="row" spacing={2} flexWrap="wrap">
                {[
                  "token_count",
                  "vocabulary",
                  "structure",
                  "context_switches",
                ].map((w) => (
                  <TextField
                    key={w}
                    size="small"
                    type="number"
                    label={w.replace(/_/g, " ")}
                    value={complexityWeights[w] ?? ""}
                    onChange={(e) => {
                      const weights = { ...complexityWeights };
                      weights[w] = Number(e.target.value);
                      handleNestedChange("complexity", "weights", weights);
                    }}
                    sx={{ width: 130 }}
                    inputProps={{ step: 0.1, min: 0, max: 1 }}
                  />
                ))}
              </Stack>

              <Stack
                direction="row"
                justifyContent="space-between"
                alignItems="center"
              >
                <Typography variant="body2" fontWeight={500}>
                  Tiers
                </Typography>
                <Button
                  variant="outlined"
                  size="small"
                  onClick={handleAddComplexityTier}
                  startIcon={<Iconify icon="solar:add-linear" width={14} />}
                >
                  Add tier
                </Button>
              </Stack>

              {Object.entries(complexityTiers).map(([name, tier]) => (
                <Section
                  key={name}
                  variant="panel"
                  className="MuiCard-root"
                  sx={{ p: 1.5 }}
                >
                  <Stack
                    direction="row"
                    spacing={1.5}
                    alignItems="center"
                    flexWrap="wrap"
                    sx={fieldRowSx}
                  >
                    <Chip label={name} size="small" variant="outlined" />
                    <TextField
                      size="small"
                      type="number"
                      label="Max score"
                      value={tier.max_score ?? tier.maxScore ?? ""}
                      onChange={(e) =>
                        handleComplexityTierChange(
                          name,
                          "max_score",
                          Number(e.target.value),
                        )
                      }
                      sx={{ width: 100 }}
                    />
                    <TextField
                      select
                      size="small"
                      label="Model"
                      value={tier.model || ""}
                      onChange={(e) =>
                        handleComplexityTierChange(
                          name,
                          "model",
                          e.target.value,
                        )
                      }
                      sx={{ minWidth: 180 }}
                    >
                      {availableModels.map((m) => (
                        <MenuItem key={m} value={m}>
                          {m}
                        </MenuItem>
                      ))}
                    </TextField>
                    <TextField
                      size="small"
                      label="Provider"
                      value={tier.provider || ""}
                      onChange={(e) =>
                        handleComplexityTierChange(
                          name,
                          "provider",
                          e.target.value,
                        )
                      }
                      sx={{ width: 140 }}
                    />
                    <IconButton
                      size="small"
                      aria-label={`Remove complexity tier ${name}`}
                      onClick={() => handleRemoveComplexityTier(name)}
                    >
                      <Iconify
                        icon="solar:trash-bin-trash-linear"
                        width={16}
                        color="text.secondary"
                      />
                    </IconButton>
                  </Stack>
                </Section>
              ))}
            </>
          )}
        </Stack>
      </ConfigSection>

      {/* ===================== ADAPTIVE ROUTING ===================== */}
      <ConfigSection
        title="Adaptive routing"
        subtitle="Automatically adjust provider weights based on real-time performance"
        icon="solar:stars-minimalistic-linear"
      >
        <Stack spacing={2}>
          <FormControlLabel
            control={
              <Switch
                size="small"
                checked={adaptive.enabled || false}
                onChange={(e) =>
                  handleNestedChange("adaptive", "enabled", e.target.checked)
                }
              />
            }
            label={
              <Typography variant="body2">Enable adaptive routing</Typography>
            }
          />

          {adaptive.enabled && (
            <>
              <Stack direction="row" spacing={2} flexWrap="wrap">
                <TextField
                  size="small"
                  type="number"
                  label="Learning requests"
                  value={
                    adaptive.learning_requests ??
                    adaptive.learningRequests ??
                    100
                  }
                  onChange={(e) =>
                    handleNestedChange(
                      "adaptive",
                      "learning_requests",
                      Number(e.target.value),
                    )
                  }
                  sx={{ width: 150 }}
                  helperText="Warmup requests"
                />
                <TextField
                  size="small"
                  label="Update interval"
                  value={
                    adaptive.update_interval ?? adaptive.updateInterval ?? "30s"
                  }
                  onChange={(e) =>
                    handleNestedChange(
                      "adaptive",
                      "update_interval",
                      e.target.value,
                    )
                  }
                  sx={{ width: 140 }}
                  helperText="e.g. 30s, 1m"
                />
                <TextField
                  size="small"
                  type="number"
                  label="Smoothing factor"
                  value={
                    adaptive.smoothing_factor ?? adaptive.smoothingFactor ?? 0.3
                  }
                  onChange={(e) =>
                    handleNestedChange(
                      "adaptive",
                      "smoothing_factor",
                      Number(e.target.value),
                    )
                  }
                  sx={{ width: 150 }}
                  inputProps={{ step: 0.05, min: 0, max: 1 }}
                />
                <TextField
                  size="small"
                  type="number"
                  label="Min weight"
                  value={adaptive.min_weight ?? adaptive.minWeight ?? 0.05}
                  onChange={(e) =>
                    handleNestedChange(
                      "adaptive",
                      "min_weight",
                      Number(e.target.value),
                    )
                  }
                  sx={{ width: 120 }}
                  inputProps={{ step: 0.01, min: 0, max: 1 }}
                />
              </Stack>

              <Typography variant="body2" fontWeight={500}>
                Signal weights
              </Typography>
              <Typography variant="caption" color="text.secondary">
                How much each performance signal contributes to scoring (0-1)
              </Typography>
              <Stack direction="row" spacing={3} sx={{ px: 1 }}>
                {[
                  { key: "latency", label: "Latency", defaultVal: 0.4 },
                  { key: "error_rate", label: "Error rate", defaultVal: 0.4 },
                  { key: "cost", label: "Cost", defaultVal: 0.2 },
                ].map(({ key, label, defaultVal }) => (
                  <Stack key={key} sx={{ flex: 1 }}>
                    <Typography variant="caption" gutterBottom>
                      {label}:{" "}
                      {Number(signalWeights[key] ?? defaultVal).toFixed(2)}
                    </Typography>
                    <Slider
                      size="small"
                      aria-label={`${label} weight`}
                      value={Number(signalWeights[key] ?? defaultVal)}
                      min={0}
                      max={1}
                      step={0.05}
                      onChange={(_, val) => {
                        const sw = { ...signalWeights, [key]: val };
                        handleNestedChange("adaptive", "signal_weights", sw);
                      }}
                    />
                  </Stack>
                ))}
              </Stack>
            </>
          )}
        </Stack>
      </ConfigSection>

      {/* ===================== PROVIDER LOCKING ===================== */}
      <ConfigSection
        title="Provider locking"
        subtitle="Restrict which providers can be used for requests"
        icon="solar:lock-linear"
      >
        <Stack spacing={2}>
          <FormControlLabel
            control={
              <Switch
                size="small"
                checked={providerLock.enabled || false}
                onChange={(e) => handleProviderLockSwitch(e.target.checked)}
              />
            }
            label={
              <Typography variant="body2">Enable provider locking</Typography>
            }
          />

          {(providerLock.enabled || dataPolicy) && (
            <>
              <FormControlLabel
                control={
                  <Switch
                    size="small"
                    checked={rulesOnAllEndpoints || false}
                    onChange={(e) =>
                      handleChange(
                        "provider_rules_all_endpoints",
                        e.target.checked,
                      )
                    }
                  />
                }
                label={
                  <Typography variant="body2">
                    Also apply to embeddings, images, audio and all other
                    endpoints
                  </Typography>
                }
              />
              <Typography variant="caption" color="text.secondary">
                {PROVIDER_RULES_REACH_NOTE}
              </Typography>
            </>
          )}

          {providerLock.enabled && (
            <>
              {/* Allowed providers */}
              <Typography variant="body2" fontWeight={500}>
                Allowed providers
              </Typography>
              <Typography variant="caption" color="text.secondary">
                Only these providers will be used. Leave empty to allow all.
              </Typography>
              <Stack direction="row" spacing={1} flexWrap="wrap">
                {(
                  providerLock.allowed_providers ||
                  providerLock.allowedProviders ||
                  []
                ).map((p, i) => (
                  <Chip
                    key={i}
                    label={p}
                    size="small"
                    variant="outlined"
                    onDelete={() =>
                      handleRemoveFromList("allowed_providers", i)
                    }
                  />
                ))}
              </Stack>
              <Stack
                direction="row"
                spacing={1}
                alignItems="center"
                sx={fieldRowSx}
              >
                <TextField
                  size="small"
                  label="Provider name"
                  value={newAllowed}
                  onChange={(e) => type({ allowedProvider: e.target.value })}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      e.preventDefault();
                      handleAddToList(
                        "allowed_providers",
                        newAllowed,
                        "allowedProvider",
                      );
                    }
                  }}
                  sx={{ width: 200 }}
                />
                <Button
                  size="small"
                  variant="outlined"
                  onClick={() =>
                    handleAddToList(
                      "allowed_providers",
                      newAllowed,
                      "allowedProvider",
                    )
                  }
                >
                  Add
                </Button>
              </Stack>

              <Divider />

              {/* Denied providers */}
              <Typography variant="body2" fontWeight={500}>
                Denied providers
              </Typography>
              <Typography variant="caption" color="text.secondary">
                These providers will never be used, even if in the allowed list.
              </Typography>
              <Stack direction="row" spacing={1} flexWrap="wrap">
                {(
                  providerLock.deny_providers ||
                  providerLock.denyProviders ||
                  []
                ).map((p, i) => (
                  <Chip
                    key={i}
                    label={p}
                    size="small"
                    variant="outlined"
                    onDelete={() => handleRemoveFromList("deny_providers", i)}
                  />
                ))}
              </Stack>
              <Stack
                direction="row"
                spacing={1}
                alignItems="center"
                sx={fieldRowSx}
              >
                <TextField
                  size="small"
                  label="Provider name"
                  value={newDenied}
                  onChange={(e) => type({ deniedProvider: e.target.value })}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      e.preventDefault();
                      handleAddToList(
                        "deny_providers",
                        newDenied,
                        "deniedProvider",
                      );
                    }
                  }}
                  sx={{ width: 200 }}
                />
                <Button
                  size="small"
                  variant="outlined"
                  onClick={() =>
                    handleAddToList(
                      "deny_providers",
                      newDenied,
                      "deniedProvider",
                    )
                  }
                >
                  Add
                </Button>
              </Stack>
            </>
          )}
        </Stack>
      </ConfigSection>

      <Divider sx={{ my: 1 }} />
      <Typography typography="m3" component="h3">
        Reliability and advanced
      </Typography>

      {/* ===================== CIRCUIT BREAKER ===================== */}
      <ConfigSection
        title="Circuit breaker"
        subtitle="Automatically stop sending requests to failing providers"
        icon="solar:bolt-linear"
      >
        <Stack spacing={2}>
          <FormControlLabel
            control={
              <Switch
                size="small"
                checked={circuitBreaker.enabled || false}
                onChange={(e) =>
                  handleNestedChange(
                    "circuit_breaker",
                    "enabled",
                    e.target.checked,
                  )
                }
              />
            }
            label={
              <Typography variant="body2">Enable circuit breaker</Typography>
            }
          />
          <Typography typography="s2" color="text.secondary">
            {PROVIDER_LOCK_FAILOVER_NOTE}
          </Typography>

          {circuitBreaker.enabled && (
            <>
              <Stack direction="row" spacing={2} flexWrap="wrap">
                <TextField
                  size="small"
                  type="number"
                  label="Failure threshold"
                  value={
                    circuitBreaker.failure_threshold ??
                    circuitBreaker.failureThreshold ??
                    5
                  }
                  onChange={(e) =>
                    handleNestedChange(
                      "circuit_breaker",
                      "failure_threshold",
                      Number(e.target.value),
                    )
                  }
                  sx={{ width: 150 }}
                  {...fieldProblem(
                    "circuit_breaker.failure_threshold",
                    "Failures to open circuit",
                  )}
                />
                <TextField
                  size="small"
                  type="number"
                  label="Success threshold"
                  value={
                    circuitBreaker.success_threshold ??
                    circuitBreaker.successThreshold ??
                    2
                  }
                  onChange={(e) =>
                    handleNestedChange(
                      "circuit_breaker",
                      "success_threshold",
                      Number(e.target.value),
                    )
                  }
                  sx={{ width: 150 }}
                  {...fieldProblem(
                    "circuit_breaker.success_threshold",
                    "Successes to close circuit",
                  )}
                />
                <TextField
                  size="small"
                  label="Cooldown"
                  value={circuitBreaker.cooldown || "30s"}
                  onChange={(e) =>
                    handleNestedChange(
                      "circuit_breaker",
                      "cooldown",
                      e.target.value,
                    )
                  }
                  sx={{ width: 120 }}
                  {...fieldProblem("circuit_breaker.cooldown", "e.g. 30s, 1m")}
                />
              </Stack>

              <Typography variant="body2" fontWeight={500}>
                Trigger on status codes
              </Typography>
              <Stack direction="row" spacing={0.5} flexWrap="wrap">
                {(
                  circuitBreaker.on_status_codes ||
                  circuitBreaker.onStatusCodes ||
                  []
                ).map((code, i) => (
                  <Chip
                    key={i}
                    label={code}
                    size="small"
                    variant="outlined"
                    onDelete={() => handleRemoveCBStatusCode(i)}
                  />
                ))}
              </Stack>
              <Stack
                direction="row"
                spacing={1}
                alignItems="flex-start"
                useFlexGap
              >
                <TextField
                  size="small"
                  label="Status code"
                  {...statusCodeProps(newCBStatusCode, "e.g. 429")}
                  value={newCBStatusCode}
                  onChange={(e) => type({ breakerCode: e.target.value })}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      e.preventDefault();
                      handleAddCBStatusCode();
                    }
                  }}
                  sx={{ width: 180 }}
                />
                <Box sx={atFieldSx}>
                  <Button
                    size="small"
                    variant="outlined"
                    onClick={handleAddCBStatusCode}
                  >
                    Add
                  </Button>
                </Box>
              </Stack>
            </>
          )}
        </Stack>
      </ConfigSection>

      {/* ===================== RETRY CONFIG ===================== */}
      <ConfigSection
        title="Retry configuration"
        subtitle="Automatically retry failed requests with exponential backoff"
        icon="solar:refresh-linear"
      >
        <Stack spacing={2}>
          <FormControlLabel
            control={
              <Switch
                size="small"
                checked={retryConfig.enabled || false}
                onChange={(e) =>
                  handleNestedChange("retry", "enabled", e.target.checked)
                }
              />
            }
            label={<Typography variant="body2">Enable retries</Typography>}
          />

          {retryConfig.enabled && (
            <>
              <Stack direction="row" spacing={2} flexWrap="wrap">
                <TextField
                  size="small"
                  type="number"
                  label="Max retries"
                  {...fieldProblem("retry.max_retries")}
                  value={
                    retryConfig.max_retries ??
                    retryConfig.maxRetries ??
                    RETRY_DEFAULTS.maxRetries
                  }
                  onChange={(e) =>
                    handleNestedChange(
                      "retry",
                      "max_retries",
                      Number(e.target.value),
                    )
                  }
                  sx={{ width: 120 }}
                  inputProps={{ min: 1, max: 10 }}
                />
                <TextField
                  size="small"
                  label="Initial delay"
                  value={
                    retryConfig.initial_delay ??
                    retryConfig.initialDelay ??
                    RETRY_DEFAULTS.initialDelay
                  }
                  onChange={(e) =>
                    handleNestedChange("retry", "initial_delay", e.target.value)
                  }
                  sx={{ width: 130 }}
                  {...fieldProblem("retry.initial_delay", "e.g. 500ms, 1s")}
                />
                <TextField
                  size="small"
                  label="Max delay"
                  value={
                    retryConfig.max_delay ??
                    retryConfig.maxDelay ??
                    RETRY_DEFAULTS.maxDelay
                  }
                  onChange={(e) =>
                    handleNestedChange("retry", "max_delay", e.target.value)
                  }
                  sx={{ width: 120 }}
                  {...fieldProblem("retry.max_delay", "e.g. 30s, 1m")}
                />
                <TextField
                  size="small"
                  type="number"
                  label="Multiplier"
                  value={retryConfig.multiplier ?? RETRY_DEFAULTS.multiplier}
                  onChange={(e) =>
                    handleNestedChange(
                      "retry",
                      "multiplier",
                      Number(e.target.value),
                    )
                  }
                  sx={{ width: 120 }}
                  inputProps={{ step: 0.5, min: 1 }}
                  {...fieldProblem("retry.multiplier", "Backoff factor")}
                />
              </Stack>

              <FormControlLabel
                control={
                  <Switch
                    size="small"
                    checked={retryOnTimeout(config)}
                    onChange={(e) =>
                      handleNestedChange(
                        "retry",
                        "on_timeout",
                        e.target.checked,
                      )
                    }
                  />
                }
                label={
                  <Typography variant="body2">Retry on timeout</Typography>
                }
              />

              <Typography variant="body2" fontWeight={500}>
                Retry on status codes
              </Typography>
              <Stack direction="row" spacing={0.5} flexWrap="wrap">
                {(
                  retryConfig.on_status_codes ||
                  retryConfig.onStatusCodes ||
                  []
                ).map((code, i) => (
                  <Chip
                    key={i}
                    label={code}
                    size="small"
                    variant="outlined"
                    onDelete={() => handleRemoveRetryStatusCode(i)}
                  />
                ))}
              </Stack>
              <Stack
                direction="row"
                spacing={1}
                alignItems="flex-start"
                useFlexGap
              >
                <TextField
                  size="small"
                  label="Status code"
                  {...statusCodeProps(newRetryStatusCode, "e.g. 429, 500")}
                  value={newRetryStatusCode}
                  onChange={(e) => type({ retryCode: e.target.value })}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      e.preventDefault();
                      handleAddRetryStatusCode();
                    }
                  }}
                  sx={{ width: 200 }}
                />
                <Box sx={atFieldSx}>
                  <Button
                    size="small"
                    variant="outlined"
                    onClick={handleAddRetryStatusCode}
                  >
                    Add
                  </Button>
                </Box>
              </Stack>
            </>
          )}
        </Stack>
      </ConfigSection>

      {/* ===================== MODEL TIMEOUTS ===================== */}
      <ConfigSection
        title="Model timeouts"
        subtitle="Set per-model request timeout overrides"
        icon="solar:clock-circle-linear"
      >
        <Stack spacing={2}>
          <Typography typography="s1" color="text.secondary">
            Override the request timeout for models that need longer, such as
            vision or code generation. The shortest limit wins: a
            provider&apos;s own timeout and this gateway&apos;s maximum still
            apply.
          </Typography>

          {Object.keys(modelTimeouts).length === 0 && (
            <Typography variant="body2" color="text.secondary">
              No model-specific timeouts. All models use the default timeout.
            </Typography>
          )}

          {Object.entries(modelTimeouts).map(([model, timeout]) => (
            <Stack key={model} spacing={0.5}>
              <Stack direction="row" spacing={1.5} alignItems="center">
                <Chip label={model} size="small" variant="outlined" />
                <Typography variant="body2" color="text.secondary">
                  {timeout}
                </Typography>
                <IconButton
                  size="small"
                  aria-label={`Remove model timeout ${model}`}
                  onClick={() => handleRemoveModelTimeout(model)}
                >
                  <Iconify
                    icon="solar:trash-bin-trash-linear"
                    width={16}
                    color="text.secondary"
                  />
                </IconButton>
              </Stack>
              {lowerTimeoutLimits(model, timeout, gatewayConfig).map((text) => (
                <Typography key={text} typography="s2" color="warning.dark">
                  {text}
                </Typography>
              ))}
            </Stack>
          ))}

          <Stack direction="row" spacing={1} alignItems="flex-start" useFlexGap>
            <TextField
              select
              size="small"
              label="Model"
              value={
                timeoutModels.includes(newTimeoutModel) ? newTimeoutModel : ""
              }
              onChange={(e) => type({ timeoutModel: e.target.value })}
              sx={{ minWidth: 200 }}
            >
              <MenuItem value="">None</MenuItem>
              {timeoutModels.map((m) => (
                <MenuItem key={m} value={m}>
                  {m}
                </MenuItem>
              ))}
            </TextField>
            <TextField
              size="small"
              label="Timeout"
              error={timeoutUnreadable}
              helperText={timeoutUnreadable ? "Use 60s or 2m" : "e.g. 60s, 2m"}
              value={newTimeoutValue}
              onChange={(e) => type({ timeout: e.target.value })}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  e.preventDefault();
                  handleAddModelTimeout();
                }
              }}
              sx={{ width: 120 }}
            />
            <Box sx={atFieldSx}>
              <Button
                size="small"
                variant="outlined"
                onClick={handleAddModelTimeout}
              >
                Add
              </Button>
            </Box>
          </Stack>
        </Stack>
      </ConfigSection>

      {stored.rows.length > 0 && (
        <Typography
          typography="s2"
          color="text.secondary"
          data-testid="routing-stored-not-run"
        >
          This config also stores routing settings this gateway doesn&apos;t run
          (default model, conditional or scheduled routes, race mode); saving
          keeps them.
        </Typography>
      )}
    </Stack>
  );
};

export default RoutingConfigTab;
