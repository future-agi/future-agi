import React, { useState, useEffect } from "react";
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
  formatBytesLabel,
  validateBudgetBytes,
  validateJsonPointers,
  validateWebhookUrl,
} from "./firewallSchema";

const STAGE_LABELS = {
  pre: "Pre-call (arguments)",
  post: "Post-call (results)",
  both: "Pre & post",
};

const WEBHOOK_MODE_LABELS = {
  override: "Continue / Block / Override",
  block: "Continue / Block",
  continue: "Continue (audit)",
};

const EMPTY_OVERRIDE_DRAFT = {
  tool: "",
  budgetBytes: "",
  projectText: "",
};

const EMPTY_WEBHOOK_DRAFT = {
  url: "",
  stage: "both",
  mode: "override",
};

function parsePointers(text) {
  return String(text || "")
    .split(/[,\n]/)
    .map((item) => item.trim())
    .filter(Boolean);
}

export default function ShapingWebhooksSection({
  shaping,
  webhooks,
  disabled,
  onShapingChange,
  onWebhooksChange,
  onValidationChange,
  onPendingChange,
}) {
  const [overrideDraft, setOverrideDraft] = useState(EMPTY_OVERRIDE_DRAFT);
  const [overrideError, setOverrideError] = useState("");
  const [webhookDraft, setWebhookDraft] = useState(EMPTY_WEBHOOK_DRAFT);
  const [webhookError, setWebhookError] = useState("");

  const defaultBudgetError = validateBudgetBytes(shaping.defaultBudgetBytes);
  const defaultProjectError = validateJsonPointers(shaping.defaultProject);
  const hasInvalidShaping = Boolean(defaultBudgetError || defaultProjectError);

  const hasPendingOverride = Boolean(
    !disabled &&
      (overrideDraft.tool.trim() ||
        overrideDraft.budgetBytes.trim() ||
        overrideDraft.projectText.trim()),
  );
  const hasPendingWebhook = Boolean(!disabled && webhookDraft.url.trim());

  useEffect(() => {
    onValidationChange?.(hasInvalidShaping);
  }, [hasInvalidShaping, onValidationChange]);

  useEffect(() => {
    onPendingChange?.(hasPendingOverride || hasPendingWebhook);
  }, [hasPendingOverride, hasPendingWebhook, onPendingChange]);

  const handleAddOverride = () => {
    const tool = overrideDraft.tool.trim();
    if (!tool) {
      setOverrideError("Enter a tool glob (for example, github/*).");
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
    const budgetErr = validateBudgetBytes(overrideDraft.budgetBytes);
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

  const handleAddWebhook = () => {
    const err = validateWebhookUrl(webhookDraft.url);
    if (err) {
      setWebhookError(err);
      return;
    }
    const url = webhookDraft.url.trim();
    const id = `${webhookDraft.mode}::${url}`;
    const existing = webhooks.find((hook) => hook.id === id);
    if (
      existing &&
      (existing.stage === webhookDraft.stage || existing.stage === "both")
    ) {
      setWebhookError("This webhook URL is already configured for that stage.");
      return;
    }
    const nextStage =
      existing && existing.stage !== webhookDraft.stage
        ? "both"
        : webhookDraft.stage;
    onWebhooksChange([
      ...webhooks.filter((hook) => hook.id !== id),
      {
        id,
        url,
        stage: nextStage,
        mode: webhookDraft.mode,
      },
    ]);
    setWebhookDraft(EMPTY_WEBHOOK_DRAFT);
    setWebhookError("");
  };

  const handleRemoveWebhook = (id) => {
    onWebhooksChange(webhooks.filter((hook) => hook.id !== id));
  };

  const formattedBudget = formatBytesLabel(shaping.defaultBudgetBytes);

  return (
    <Section variant="panel">
      <Box sx={{ mb: 1 }}>
        <SectionTitle title="Result shaping and custom webhooks" />
      </Box>
      <Typography typography="s2" color="text.secondary" sx={{ mb: 2 }}>
        Cap oversized tool outputs before they enter model context, and call
        external HTTP webhooks with Continue, Block, or Override verdicts.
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
              ? `Applies to "*" (${formattedBudget}). Must not exceed gateway max_result_bytes.`
              : "Leave empty to use the gateway default result ceiling.")
          }
          sx={{ flex: 1 }}
        />
        <Autocomplete
          multiple
          freeSolo
          size="small"
          options={[]}
          value={shaping.defaultProject}
          onChange={(_, pointers) =>
            onShapingChange({ ...shaping, defaultProject: pointers })
          }
          disabled={disabled}
          sx={{ flex: 1 }}
          renderTags={(value, getTagProps) =>
            value.map((option, index) => (
              <Chip
                label={option}
                size="small"
                variant="outlined"
                sx={{ fontFamily: GATEWAY_MONO }}
                {...getTagProps({ index })}
                key={option}
              />
            ))
          }
          renderInput={(params) => (
            <TextField
              {...params}
              size="small"
              label="Default JSON pointers (optional)"
              placeholder="/items"
              error={Boolean(defaultProjectError)}
              helperText={
                defaultProjectError ||
                "JSON pointers to keep in shaped responses (each starts with /)."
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
                  key={ptr}
                  label={ptr}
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
            placeholder="github/*"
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
        Custom pre and post webhooks
      </Typography>
      <Typography typography="s2" color="text.secondary" sx={{ mb: 2 }}>
        Call external HTTP policy hooks over the SSRF-guarded egress dialer.
        Hooks can return Continue, Block, or Override to mutate arguments before
        execution or redact results afterward.
      </Typography>

      {webhooks.length > 0 && (
        <Stack spacing={1} sx={{ mb: 2 }}>
          {webhooks.map((hook) => (
            <Stack
              key={hook.id}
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
              data-testid="firewall-webhook-row"
            >
              <Typography
                typography="s1"
                sx={{
                  fontFamily: GATEWAY_MONO,
                  flex: 1,
                  wordBreak: "break-all",
                }}
              >
                {hook.url}
              </Typography>
              <Stack direction="row" spacing={1} alignItems="center">
                <Chip
                  label={STAGE_LABELS[hook.stage] || hook.stage}
                  size="small"
                  variant="outlined"
                />
                <Chip
                  label={WEBHOOK_MODE_LABELS[hook.mode] || hook.mode}
                  size="small"
                  variant="outlined"
                />
                <IconButton
                  size="small"
                  aria-label={`Remove webhook ${hook.url}`}
                  onClick={() => handleRemoveWebhook(hook.id)}
                  disabled={disabled}
                >
                  <Iconify icon="solar:close-linear" width={14} />
                </IconButton>
              </Stack>
            </Stack>
          ))}
        </Stack>
      )}

      <Stack spacing={1}>
        <Stack direction={{ xs: "column", md: "row" }} spacing={1}>
          <TextField
            size="small"
            label="Webhook URL"
            placeholder="https://firewall.example.com/mcp-hook"
            value={webhookDraft.url}
            onChange={(e) => {
              setWebhookDraft((prev) => ({ ...prev, url: e.target.value }));
              setWebhookError("");
            }}
            disabled={disabled}
            sx={{ flex: 2 }}
          />
          <TextField
            select
            size="small"
            label="Hook stage"
            value={webhookDraft.stage}
            onChange={(e) =>
              setWebhookDraft((prev) => ({ ...prev, stage: e.target.value }))
            }
            disabled={disabled}
            sx={{ minWidth: 180 }}
          >
            <MenuItem value="pre">Pre-call (arguments)</MenuItem>
            <MenuItem value="post">Post-call (results)</MenuItem>
            <MenuItem value="both">Pre & post</MenuItem>
          </TextField>
          <TextField
            select
            size="small"
            label="Webhook verdict mode"
            value={webhookDraft.mode}
            onChange={(e) =>
              setWebhookDraft((prev) => ({ ...prev, mode: e.target.value }))
            }
            disabled={disabled}
            sx={{ minWidth: 210 }}
          >
            <MenuItem value="override">Continue / Block / Override</MenuItem>
            <MenuItem value="block">Continue / Block</MenuItem>
            <MenuItem value="continue">Continue (audit only)</MenuItem>
          </TextField>
          <Button
            variant="outlined"
            size="small"
            onClick={handleAddWebhook}
            disabled={disabled || !webhookDraft.url.trim()}
          >
            Add webhook
          </Button>
        </Stack>
        {webhookError && (
          <Typography typography="s2" color="error.main" role="alert">
            {webhookError}
          </Typography>
        )}
        {hasPendingWebhook && !webhookError && (
          <Typography typography="s2" color="text.secondary">
            Click Add webhook, or clear the URL, before saving.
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
  webhooks: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string.isRequired,
      url: PropTypes.string.isRequired,
      stage: PropTypes.oneOf(["pre", "post", "both"]).isRequired,
      mode: PropTypes.oneOf(["override", "block", "continue"]).isRequired,
    }),
  ).isRequired,
  disabled: PropTypes.bool,
  onShapingChange: PropTypes.func.isRequired,
  onWebhooksChange: PropTypes.func.isRequired,
  onValidationChange: PropTypes.func,
  onPendingChange: PropTypes.func,
};
