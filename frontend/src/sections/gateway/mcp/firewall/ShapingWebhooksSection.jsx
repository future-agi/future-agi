import React, { useState, useEffect, useMemo } from "react";
import PropTypes from "prop-types";
import Autocomplete from "@mui/material/Autocomplete";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import Divider from "@mui/material/Divider";
import IconButton from "@mui/material/IconButton";
import MenuItem from "@mui/material/MenuItem";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import Section from "src/components/section";
import Iconify from "src/components/iconify";

import { GATEWAY_MONO } from "../../utils/fonts";
import SectionTitle from "../components/SectionTitle";
import {
  MAX_BUDGET_BYTES_DEFAULT,
  formatBytesLabel,
  isReservedScannerName,
  mergeAttachedChecks,
  validateAttachableOrgCheck,
  validateBudgetBytes,
  validateJsonPointers,
} from "./firewallSchema";

const STAGE_LABELS = {
  pre: "Pre-call (arguments)",
  post: "Post-call (results)",
  both: "Pre & post",
};

const CHECK_KIND_LABELS = {
  webhook: "Webhook (Continue / Block / Override)",
  futureagi: "Custom condition",
  guardrail: "Org guardrail",
};

const EMPTY_OVERRIDE_DRAFT = {
  tool: "",
  budgetBytes: "",
  projectText: "",
};

const EMPTY_CHECK_DRAFT = {
  name: "",
  stage: "both",
};

function parsePointers(text) {
  return String(text || "")
    .split(/[,\n]/)
    .map((item) => item.trim())
    .filter((item) => item !== "")
    .map((item) => (item === '""' || item === "''" ? "" : item));
}

function pointerLabel(ptr) {
  return ptr === "" ? '"" (root)' : ptr;
}

