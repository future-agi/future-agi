import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import {
  Autocomplete,
  Box,
  Button,
  FormControl,
  FormControlLabel,
  FormLabel,
  Radio,
  RadioGroup,
  Stack,
  Switch,
  TextField,
  Typography,
  MenuItem,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import { useApiKeys } from "../keys/hooks/useApiKeys";
import {
  GUARDRAIL_CHECKS,
  MASK_ACTION_WARNING,
  actionChoicesText,
  canonicalCheckName,
  checkActionsFor,
  hasBuiltinConfigEditor,
  hasDuplicateCheckIdentity,
  hasNoRestriction,
  isConfigObject,
  selectedConfigErrors,
} from "../settings/guardrailChecks";
import GuardrailCheckDialog from "../settings/GuardrailCheckDialog";
import {
  FIELD_ROW_KEEP,
  fieldRowSx,
  smallFieldSx,
} from "../components/frame/fieldRow";
import {
  useCreateGuardrailPolicy,
  useUpdateGuardrailPolicy,
} from "./hooks/useGuardrailPolicies";

const CONTROL_EDGE_OFFSET = "-7px";

const initial = {
  name: "",
  description: "",
  scope: "key",
  mode: "monitor",
  applied_keys: [],
  checks: [],
  is_active: true,
};
// The gateway writes PII remediation into the request the model gets only
// under an Enforce policy: Monitor checks a private copy. On a pass-through
// route (/v1/responses, /v1/completions, native /v1/messages and Gemini,
// embeddings) the rewrite goes into the body forwarded, or the request is
// refused when it cannot.
const REMEDIATION_MONITOR_NOTE =
  "Monitor mode only logs, so content is not redacted.";
const REMEDIATION_ENFORCE_NOTE =
  "Pass-through routes such as /v1/responses and /v1/completions get the redaction or are refused.";
const errorText = (value) => {
  if (Array.isArray(value)) return value.map(errorText).join(" ");
  if (value && typeof value === "object")
    return Object.values(value).map(errorText).join(" ");
  return value || "";
};

// src/utils/axios.js rejects with the 400 body spread flat: per-field errors
// are under `details`, and `result` is a one-line summary string.
const fieldErrors = (error) => {
  const body = error?.response?.data ?? error ?? {};
  const details =
    body.details ??
    (typeof body.result === "object" && body.result !== null
      ? body.result
      : null);
  if (details && typeof details === "object" && !Array.isArray(details)) {
    return details;
  }
  return {
    form: errorText(body.result ?? body.message) || "Could not save policy.",
  };
};

// Key prefixes may already end in "..."; show one ellipsis.
const keyPrefixLabel = (key) =>
  (key.keyPrefix || key.key_prefix || "").replace(/\.+$/, "");

const effectiveKeyStatus = (key) => {
  if (!key) return "unknown";
  if (key.status === "revoked" || key.status === "expired") return key.status;
  const expiresAt = key.expiresAt || key.expires_at;
  if (expiresAt) {
    const ts = Date.parse(expiresAt);
    if (!Number.isNaN(ts) && ts <= Date.now()) return "expired";
  }
  return key.status || "active";
};

const keyOptionLabel = (key) => {
  const status = effectiveKeyStatus(key);
  const created = key.createdAt || key.created_at;
  const createdPart = created
    ? ` · created ${String(created).slice(0, 10)}`
    : "";
  return `${key.name} (${keyPrefixLabel(key)}…) · ${status}${createdPart}`;
};

const BLOCK_REFUSED_ROUTES_NOTE =
  "On the routes for images, rerank, transcription, translation, files and batches, a check set to Block in an Enforce policy refuses every request, even one without a match.";

// The check editor reads `confidence_threshold`; policy checks may store
// either spelling.
const thresholdForEditor = (check) =>
  check && {
    ...check,
    confidence_threshold: check.threshold ?? check.confidence_threshold,
  };

// The policy API accepts a check with no action, or with Block, Warn or Log,
// or Redact on a check that can redact.
const hasUnsupportedAction = (check) =>
  check?.action !== undefined &&
  !checkActionsFor(check.name).includes(check.action);

export default function PolicyDialog({ open, onClose, policy, gatewayId }) {
  const [form, setForm] = useState(initial);
  const [errors, setErrors] = useState({});
  const [editingCheck, setEditingCheck] = useState(null);
  const { data: keys = [] } = useApiKeys(gatewayId);
  const create = useCreateGuardrailPolicy();
  const update = useUpdateGuardrailPolicy();
  const pending = create.isPending || update.isPending;

  useEffect(() => {
    if (open) {
      setForm(
        policy
          ? {
              ...initial,
              ...policy,
              checks: policy.checks || [],
              applied_keys: policy.applied_keys || [],
            }
          : initial,
      );
      setErrors({});
    }
  }, [open, policy]);

  const change = (field, value) => {
    setForm((prev) => ({ ...prev, [field]: value }));
    setErrors((prev) => ({ ...prev, [field]: undefined }));
  };
  const setCheck = (name, patch) => {
    setForm((prev) => {
      // A legacy duplicate must not be silently repaired by selecting the first
      // config and dropping the rest. Deactivation preserves every original row.
      const matches = prev.checks.filter(
        (check) => canonicalCheckName(check.name) === name,
      );
      if (matches.length > 1) return prev;
      const existing = matches[0];
      const checks = prev.checks.filter(
        (check) => canonicalCheckName(check.name) !== name,
      );
      return {
        ...prev,
        checks: [
          ...checks,
          {
            ...existing,
            name: existing?.name ?? name,
            ...(!existing ? { enabled: true, action: "block" } : {}),
            // As a new rule on the Rules tab (catalog/builtin-checks.js).
            ...(!existing && name === "pii-detection"
              ? { config: { international_formats: true } }
              : {}),
            ...patch,
          },
        ],
      };
    });
    setErrors((prev) => ({ ...prev, checks: undefined }));
  };
  // A deleted key keeps its ID in a saved policy, but the picker lists only
  // existing keys. Saving only the listed ones keeps such an ID from making
  // every later save fail.
  const appliedKeys = form.applied_keys.filter((id) =>
    keys.some((key) => key.id === id),
  );
  const save = async () => {
    if (!appliedKeys.length) {
      setErrors({ applied_keys: "Select at least one active key." });
      return;
    }
    if (!form.name.trim()) {
      setErrors({ name: "Enter a policy name." });
      return;
    }
    if (form.name.startsWith("__")) {
      setErrors({ name: "Names starting with __ are reserved." });
      return;
    }
    if (form.is_active) {
      if (hasDuplicateCheckIdentity(form.checks)) {
        setErrors({
          checks:
            "Duplicate canonical check identities cannot run. Remove duplicates using the policy API, or deactivate this policy to preserve its original checks.",
        });
        return;
      }
      const invalidCheck = form.checks
        .filter((check) => check.enabled !== false)
        .map((check) => {
          const reason = Object.values(
            selectedConfigErrors(
              check.name,
              check.config,
              check.threshold ?? check.confidence_threshold ?? 0.8,
            ),
          ).join(" ");
          const label = GUARDRAIL_CHECKS.find(
            (item) => item.name === canonicalCheckName(check.name),
          )?.label;
          return reason ? `${label}: ${reason}` : null;
        })
        .find(Boolean);
      if (invalidCheck) {
        setErrors({
          checks: `${invalidCheck} Open Configure to correct it, or disable the check.`,
        });
        return;
      }
    }
    // The policy API refuses any action other than Block, Warn or Log (or
    // Redact, on a check that can redact) on every check, a check turned off
    // and an inactive policy included. The gateway runs Mask as Log.
    const unsupported = form.checks.find(hasUnsupportedAction);
    if (unsupported) {
      const name = canonicalCheckName(unsupported.name);
      const label = GUARDRAIL_CHECKS.find((item) => item.name === name)?.label;
      const rows = form.checks.filter(
        (check) => canonicalCheckName(check.name) === name,
      );
      // This dialog changes the action of a listed check stored once; any
      // other check is changed through the policy API.
      const message =
        label && rows.length === 1
          ? `${label}: choose ${actionChoicesText(name)} as its action to save this policy.`
          : `${label ?? unsupported.name}: set its action to ${actionChoicesText(name)} using the policy API to save this policy.`;
      setErrors({ checks: message });
      return;
    }
    const payload = {
      name: form.name.trim(),
      description: form.description,
      // This tab manages key policies only; org-wide checks are set on the
      // Overview and Rules tabs.
      scope: "key",
      mode: form.mode,
      applied_keys: appliedKeys,
      checks: form.checks,
      is_active: form.is_active,
    };
    try {
      const result = policy
        ? await update.mutateAsync({ id: policy.id, ...payload })
        : await create.mutateAsync(payload);
      enqueueSnackbar(policy ? "Policy updated" : "Policy created", {
        variant: "success",
      });
      if (result?.gateway_synced === false) {
        enqueueSnackbar(result.gateway_warning || "Gateway sync is pending", {
          variant: "warning",
        });
      }
      onClose();
    } catch (error) {
      setErrors(fieldErrors(error));
    }
  };

  return (
    <>
      <ModalWrapper
        open={open}
        onClose={onClose}
        title={policy ? "Edit policy" : "New policy"}
        actionBtnTitle="Save policy"
        onSubmit={save}
        isValid={!pending}
        isLoading={pending}
        modalWidth="640px"
        paperSx={{ maxHeight: "90vh", ...smallFieldSx }}
      >
        <Box
          data-testid="guardrail-policy-dialog"
          sx={{
            overflowY: "auto",
            pr: 1,
            pl: 2,
            ml: -2,
            "& .MuiFormControlLabel-root": { ml: CONTROL_EDGE_OFFSET },
          }}
        >
          <Stack spacing={2}>
            {errors.form && (
              <Alert severity="error">{errorText(errors.form)}</Alert>
            )}
            <TextField
              label="Name"
              required
              size="small"
              fullWidth
              value={form.name}
              onChange={(event) => change("name", event.target.value)}
              error={Boolean(errors.name)}
              helperText={errorText(errors.name)}
            />
            <TextField
              label="Description"
              size="small"
              fullWidth
              multiline
              minRows={2}
              value={form.description}
              onChange={(event) => change("description", event.target.value)}
            />
            <Box>
              <Autocomplete
                multiple
                disableCloseOnSelect
                options={keys}
                value={keys.filter((key) => appliedKeys.includes(key.id))}
                getOptionLabel={keyOptionLabel}
                getOptionDisabled={(key) =>
                  effectiveKeyStatus(key) !== "active"
                }
                isOptionEqualToValue={(a, b) => a.id === b.id}
                onChange={(_, selected) =>
                  change(
                    "applied_keys",
                    selected.map((key) => key.id),
                  )
                }
                renderInput={(params) => (
                  <TextField
                    {...params}
                    label="API keys"
                    required
                    size="small"
                    error={Boolean(errors.applied_keys || errors.scope)}
                    helperText={errorText(errors.applied_keys || errors.scope)}
                  />
                )}
              />
              <Typography
                variant="s3"
                color="text.secondary"
                sx={{ display: "block", mt: 0.5 }}
              >
                Applies only to the keys you choose. Org-wide checks are set on
                the Rules tab.
              </Typography>
            </Box>
            <FormControl error={Boolean(errors.mode)}>
              <FormLabel>Mode</FormLabel>
              <RadioGroup
                row
                value={form.mode}
                onChange={(event) => change("mode", event.target.value)}
              >
                <FormControlLabel
                  value="monitor"
                  control={<Radio size="small" />}
                  label="Monitor (log only)"
                />
                <FormControlLabel
                  value="enforce"
                  control={<Radio size="small" />}
                  label="Enforce"
                />
              </RadioGroup>
              <Typography
                variant="s3"
                color="text.secondary"
                data-testid="policy-mode-speech-note"
                sx={{ display: "block", mt: 0.5 }}
              >
                On speech streams, Monitor policies and Warn or Log checks
                don&apos;t run, and checks before the model are skipped on
                speech-to-text streams.
              </Typography>
              <Typography
                variant="s3"
                color="text.secondary"
                data-testid="policy-route-enforceability-note"
                sx={{ display: "block", mt: 0.5 }}
              >
                {BLOCK_REFUSED_ROUTES_NOTE}
              </Typography>
              {errors.mode && (
                <Typography variant="s3" color="error">
                  {errorText(errors.mode)}
                </Typography>
              )}
            </FormControl>
            <FormControlLabel
              control={
                <Switch
                  size="small"
                  checked={form.is_active}
                  onChange={(_, active) => change("is_active", active)}
                />
              }
              label={<Typography variant="s1">Active</Typography>}
            />
            <Box>
              <Typography variant="m3">Checks</Typography>
              {errors.checks && (
                <Typography variant="s3" color="error">
                  {errorText(errors.checks)}
                </Typography>
              )}
              <Stack spacing={1} sx={{ mt: 1 }}>
                {GUARDRAIL_CHECKS.map((item) => {
                  const check = form.checks.find(
                    (entry) => canonicalCheckName(entry.name) === item.name,
                  );
                  const enabled =
                    item.name === "keyword-blocklist" ||
                    hasBuiltinConfigEditor(item.name)
                      ? check && check.enabled !== false
                      : check?.enabled;
                  // A check turned off still shows an action that Save
                  // refuses, so it can be changed here.
                  const showAction = enabled || hasUnsupportedAction(check);
                  return (
                    <Stack
                      key={item.name}
                      direction="row"
                      alignItems="center"
                      gap={1}
                      flexWrap="wrap"
                      // With an action select, the switch, buttons and notes
                      // line up with the select's box, not its label.
                      sx={showAction ? fieldRowSx : undefined}
                    >
                      <FormControlLabel
                        sx={{ minWidth: 190 }}
                        control={
                          <Switch
                            size="small"
                            checked={Boolean(enabled)}
                            onChange={(_, enabled) =>
                              setCheck(item.name, { enabled })
                            }
                          />
                        }
                        label={
                          <Typography variant="s1">{item.label}</Typography>
                        }
                      />
                      {showAction && (
                        <TextField
                          label={`${item.label} action`}
                          select
                          size="small"
                          value={check.action}
                          onChange={(event) =>
                            setCheck(item.name, {
                              action: event.target.value,
                            })
                          }
                          sx={{ minWidth: 110 }}
                        >
                          {/* A saved Mask is shown, never offered. */}
                          {(check.action === "mask"
                            ? [...checkActionsFor(item.name), "mask"]
                            : checkActionsFor(item.name)
                          ).map((action) => (
                            <MenuItem
                              key={action}
                              value={action}
                              disabled={action === "mask"}
                            >
                              {action[0].toUpperCase() + action.slice(1)}
                            </MenuItem>
                          ))}
                        </TextField>
                      )}
                      {enabled && (
                        <>
                          {item.name === "pii-detection" && (
                            <TextField
                              label="Remediation"
                              select
                              size="small"
                              value={check.config?.remediation || "none"}
                              disabled={
                                check.config !== undefined &&
                                !isConfigObject(check.config)
                              }
                              onChange={(event) => {
                                const config = { ...check.config };
                                if (event.target.value === "none")
                                  delete config.remediation;
                                else config.remediation = event.target.value;
                                setCheck(item.name, { config });
                              }}
                              sx={{ minWidth: 125 }}
                            >
                              {["none", "mask", "redact", "hash"].map(
                                (value) => (
                                  <MenuItem key={value} value={value}>
                                    {value[0].toUpperCase() + value.slice(1)}
                                  </MenuItem>
                                ),
                              )}
                            </TextField>
                          )}
                          {item.name === "pii-detection" && (
                            <FormControlLabel
                              control={
                                <Switch
                                  size="small"
                                  checked={
                                    check.config?.international_formats === true
                                  }
                                  disabled={
                                    check.config !== undefined &&
                                    !isConfigObject(check.config)
                                  }
                                  onChange={(_, on) => {
                                    const config = { ...check.config };
                                    if (on) config.international_formats = true;
                                    else delete config.international_formats;
                                    setCheck(item.name, { config });
                                  }}
                                />
                              }
                              label={
                                <Typography variant="s3">
                                  Phone numbers of all countries, and IBANs with
                                  spaces
                                </Typography>
                              }
                            />
                          )}
                          {(item.fields ||
                            hasBuiltinConfigEditor(item.name)) && (
                            <Button
                              variant="outlined"
                              size="small"
                              aria-label={
                                hasBuiltinConfigEditor(item.name)
                                  ? `Configure ${item.label}`
                                  : undefined
                              }
                              onClick={() => setEditingCheck(item)}
                            >
                              Configure
                            </Button>
                          )}
                          {hasNoRestriction(item.name, check.config) && (
                            <Typography variant="s3" color="text.secondary">
                              No restriction configured
                            </Typography>
                          )}
                        </>
                      )}
                      {check?.action === "mask" && (
                        <Typography
                          variant="s3"
                          color="status.warning.fg"
                          data-testid={`policy-mask-warning-${item.name}`}
                        >
                          {`${MASK_ACTION_WARNING} Choose ${actionChoicesText(item.name)} to save this policy.`}
                        </Typography>
                      )}
                      {enabled && item.name === "pii-detection" && (
                        <Typography
                          variant="s3"
                          color="text.secondary"
                          data-testid="pii-remediation-mode-note"
                          className={FIELD_ROW_KEEP}
                          sx={{ flexBasis: "100%" }}
                        >
                          {form.mode === "monitor"
                            ? REMEDIATION_MONITOR_NOTE
                            : REMEDIATION_ENFORCE_NOTE}
                        </Typography>
                      )}
                    </Stack>
                  );
                })}
              </Stack>
            </Box>
          </Stack>
        </Box>
      </ModalWrapper>
      {editingCheck && (
        <GuardrailCheckDialog
          open
          onClose={() => setEditingCheck(null)}
          checkName={editingCheck.name}
          initialData={thresholdForEditor(
            form.checks.find(
              (check) => canonicalCheckName(check.name) === editingCheck.name,
            ),
          )}
          providerMeta={editingCheck}
          selectedPolicyEditor
          selectedPolicyActive={form.is_active}
          onSave={(_, { confidence_threshold: threshold, ...data }) => {
            const current = form.checks.find(
              (check) => canonicalCheckName(check.name) === editingCheck.name,
            );
            // The dialog refuses an unsupported action in policy mode, so the
            // action applied here is one the operator chose.
            setCheck(editingCheck.name, {
              ...data,
              // Policies store one spelling, `threshold`, which the gateway
              // payload reads first. GuardrailCheckDialog omits
              // confidence_threshold when saving a check at the 0.8 default
              // without a prior stored threshold, so preserve or default it.
              threshold:
                threshold ??
                current?.threshold ??
                current?.confidence_threshold ??
                0.8,
              confidence_threshold: undefined,
            });
          }}
        />
      )}
    </>
  );
}

PolicyDialog.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  policy: PropTypes.object,
  gatewayId: PropTypes.string,
};
