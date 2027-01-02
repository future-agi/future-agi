/* eslint-disable react/prop-types */
import React, { useState, useEffect } from "react";
import {
  DialogTitle,
  DialogContent,
  DialogActions,
  Button,
  TextField,
  Stack,
  MenuItem,
  Slider,
  Typography,
  FormControlLabel,
  Switch,
  Autocomplete,
  Chip,
  Alert,
  Divider,
  CircularProgress,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";

import axios, { endpoints } from "src/utils/axios";
import { logger } from "src/utils/logger";
import {
  MASK_ACTION_WARNING,
  actionChoicesText,
  isCloudFutureAgiBaseUrl,
  isSelfHostedOrigin,
  builtinConfigHelp,
  checkActionsFor,
  hasBuiltinConfigEditor,
  keywordConfigErrors,
  keywordConfigNeedsJson,
  selectedConfigErrors,
} from "./guardrailChecks";
import {
  PROVIDER_CREDENTIAL_KEYS,
  missingRequiredFieldErrors,
  scoresOneOnMatch,
} from "../guardrails/catalog";
import { RUNS_AS_LOG, actionHelp } from "../guardrails/catalog/actions";
import {
  parseLineList,
  parseTopicList,
  topicListToText,
} from "../guardrails/catalog/form-model";
import { SwitchField } from "../guardrails/rules/CheckFields";
import { smallFieldSx } from "../components/frame/fieldRow";

const CREDENTIAL_MASK = "\u2022\u2022\u2022\u2022\u2022\u2022\u2022\u2022";
const CREDENTIAL_KEYS = PROVIDER_CREDENTIAL_KEYS;

const parseMultilineList = (value) => {
  if (Array.isArray(value)) return value;
  if (typeof value !== "string") return [];

  const seen = new Set();

  return value
    .split(/\n|,/)
    .map((item) => item.trim())
    .filter((item) => item.length > 0)
    .filter((item) => {
      if (seen.has(item)) return false;
      seen.add(item);
      return true;
    });
};

const GuardrailCheckDialog = ({
  open,
  onClose,
  onSave,
  checkName,
  initialData,
  providerMeta,
  absentAction = "block",
  absentThreshold = 0.8,
  keywordPolicyEditor = false,
  keywordPolicyActive = true,
  selectedPolicyEditor = false,
  selectedPolicyActive = true,
}) => {
  const policyEditor = selectedPolicyEditor || keywordPolicyEditor;
  const policyActive = selectedPolicyEditor
    ? selectedPolicyActive
    : keywordPolicyActive;
  const editPolicyKeyword = policyEditor && checkName === "keyword-blocklist";
  const editPolicyBuiltin = policyEditor && hasBuiltinConfigEditor(checkName);
  const [builtinJson, setBuiltinJson] = useState("{}");
  const [builtinErrors, setBuiltinErrors] = useState({});
  const [fieldErrors, setFieldErrors] = useState({});
  const [keywordConfig, setKeywordConfig] = useState({});
  const [keywordJson, setKeywordJson] = useState(null);
  const [keywordErrors, setKeywordErrors] = useState({});
  const [form, setForm] = useState({
    enabled: true,
    action: "block",
    confidence_threshold: 0.8,
  });
  const [actionRefused, setActionRefused] = useState(false);
  const [providerFields, setProviderFields] = useState({});
  // Track which credential fields had existing values (to avoid overwriting with mask)
  const [maskedCredentials, setMaskedCredentials] = useState({});
  // Async options cache for async-select fields
  const [asyncOptions, setAsyncOptions] = useState({});
  const [asyncLoading, setAsyncLoading] = useState({});

  useEffect(() => {
    if (!open) return;

    setActionRefused(false);

    if (editPolicyBuiltin) {
      const config = initialData?.config;
      setBuiltinJson(
        JSON.stringify(config === undefined ? {} : config, null, 2),
      );
      setBuiltinErrors({});
    }

    if (editPolicyKeyword) {
      const config = initialData?.config;
      setKeywordConfig(config === undefined ? {} : config);
      setKeywordJson(
        keywordConfigNeedsJson(config) ? JSON.stringify(config, null, 2) : null,
      );
      setKeywordErrors({});
    }

    setFieldErrors({});
    if (initialData) {
      setForm({
        enabled: initialData.enabled !== false,
        action: initialData.action || absentAction,
        confidence_threshold:
          initialData.confidence_threshold ??
          initialData.confidenceThreshold ??
          absentThreshold,
      });

      // Extract provider-specific fields from initialData (check both top-level and config sub-object)
      if (providerMeta?.fields) {
        const pf = {};
        const mc = {};
        const cfgObj = initialData.config || {};
        providerMeta.fields.forEach(({ key, defaultValue, type, aliases }) => {
          const val = initialData[key] ?? cfgObj[key];
          if (CREDENTIAL_KEYS.has(key) && val) {
            pf[key] = CREDENTIAL_MASK;
            mc[key] = val; // remember original
          } else if (type === "switch") {
            // Never the default: that is for a new check, and this one runs
            // without it (guardrails/catalog/form-model.js).
            pf[key] = val === true;
          } else if (type === "multiline-list" || type === "line-list") {
            const listValue = Array.isArray(val)
              ? val.join("\n")
              : defaultValue ?? "";
            pf[key] = listValue;
          } else if (type === "topic-list") {
            pf[key] = topicListToText(val);
          } else if (aliases && Array.isArray(val)) {
            // Values saved under an alias load as their option, once each.
            pf[key] = [
              ...new Set(
                val.map((v) => (Object.hasOwn(aliases, v) ? aliases[v] : v)),
              ),
            ];
          } else if (type === "multiselect" || type === "async-multiselect") {
            pf[key] = Array.isArray(val) ? val : [];
          } else if (val !== undefined && val !== "") {
            pf[key] = val;
          } else {
            pf[key] = defaultValue ?? "";
          }
        });
        setProviderFields(pf);
        setMaskedCredentials(mc);
      } else {
        setProviderFields({});
        setMaskedCredentials({});
      }
    } else {
      setForm({ enabled: true, action: "block", confidence_threshold: 0.8 });
      // Set defaults for provider fields
      if (providerMeta?.fields) {
        const pf = {};
        providerMeta.fields.forEach(({ key, defaultValue, type }) => {
          if (type === "multiselect" || type === "async-multiselect") {
            pf[key] = Array.isArray(defaultValue) ? defaultValue : [];
          } else {
            pf[key] = defaultValue ?? "";
          }
        });
        setProviderFields(pf);
      } else {
        setProviderFields({});
      }
      setMaskedCredentials({});
    }
  }, [
    open,
    initialData,
    providerMeta,
    absentAction,
    absentThreshold,
    editPolicyKeyword,
    editPolicyBuiltin,
  ]);

  // Fetch async options for async-select fields when dialog opens
  useEffect(() => {
    if (!open || !providerMeta?.fields) return;

    providerMeta.fields.forEach((field) => {
      if (
        !["async-select", "async-multiselect"].includes(field.type) ||
        !field.fetchKey
      )
        return;
      if (asyncOptions[field.fetchKey]) return; // already fetched

      setAsyncLoading((prev) => ({ ...prev, [field.fetchKey]: true }));

      const fetchOptions = async () => {
        try {
          const url = endpoints.gateway[field.fetchKey];
          const { data } = await axios.get(url);
          const options = (data.result || data.data || data || []).map((t) => ({
            value: String(t.evalId ?? t.eval_id ?? t.id ?? t.value),
            label: t.name || t.label || String(t.evalId ?? t.eval_id ?? t.id),
          }));
          setAsyncOptions((prev) => ({ ...prev, [field.fetchKey]: options }));
        } catch (err) {
          logger.warn(`Failed to fetch ${field.fetchKey}:`, err);
          setAsyncOptions((prev) => ({ ...prev, [field.fetchKey]: [] }));
        } finally {
          setAsyncLoading((prev) => ({ ...prev, [field.fetchKey]: false }));
        }
      };
      fetchOptions();
    });
  }, [open, providerMeta, asyncOptions]);

  const handleFieldChange = (key, value) => {
    setProviderFields((prev) => ({ ...prev, [key]: value }));
    if (fieldErrors[key]) {
      setFieldErrors((prev) => {
        const next = { ...prev };
        delete next[key];
        return next;
      });
    }
    // If user edits a masked credential field, clear the mask tracking
    if (maskedCredentials[key] && value !== CREDENTIAL_MASK) {
      setMaskedCredentials((prev) => {
        const next = { ...prev };
        delete next[key];
        return next;
      });
    }
  };

  const handleSave = () => {
    // Policies accept only the actions the gateway runs. A saved Mask is not
    // replaced silently: the operator chooses its replacement.
    if (policyEditor && !checkActionsFor(checkName).includes(form.action)) {
      setActionRefused(true);
      return;
    }

    const hadAction = Boolean(initialData?.action);
    const hadThreshold =
      initialData?.confidence_threshold !== undefined ||
      initialData?.confidenceThreshold !== undefined;

    const data = {
      enabled: form.enabled,
    };
    if (!initialData || hadAction || form.action !== absentAction) {
      data.action = form.action;
    }
    if (
      !initialData ||
      hadThreshold ||
      form.confidence_threshold !== absentThreshold
    ) {
      data.confidence_threshold = form.confidence_threshold;
    }

    if (editPolicyKeyword) {
      let config = keywordConfig;
      if (keywordJson !== null) {
        try {
          config = JSON.parse(keywordJson);
        } catch {
          setKeywordErrors({
            config: 'Enter valid JSON, for example {"words":["restricted"]}.',
          });
          return;
        }
      }
      const errors =
        form.enabled && policyActive ? keywordConfigErrors(config) : {};
      setKeywordErrors(errors);
      if (Object.keys(errors).length) return;
      data.config = config;
    }

    if (editPolicyBuiltin) {
      let config;
      try {
        config = JSON.parse(builtinJson);
      } catch {
        setBuiltinErrors({
          config: "Enter valid JSON. Original edits are kept for correction.",
        });
        return;
      }
      const errors =
        form.enabled && policyActive
          ? selectedConfigErrors(checkName, config, form.confidence_threshold)
          : {};
      setBuiltinErrors(errors);
      if (Object.keys(errors).length) return;
      data.config = config;
    }

    // Selected policies use lossless config editors; org/provider editors keep
    // their existing field contract without the selected-only strict validation.
    if (providerMeta?.fields && !editPolicyKeyword && !editPolicyBuiltin) {
      const existingConfig =
        initialData?.config &&
        typeof initialData.config === "object" &&
        !Array.isArray(initialData.config)
          ? { ...initialData.config }
          : {};
      const cfg = { ...existingConfig };
      providerMeta.fields.forEach(({ key, type }) => {
        const val = providerFields[key];
        if (
          CREDENTIAL_KEYS.has(key) &&
          val === CREDENTIAL_MASK &&
          maskedCredentials[key]
        ) {
          cfg[key] = maskedCredentials[key];
        } else if (type === "switch") {
          if (val === true) cfg[key] = true;
          else delete cfg[key];
        } else if (type === "multiline-list") {
          const parsed = parseMultilineList(val);
          if (parsed.length > 0) cfg[key] = parsed;
          else delete cfg[key];
        } else if (type === "line-list") {
          const parsed = parseLineList(val);
          if (parsed.length > 0) cfg[key] = parsed;
          else delete cfg[key];
        } else if (type === "topic-list") {
          const parsed = parseTopicList(val);
          if (parsed.length > 0) cfg[key] = parsed;
          else delete cfg[key];
        } else if (type === "multiselect" || type === "async-multiselect") {
          const list = Array.isArray(val) ? val : [];
          if (list.length > 0) cfg[key] = list;
          else delete cfg[key];
        } else if (type === "number") {
          if (val !== undefined && val !== null && val !== "") {
            const num = Number(val);
            if (!Number.isNaN(num)) cfg[key] = num;
          } else {
            delete cfg[key];
          }
        } else if (key === "remediation" && (!val || val === "none")) {
          delete cfg.remediation;
        } else if (val !== undefined && val !== "") {
          cfg[key] = typeof val === "string" ? val.trim() : val;
        } else {
          delete cfg[key];
        }
      });

      if (form.enabled && providerMeta?.provider) {
        const credErrs = missingRequiredFieldErrors(providerMeta, cfg);
        if (Object.keys(credErrs).length > 0) {
          setFieldErrors(credErrs);
          return;
        }
      }
      if (checkName === "input-validation" && form.enabled) {
        const errs = selectedConfigErrors(
          "input-validation",
          cfg,
          form.confidence_threshold,
        );
        if (Object.keys(errs).length > 0) {
          setFieldErrors(errs);
          return;
        }
      }
      setFieldErrors({});
      // An emptied config is sent as {} so the caller's
      // `data.config ?? existing.config` does not restore removed keys
      // (e.g. remediation set back to None).
      if (
        Object.keys(cfg).length > 0 ||
        Object.keys(existingConfig).length > 0
      ) {
        data.config = cfg;
      }
    }

    onSave(checkName, data);
    onClose();
  };

  // Use the label so the title matches the list — deriving it from the slug
  // mangles acronyms ("presidio-pii" -> "Presidio Pii").
  const displayName =
    providerMeta?.label ||
    (checkName || "")
      .replace(/-/g, " ")
      .replace(/\b\w/g, (c) => c.toUpperCase());

  const renderProviderField = (field) => {
    const {
      key,
      label,
      type,
      required,
      options,
      min,
      max,
      step,
      placeholder,
      helperText,
    } = field;
    const value = providerFields[key] ?? "";

    switch (type) {
      case "switch":
        return (
          <SwitchField
            key={key}
            field={field}
            value={value}
            onChange={(next) => handleFieldChange(key, next)}
          />
        );

      case "password":
        return (
          <TextField
            key={key}
            label={label}
            type="password"
            value={value}
            onChange={(e) => handleFieldChange(key, e.target.value)}
            onFocus={() => {
              if (value === CREDENTIAL_MASK) handleFieldChange(key, "");
            }}
            required={required}
            fullWidth
            size="small"
            placeholder={placeholder}
            error={Boolean(fieldErrors[key])}
            helperText={fieldErrors[key] || helperText}
          />
        );

      case "select":
        return (
          <TextField
            key={key}
            select
            label={label}
            value={value || field.defaultValue || ""}
            onChange={(e) => handleFieldChange(key, e.target.value)}
            required={required}
            fullWidth
            size="small"
            helperText={helperText}
          >
            {(options || []).map((opt) => {
              const optValue = typeof opt === "object" ? opt.value : opt;
              const optLabel = typeof opt === "object" ? opt.label : opt;
              return (
                <MenuItem key={optValue} value={optValue}>
                  {optLabel}
                </MenuItem>
              );
            })}
          </TextField>
        );

      case "async-select": {
        const opts = asyncOptions[field.fetchKey] || [];
        const loading = asyncLoading[field.fetchKey] || false;
        return (
          <TextField
            key={key}
            select
            label={label}
            value={value ? String(value) : ""}
            onChange={(e) => handleFieldChange(key, e.target.value)}
            required={required}
            fullWidth
            size="small"
            disabled={loading}
            InputProps={{
              endAdornment: loading ? (
                <CircularProgress size={18} sx={{ mr: 2 }} />
              ) : null,
            }}
          >
            {opts.map((opt) => (
              <MenuItem key={opt.value} value={opt.value}>
                {opt.label}
              </MenuItem>
            ))}
          </TextField>
        );
      }

      case "async-multiselect": {
        const opts = asyncOptions[field.fetchKey] || [];
        const loading = asyncLoading[field.fetchKey] || false;
        const selected = Array.isArray(value) ? value : [];
        // Build a label lookup from value→label
        const labelMap = {};
        opts.forEach((o) => {
          labelMap[o.value] = o.label;
        });
        // Use plain string values for Autocomplete
        const optionValues = opts.map((o) => o.value);
        return (
          <Autocomplete
            key={key}
            multiple
            disableCloseOnSelect
            loading={loading}
            options={optionValues}
            getOptionLabel={(v) => labelMap[v] || v}
            value={selected.filter((v) => optionValues.includes(v))}
            onChange={(_, newVal) => handleFieldChange(key, newVal)}
            renderTags={(vals, getTagProps) =>
              vals.map((v, i) => (
                <Chip
                  key={v}
                  label={labelMap[v] || v}
                  size="small"
                  variant="outlined"
                  {...getTagProps({ index: i })}
                />
              ))
            }
            renderInput={(params) => (
              <TextField
                {...params}
                label={label}
                size="small"
                required={required}
                error={Boolean(fieldErrors[key])}
                helperText={fieldErrors[key] || helperText}
                InputProps={{
                  ...params.InputProps,
                  endAdornment: (
                    <>
                      {loading ? <CircularProgress size={18} /> : null}
                      {params.InputProps.endAdornment}
                    </>
                  ),
                }}
              />
            )}
          />
        );
      }

      case "multiselect":
        return (
          <Autocomplete
            key={key}
            multiple
            disableCloseOnSelect
            options={options || []}
            value={Array.isArray(value) ? value : field.defaultValue || []}
            onChange={(_, newVal) => handleFieldChange(key, newVal)}
            renderTags={(vals, getTagProps) =>
              vals.map((v, i) => (
                <Chip
                  key={v}
                  label={v}
                  size="small"
                  variant="outlined"
                  {...getTagProps({ index: i })}
                />
              ))
            }
            renderInput={(params) => (
              <TextField
                {...params}
                label={label}
                size="small"
                helperText={helperText}
              />
            )}
          />
        );

      case "number":
        return (
          <TextField
            key={key}
            label={label}
            type="number"
            value={
              value !== "" && value !== undefined
                ? value
                : field.defaultValue ?? ""
            }
            onChange={(e) =>
              handleFieldChange(
                key,
                e.target.value === "" ? "" : Number(e.target.value),
              )
            }
            required={required}
            fullWidth
            size="small"
            inputProps={{ min, max, step }}
            placeholder={placeholder}
            error={Boolean(fieldErrors[key])}
            helperText={fieldErrors[key] || helperText}
          />
        );

      case "multiline-list":
      case "line-list":
      case "topic-list":
        return (
          <TextField
            key={key}
            label={label}
            value={value}
            onChange={(e) => handleFieldChange(key, e.target.value)}
            required={required}
            fullWidth
            size="small"
            multiline
            minRows={4}
            placeholder={placeholder}
            error={Boolean(fieldErrors[key])}
            helperText={fieldErrors[key] || helperText}
          />
        );

      default: // text
        return (
          <Stack key={key} spacing={1}>
            <TextField
              label={label}
              value={value}
              onChange={(e) => handleFieldChange(key, e.target.value)}
              required={required}
              fullWidth
              size="small"
              placeholder={placeholder || field.defaultValue}
              error={Boolean(fieldErrors[key])}
              helperText={fieldErrors[key] || helperText}
            />
            {checkName === "futureagi-eval" &&
              key === "base_url" &&
              isSelfHostedOrigin() &&
              isCloudFutureAgiBaseUrl(value) && (
                <Alert
                  severity="warning"
                  data-testid="selfhost-cloud-base-url-warning"
                >
                  This URL points to Future AGI Cloud (*.futureagi.com) from a
                  self-hosted installation. Leave Base URL empty to evaluate
                  locally on this platform.
                </Alert>
              )}
          </Stack>
        );
    }
  };

  const hideConfidence =
    providerMeta?.hideConfidence === true ||
    scoresOneOnMatch(checkName, initialData);

  // A saved unsupported action (such as Mask) stays visible so the rule reads
  // as stored, but it is never offered as a new choice.
  const checkActions = checkActionsFor(checkName);
  const savedMask = form.action === "mask";
  const unsupportedAction =
    Boolean(form.action) && !checkActions.includes(form.action);
  const actionOptions = unsupportedAction
    ? [...checkActions, form.action]
    : checkActions;
  const formatActionLabel = (action) =>
    action ? action.charAt(0).toUpperCase() + action.slice(1) : action;
  let actionHelperText;
  if (savedMask) {
    actionHelperText = policyEditor
      ? `${MASK_ACTION_WARNING} Policies accept ${actionChoicesText(checkName)}; choose one to save.`
      : MASK_ACTION_WARNING;
  } else if (actionRefused) {
    actionHelperText = `Choose ${actionChoicesText(checkName)}.`;
  } else if (unsupportedAction) {
    actionHelperText = RUNS_AS_LOG;
  } else {
    actionHelperText =
      form.action === "redact"
        ? "Replace matched spans in the request before forwarding. A request that cannot be read or rewritten is refused."
        : actionHelp(form.action);
  }

  return (
    <ClosableDialog
      open={open}
      onClose={onClose}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 720, ...smallFieldSx } }}
      fullWidth
    >
      <DialogTitle>
        Configure: {displayName}
        {providerMeta?.description && (
          <Typography variant="body2" color="text.secondary">
            {providerMeta.description}
          </Typography>
        )}
      </DialogTitle>
      <DialogContent>
        <Stack spacing={3} sx={{ mt: 1 }}>
          <FormControlLabel
            control={
              <Switch
                checked={form.enabled}
                onChange={(e) => {
                  const nextEnabled = e.target.checked;
                  if (!nextEnabled) setFieldErrors({});
                  setForm((p) => ({ ...p, enabled: nextEnabled }));
                }}
              />
            }
            label="Enabled"
          />

          <TextField
            select
            label="Action"
            size="small"
            value={form.action}
            onChange={(e) => {
              setActionRefused(false);
              setForm((p) => ({ ...p, action: e.target.value }));
            }}
            fullWidth
            error={actionRefused}
            helperText={actionHelperText}
            SelectProps={{ renderValue: formatActionLabel }}
          >
            {actionOptions.map((a) => (
              <MenuItem key={a} value={a} disabled={!checkActions.includes(a)}>
                {formatActionLabel(a)}
              </MenuItem>
            ))}
          </TextField>

          {!hideConfidence && (
            <Stack spacing={1}>
              <Typography
                id="guardrail-confidence-label"
                variant="subtitle2"
                color="text.secondary"
              >
                Confidence threshold: {form.confidence_threshold.toFixed(2)}
              </Typography>
              <Slider
                aria-labelledby="guardrail-confidence-label"
                value={form.confidence_threshold}
                onChange={(_, v) =>
                  setForm((p) => ({ ...p, confidence_threshold: v }))
                }
                min={0}
                max={1}
                step={0.05}
                marks={[
                  { value: 0, label: "0.0" },
                  { value: 0.5, label: "0.5" },
                  { value: 1, label: "1.0" },
                ]}
                valueLabelDisplay="auto"
              />
            </Stack>
          )}

          {editPolicyKeyword && (
            <>
              <Divider />
              {keywordJson !== null ? (
                <TextField
                  label="Keyword configuration (JSON)"
                  value={keywordJson}
                  onChange={(event) => {
                    setKeywordJson(event.target.value);
                    setKeywordErrors({});
                  }}
                  multiline
                  minRows={5}
                  fullWidth
                  size="small"
                  error={Object.keys(keywordErrors).length > 0}
                  helperText={
                    Object.values(keywordErrors).join(" ") ||
                    'Original configuration is shown without changes. Use a words array, a patterns array of Go regular expressions, or both, for example {"words":["restricted"]}.'
                  }
                />
              ) : (
                <>
                  <TextField
                    label="Blocked Keywords"
                    value={(keywordConfig.words || []).join("\n")}
                    onChange={(event) => {
                      const words =
                        event.target.value === ""
                          ? []
                          : event.target.value.split("\n");
                      setKeywordConfig((prev) => ({ ...prev, words }));
                      setKeywordErrors({});
                    }}
                    multiline
                    minRows={4}
                    fullWidth
                    size="small"
                    error={Boolean(keywordErrors.words)}
                    helperText={
                      keywordErrors.words ||
                      "One phrase per line; no blank lines. Spaces and commas are literal. Matching ignores case; * is a wildcard."
                    }
                  />
                  <FormControlLabel
                    control={
                      <Switch
                        checked={keywordConfig.whole_word === true}
                        onChange={(_, wholeWord) =>
                          setKeywordConfig((prev) => ({
                            ...prev,
                            whole_word: wholeWord,
                          }))
                        }
                      />
                    }
                    label={<Typography variant="s1">Whole word</Typography>}
                  />
                  <TextField
                    label="Max matches"
                    type="number"
                    value={keywordConfig.max_matches ?? ""}
                    onChange={(event) => {
                      const value = event.target.value;
                      setKeywordConfig((prev) => {
                        const next = { ...prev };
                        if (value === "") delete next.max_matches;
                        else next.max_matches = Number(value);
                        return next;
                      });
                      setKeywordErrors({});
                    }}
                    size="small"
                    inputProps={{ min: 1, step: 1 }}
                    error={Boolean(keywordErrors.max_matches)}
                    helperText={
                      keywordErrors.max_matches ||
                      "Optional positive integer; defaults to 1. Match count divided by this value determines the score."
                    }
                  />
                </>
              )}
            </>
          )}

          {editPolicyBuiltin && (
            <>
              <Divider />
              <TextField
                label={`${displayName} configuration (JSON)`}
                value={builtinJson}
                onChange={(event) => {
                  setBuiltinJson(event.target.value);
                  setBuiltinErrors({});
                }}
                multiline
                minRows={6}
                fullWidth
                size="small"
                error={Object.keys(builtinErrors).length > 0}
                helperText={
                  Object.values(builtinErrors).join(" ") ||
                  "Original configuration is shown without changes. Unknown keys are preserved."
                }
              />
              <Typography variant="s3" color="text.secondary">
                {builtinConfigHelp(checkName)}
              </Typography>
            </>
          )}

          {/* Provider-specific fields */}
          {!editPolicyKeyword &&
            !editPolicyBuiltin &&
            providerMeta?.fields?.length > 0 && (
              <>
                <Divider />
                <Typography variant="subtitle2">Provider settings</Typography>
                {providerMeta.fields.map(renderProviderField)}
              </>
            )}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Cancel</Button>
        <Button variant="contained" color="primary" onClick={handleSave}>
          Save
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
};

export default GuardrailCheckDialog;