export default function ShapingWebhooksSection({
  shaping,
  argAttachedChecks,
  resultAttachedChecks,
  orgChecks,
  maxBudgetBytes = MAX_BUDGET_BYTES_DEFAULT,
  disabled,
  onShapingChange,
  onAttachCheck,
  onRemoveCheck,
  onValidationChange,
  onPendingChange,
}) {
  const [defaultPointerInput, setDefaultPointerInput] = useState("");
  const [overrideDraft, setOverrideDraft] = useState(EMPTY_OVERRIDE_DRAFT);
  const [overrideError, setOverrideError] = useState("");
  const [checkDraft, setCheckDraft] = useState(EMPTY_CHECK_DRAFT);
  const [checkError, setCheckError] = useState("");

  const defaultBudgetError = validateBudgetBytes(
    shaping.defaultBudgetBytes,
    maxBudgetBytes,
  );
  const defaultProjectError = validateJsonPointers(shaping.defaultProject);
  const hasInvalidShaping = Boolean(defaultBudgetError || defaultProjectError);

  const hasPendingOverride = Boolean(
    !disabled &&
      (overrideDraft.tool.trim() ||
        overrideDraft.budgetBytes.trim() ||
        overrideDraft.projectText.trim()),
  );
  const hasPendingCheck = Boolean(!disabled && checkDraft.name.trim());

  useEffect(() => {
    onValidationChange?.(hasInvalidShaping);
  }, [hasInvalidShaping, onValidationChange]);

  useEffect(() => {
    onPendingChange?.(hasPendingOverride || hasPendingCheck);
  }, [hasPendingOverride, hasPendingCheck, onPendingChange]);

  const orgCheckByName = useMemo(() => {
    const map = new Map();
    (orgChecks || []).forEach((c) => {
      map.set(c.name, c);
    });
    return map;
  }, [orgChecks]);

  const attachableOrgChecks = useMemo(
    () => (orgChecks || []).filter((c) => !isReservedScannerName(c.name)),
    [orgChecks],
  );
  const orgCheckOptions = useMemo(
    () => attachableOrgChecks.map((c) => c.name),
    [attachableOrgChecks],
  );

  const attachedRows = useMemo(
    () => mergeAttachedChecks(argAttachedChecks, resultAttachedChecks),
    [argAttachedChecks, resultAttachedChecks],
  );

  const commitDefaultPointerInput = () => {
    const raw = defaultPointerInput.trim();
    if (!raw) return;
    const normalized = raw === '""' || raw === "''" ? "" : raw;
    if (!shaping.defaultProject.includes(normalized)) {
      onShapingChange({
        ...shaping,
        defaultProject: [...shaping.defaultProject, normalized],
      });
    }
    setDefaultPointerInput("");
  };

  const handleAddOverride = () => {
    const tool = overrideDraft.tool.trim();
    if (!tool) {
      setOverrideError("Enter a tool glob (for example, github__get_*).");
      return;
    }
    if (tool === "*") {
      setOverrideError('Use the default budget field above for "*".');
      return;
    }
    if (shaping.overrides.some((entry) => entry.tool === tool)) {
      setOverrideError(`A shaping rule for "${tool}" already exists.`);
      return;
    }
    const budgetErr = validateBudgetBytes(
      overrideDraft.budgetBytes,
      maxBudgetBytes,
    );
    if (budgetErr) {
      setOverrideError(budgetErr);
      return;
    }
    const pointers = parsePointers(overrideDraft.projectText);
    const pointerErr = validateJsonPointers(pointers);
    if (pointerErr) {
      setOverrideError(pointerErr);
      return;
    }
    if (!overrideDraft.budgetBytes.trim() && pointers.length === 0) {
      setOverrideError("Set a byte budget or at least one JSON pointer.");
      return;
    }
    onShapingChange({
      ...shaping,
      overrides: [
        ...shaping.overrides,
        {
          tool,
          budgetBytes: overrideDraft.budgetBytes.trim(),
          project: pointers,
        },
      ],
    });
    setOverrideDraft(EMPTY_OVERRIDE_DRAFT);
    setOverrideError("");
  };

  const handleRemoveOverride = (tool) => {
    onShapingChange({
      ...shaping,
      overrides: shaping.overrides.filter((entry) => entry.tool !== tool),
    });
  };

  // P1-2: refuse attaching any check name not present in the org's normalized
  // guardrails so typos cannot fail-closed and block every MCP call.
  const handleAttachCheck = () => {
    const err = validateAttachableOrgCheck(checkDraft.name, orgChecks);
    if (err) {
      setCheckError(err);
      return;
    }
    const name = checkDraft.name.trim();
    const wantsPre = checkDraft.stage === "pre" || checkDraft.stage === "both";
    const wantsPost =
      checkDraft.stage === "post" || checkDraft.stage === "both";

    const hasPre = argAttachedChecks.includes(name);
    const hasPost = resultAttachedChecks.includes(name);
    if ((!wantsPre || hasPre) && (!wantsPost || hasPost)) {
      setCheckError(`Check "${name}" is already attached for that stage.`);
      return;
    }

    onAttachCheck(name, checkDraft.stage);
    setCheckDraft(EMPTY_CHECK_DRAFT);
    setCheckError("");
  };

  const formattedBudget = formatBytesLabel(shaping.defaultBudgetBytes);

  return (
    <Section variant="panel">
      <Box sx={{ mb: 1 }}>
        <SectionTitle title="Result shaping and organization guardrail checks" />
      </Box>
      <Typography typography="s2" color="text.secondary" sx={{ mb: 2 }}>
        Cap oversized tool outputs before they enter model context, and attach
        named organization guardrail checks (webhooks supporting Continue,
        Block, or Override, and Future AGI custom conditions) to MCP calls.
      </Typography>

      <Typography
        typography="s1"
        color="text.primary"
        fontWeight="fontWeightMedium"
        sx={{ mb: 1.5 }}
      >
        Result shaping
      </Typography>

      <Stack
        direction={{ xs: "column", md: "row" }}
        spacing={1.5}
        sx={{ mb: 2 }}
      >
        <TextField
          size="small"
          label="Default max result budget (bytes)"
          placeholder="65536"
          value={shaping.defaultBudgetBytes}
          onChange={(e) =>
            onShapingChange({ ...shaping, defaultBudgetBytes: e.target.value })
          }
          disabled={disabled}
          error={Boolean(defaultBudgetError)}
          helperText={
            defaultBudgetError ||
            (formattedBudget
              ? `Applies to "*" (${formattedBudget}). Maximum: ${formatBytesLabel(maxBudgetBytes)}.`
              : `Leave empty for gateway default. Maximum: ${formatBytesLabel(maxBudgetBytes)}.`)
          }
          sx={{ flex: 1 }}
        />
        <Autocomplete
          multiple
          freeSolo
          size="small"
          options={[]}
          value={shaping.defaultProject}
          inputValue={defaultPointerInput}
          onInputChange={(_, val) => setDefaultPointerInput(val)}
          onChange={(_, pointers) => {
            const normalized = pointers.map((p) =>
              p === '""' || p === "''" ? "" : p,
            );
            onShapingChange({ ...shaping, defaultProject: normalized });
            setDefaultPointerInput("");
          }}
          disabled={disabled}
          sx={{ flex: 1 }}
          renderTags={(value, getTagProps) =>
            value.map((option, index) => (
              <Chip
                label={pointerLabel(option)}
                size="small"
                variant="outlined"
                sx={{ fontFamily: GATEWAY_MONO }}
                {...getTagProps({ index })}
                key={option === "" ? "__root__" : option}
              />
            ))
          }
          renderInput={(params) => (
            <TextField
              {...params}
              size="small"
              label="Default JSON pointers (optional)"
              placeholder="/items"
              onBlur={commitDefaultPointerInput}
              error={Boolean(defaultProjectError)}
              helperText={
                defaultProjectError ||
                'RFC 6901 pointers to keep (for example, /items or "" for root).'
              }
            />
          )}
        />
      </Stack>

      {shaping.overrides.length > 0 && (
        <Stack spacing={1} sx={{ mb: 2 }}>
          {shaping.overrides.map((entry) => (
            <Stack
              key={entry.tool}
              direction="row"
              alignItems="center"
              spacing={1}
              sx={{
                px: 1.5,
                py: 0.75,
                borderRadius: 1,
                bgcolor: "action.hover",
              }}
              data-testid={`shaping-override-row-${entry.tool}`}
            >
              <Typography
                typography="s1"
                sx={{ fontFamily: GATEWAY_MONO, flex: 1 }}
              >
                {entry.tool}
              </Typography>
              {entry.budgetBytes && (
                <Chip
                  label={`${entry.budgetBytes} B (${formatBytesLabel(entry.budgetBytes)})`}
                  size="small"
                  variant="outlined"
                />
              )}
              {entry.project.map((ptr) => (
                <Chip
                  key={ptr === "" ? "__root__" : ptr}
                  label={pointerLabel(ptr)}
                  size="small"
                  variant="outlined"
                  sx={{ fontFamily: GATEWAY_MONO }}
                />
              ))}
              <IconButton
                size="small"
                aria-label={`Remove shaping rule for ${entry.tool}`}
                onClick={() => handleRemoveOverride(entry.tool)}
                disabled={disabled}
              >
                <Iconify icon="solar:close-linear" width={14} />
              </IconButton>
            </Stack>
          ))}
        </Stack>
      )}

      <Stack spacing={1} sx={{ mb: 3 }}>
        <Stack direction={{ xs: "column", md: "row" }} spacing={1}>
          <TextField
            size="small"
            label="Shaping tool glob"
            placeholder="github__get_*"
            value={overrideDraft.tool}
            onChange={(e) => {
              setOverrideDraft((prev) => ({ ...prev, tool: e.target.value }));
              setOverrideError("");
            }}
            disabled={disabled}
            sx={{ flex: 1.5 }}
          />
          <TextField
            size="small"
            label="Override budget (bytes)"
            placeholder="16384"
            value={overrideDraft.budgetBytes}
            onChange={(e) => {
              setOverrideDraft((prev) => ({
                ...prev,
                budgetBytes: e.target.value,
              }));
              setOverrideError("");
            }}
            disabled={disabled}
            sx={{ flex: 1 }}
          />
          <TextField
            size="small"
            label="JSON pointers (optional)"
            placeholder="/items, /summary"
            value={overrideDraft.projectText}
            onChange={(e) => {
              setOverrideDraft((prev) => ({
                ...prev,
                projectText: e.target.value,
              }));
              setOverrideError("");
            }}
            disabled={disabled}
            sx={{ flex: 1.5 }}
          />
          {hasPendingOverride && (
            <Button
              size="small"
              variant="text"
              onClick={() => {
                setOverrideDraft(EMPTY_OVERRIDE_DRAFT);
                setOverrideError("");
              }}
              disabled={disabled}
            >
              Clear
            </Button>
          )}
          <Button
            variant="outlined"
            size="small"
            onClick={handleAddOverride}
            disabled={
              disabled ||
              !overrideDraft.tool.trim() ||
              (!overrideDraft.budgetBytes.trim() &&
                !overrideDraft.projectText.trim())
            }
          >
            Add shaping rule
          </Button>
        </Stack>
        {overrideError && (
          <Typography typography="s2" color="error.main" role="alert">
            {overrideError}
          </Typography>
        )}
        {hasPendingOverride && !overrideError && (
          <Typography typography="s2" color="text.secondary">
            Click Add shaping rule, or clear the fields, before saving.
          </Typography>
        )}
      </Stack>

      <Divider sx={{ my: 2.5 }} />

      <Typography
        typography="s1"
        color="text.primary"
        fontWeight="fontWeightMedium"
        sx={{ mb: 0.5 }}
      >
        Webhooks and custom guardrail checks
      </Typography>
      <Typography typography="s2" color="text.secondary" sx={{ mb: 2 }}>
        Attach named checks from your organization Guardrails to MCP arguments
        or results. Webhook URLs (HTTPS-only, SSRF-guarded, secret-masked) with
        Continue, Block, or Override verdicts and Future AGI custom conditions
        are configured in Gateway Guardrails and referenced here by name.
      </Typography>

      {attachedRows.length > 0 && (
        <Stack spacing={1} sx={{ mb: 2 }}>
          {attachedRows.map((item) => {
            const meta = orgCheckByName.get(item.name);
            return (
              <Stack
                key={item.name}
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
                data-testid={`firewall-check-row-${item.name}`}
              >
                <Typography
                  typography="s1"
                  sx={{ fontFamily: GATEWAY_MONO, flex: 1 }}
                >
                  {item.name}
                </Typography>
                <Stack
                  direction="row"
                  spacing={1}
                  alignItems="center"
                  flexWrap="wrap"
                  useFlexGap
                >
                  <Chip
                    label={STAGE_LABELS[item.stage] || item.stage}
                    size="small"
                    variant="outlined"
                  />
                  {meta ? (
                    <Chip
                      label={CHECK_KIND_LABELS[meta.kind] || "Org guardrail"}
                      size="small"
                      variant="outlined"
                    />
                  ) : (
                    <Chip
                      label="Not found in org checks — blocks every call when enforcing"
                      size="small"
                      color="error"
                      variant="outlined"
                    />
                  )}
                  {meta && !meta.enabled && (
                    <Chip
                      label="Disabled in org guardrails"
                      size="small"
                      color="warning"
                      variant="outlined"
                    />
                  )}
                  <IconButton
                    size="small"
                    aria-label={`Remove attached check ${item.name}`}
                    onClick={() => onRemoveCheck(item.name)}
                    disabled={disabled}
                  >
                    <Iconify icon="solar:close-linear" width={14} />
                  </IconButton>
                </Stack>
              </Stack>
            );
          })}
        </Stack>
      )}

      <Stack spacing={1}>
        <Stack direction={{ xs: "column", md: "row" }} spacing={1}>
          <Autocomplete
            freeSolo
            size="small"
            options={orgCheckOptions}
            value={checkDraft.name}
            inputValue={checkDraft.name}
            onInputChange={(_, value) => {
              setCheckDraft((prev) => ({ ...prev, name: value }));
              setCheckError("");
            }}
            onChange={(_, value) => {
              setCheckDraft((prev) => ({ ...prev, name: value || "" }));
              setCheckError("");
            }}
            disabled={disabled}
            sx={{ flex: 2 }}
            renderOption={(props, option) => {
              const meta = orgCheckByName.get(option);
              return (
                <li {...props} key={option}>
                  <Stack
                    direction="row"
                    spacing={1}
                    alignItems="center"
                    sx={{ width: "100%" }}
                  >
                    <Typography
                      typography="s1"
                      sx={{ fontFamily: GATEWAY_MONO, flex: 1 }}
                    >
                      {option}
                    </Typography>
                    {meta && (
                      <Typography typography="s2" color="text.secondary">
                        {CHECK_KIND_LABELS[meta.kind] || "Org guardrail"}
                      </Typography>
                    )}
                  </Stack>
                </li>
              );
            }}
            renderInput={(params) => (
              <TextField
                {...params}
                size="small"
                label="Guardrail check name"
                placeholder={
                  orgCheckOptions.length > 0
                    ? "Select an organization guardrail check"
                    : "Create a check in Gateway Guardrails first"
                }
              />
            )}
          />
          <TextField
            select
            size="small"
            label="Check stage"
            value={checkDraft.stage}
            onChange={(e) =>
              setCheckDraft((prev) => ({ ...prev, stage: e.target.value }))
            }
            disabled={disabled}
            sx={{ minWidth: 190 }}
          >
            <MenuItem value="pre">Pre-call (arguments)</MenuItem>
            <MenuItem value="post">Post-call (results)</MenuItem>
            <MenuItem value="both">Pre & post</MenuItem>
          </TextField>
          {hasPendingCheck && (
            <Button
              size="small"
              variant="text"
              onClick={() => {
                setCheckDraft(EMPTY_CHECK_DRAFT);
                setCheckError("");
              }}
              disabled={disabled}
            >
              Clear
            </Button>
          )}
          <Button
            variant="outlined"
            size="small"
            onClick={handleAttachCheck}
            disabled={disabled || !checkDraft.name.trim()}
          >
            Attach check
          </Button>
        </Stack>
        {attachableOrgChecks.length === 0 && (
          <Typography typography="s2" color="text.secondary">
            No custom webhook or condition checks are configured in Gateway
            Guardrails yet. Create one there first to attach it here.
          </Typography>
        )}
        {checkError && (
          <Typography typography="s2" color="error.main" role="alert">
            {checkError}
          </Typography>
        )}
        {hasPendingCheck && !checkError && (
          <Typography typography="s2" color="text.secondary">
            Click Attach check, or clear the check name, before saving.
          </Typography>
        )}
      </Stack>
    </Section>
  );
}

ShapingWebhooksSection.propTypes = {
  shaping: PropTypes.shape({
    defaultBudgetBytes: PropTypes.string.isRequired,
    defaultProject: PropTypes.arrayOf(PropTypes.string).isRequired,
    overrides: PropTypes.arrayOf(
      PropTypes.shape({
        tool: PropTypes.string.isRequired,
        budgetBytes: PropTypes.string.isRequired,
        project: PropTypes.arrayOf(PropTypes.string).isRequired,
      }),
    ).isRequired,
  }).isRequired,
  argAttachedChecks: PropTypes.arrayOf(PropTypes.string).isRequired,
  resultAttachedChecks: PropTypes.arrayOf(PropTypes.string).isRequired,
  orgChecks: PropTypes.arrayOf(
    PropTypes.shape({
      name: PropTypes.string.isRequired,
      enabled: PropTypes.bool.isRequired,
      kind: PropTypes.string.isRequired,
    }),
  ).isRequired,
  maxBudgetBytes: PropTypes.number,
  disabled: PropTypes.bool,
  onShapingChange: PropTypes.func.isRequired,
  onAttachCheck: PropTypes.func.isRequired,
  onRemoveCheck: PropTypes.func.isRequired,
  onValidationChange: PropTypes.func,
  onPendingChange: PropTypes.func,
};
