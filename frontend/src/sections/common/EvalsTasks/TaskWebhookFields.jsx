import React, { useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Stack, TextField, Typography } from "@mui/material";
import { Controller, useController, useWatch } from "react-hook-form";
import { copyToClipboard } from "src/utils/copyToClipboard";
import { replayBlockProps } from "src/utils/replay-block";

export { webhookPayload } from "./task_webhook";

const statusBoxSx = {
  display: "flex",
  alignItems: "center",
  flexWrap: "wrap",
  gap: 1.5,
  p: 1.5,
  border: 1,
  borderColor: "divider",
  borderRadius: 1,
};

const TaskWebhookFields = ({ control, disabled = false }) => {
  // A saved URL is write-only: the form learns only that one is set.
  const saved = Boolean(useWatch({ control, name: "webhook_saved" }));
  const operator = useWatch({ control, name: "webhook_condition.operator" });
  const evals = useWatch({ control, name: "evalsDetails" }) || [];
  const signingSecret = useWatch({ control, name: "webhook_signing_secret" });
  const [copied, setCopied] = useState("");
  const rowType = useWatch({ control, name: "rowType" });
  const { field: urlInput, fieldState: urlState } = useController({
    control,
    name: "webhook_url",
    defaultValue: "",
  });
  const { field: replaceInput } = useController({
    control,
    name: "webhook_replace",
    defaultValue: false,
  });
  const { field: clearInput } = useController({
    control,
    name: "webhook_clear",
    defaultValue: false,
  });

  const clearing = saved && Boolean(clearInput.value);
  const replacing = saved && !clearing && Boolean(replaceInput.value);
  const showRule =
    Boolean((urlInput.value || "").trim()) || (saved && !clearing);

  const startReplace = () => {
    clearInput.onChange(false);
    replaceInput.onChange(true);
  };
  const keepSaved = () => {
    urlInput.onChange("");
    replaceInput.onChange(false);
  };
  const startClear = () => {
    urlInput.onChange("");
    replaceInput.onChange(false);
    clearInput.onChange(true);
  };
  const undoClear = () => clearInput.onChange(false);

  const field = (name, label, options = {}) => (
    <Controller
      name={name}
      control={control}
      defaultValue=""
      render={({ field: input, fieldState: { error } }) => (
        <TextField
          {...input}
          value={input.value ?? ""}
          label={label}
          fullWidth
          size="small"
          disabled={disabled}
          {...options}
          error={!!error}
          helperText={error?.message || options.helperText}
        />
      )}
    />
  );

  const urlField = (
    <TextField
      {...replayBlockProps()}
      name={urlInput.name}
      inputRef={urlInput.ref}
      value={urlInput.value ?? ""}
      onChange={(event) => urlInput.onChange(event.target.value)}
      onBlur={urlInput.onBlur}
      label={replacing ? "New webhook URL" : "Webhook URL"}
      type="url"
      placeholder="https://"
      autoComplete="off"
      fullWidth
      size="small"
      disabled={disabled}
      error={!!urlState.error}
      helperText={
        urlState.error?.message ||
        (replacing ? "Leave blank to keep the saved URL." : undefined)
      }
    />
  );

  if (rowType === "sessions") {
    return (
      <Box sx={{ display: "flex", flexDirection: "column", gap: 1, py: 2 }}>
        <Typography variant="subtitle2">Result webhook (optional)</Typography>
        <Typography variant="body2" color="text.secondary">
          Results of session tasks are not sent to a webhook.
        </Typography>
      </Box>
    );
  }

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 2, py: 2 }}>
      <Typography variant="subtitle2">Result webhook (optional)</Typography>
      <Typography variant="body2" color="text.secondary">
        Send each matching span or trace result to a public HTTPS address, in a
        signed request of its own.
      </Typography>
      {saved && !replacing && !clearing && (
        <Box sx={statusBoxSx} data-testid="task-webhook-saved">
          <Box sx={{ flex: "1 1 200px", minWidth: 0 }}>
            <Typography variant="body2" fontWeight={600}>
              Webhook set
            </Typography>
            <Typography variant="caption" color="text.secondary">
              The URL stays hidden because it can contain a token.
            </Typography>
          </Box>
          <Stack direction="row" gap={1}>
            <Button
              type="button"
              size="small"
              variant="outlined"
              color="inherit"
              disabled={disabled}
              onClick={startReplace}
              aria-label="Replace webhook URL"
            >
              Replace
            </Button>
            <Button
              type="button"
              size="small"
              variant="outlined"
              color="error"
              disabled={disabled}
              onClick={startClear}
              aria-label="Clear webhook"
            >
              Clear
            </Button>
          </Stack>
        </Box>
      )}
      {clearing && (
        <Box sx={statusBoxSx} data-testid="task-webhook-clearing">
          <Box sx={{ flex: "1 1 200px", minWidth: 0 }}>
            <Typography variant="body2" fontWeight={600}>
              Webhook will be removed
            </Typography>
            <Typography variant="caption" color="text.secondary">
              Delivery stops when you save this task.
            </Typography>
          </Box>
          <Button
            type="button"
            size="small"
            variant="outlined"
            color="inherit"
            disabled={disabled}
            onClick={undoClear}
          >
            Undo
          </Button>
        </Box>
      )}
      {saved && !clearing && signingSecret && (
        <Box sx={statusBoxSx} data-testid="task-webhook-secret">
          <Box sx={{ flex: "1 1 200px", minWidth: 0 }}>
            <Typography variant="body2" fontWeight={600}>
              Signing secret
            </Typography>
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ overflowWrap: "anywhere" }}
            >
              {`X-FutureAGI-Signature is "v1=" and the hex HMAC-SHA256, with this secret, of the X-FutureAGI-Timestamp header, a dot and the request body.`}
            </Typography>
          </Box>
          <Button
            type="button"
            size="small"
            variant="outlined"
            color="inherit"
            aria-label="Copy signing secret"
            onClick={async () => {
              const ok = await copyToClipboard(signingSecret);
              setCopied(ok ? "Copied" : "Copy failed");
            }}
          >
            {copied || "Copy"}
          </Button>
        </Box>
      )}
      {(!saved || replacing) && urlField}
      {replacing && (
        <Box>
          <Button
            type="button"
            size="small"
            variant="text"
            color="inherit"
            disabled={disabled}
            onClick={keepSaved}
          >
            Keep saved URL
          </Button>
        </Box>
      )}
      {showRule && (
        <>
          {field("webhook_condition.eval_config_id", "Webhook evaluation", {
            select: true,
            SelectProps: { native: true },
            InputLabelProps: { shrink: true },
            children: (
              <>
                <option value="">Select evaluation</option>
                {evals.map((evaluation) => (
                  <option key={evaluation.id} value={evaluation.id}>
                    {evaluation.name ||
                      evaluation.eval_template_name ||
                      "Evaluation"}
                  </option>
                ))}
              </>
            ),
          })}
          {field("webhook_condition.operator", "Webhook operator", {
            select: true,
            SelectProps: { native: true },
            InputLabelProps: { shrink: true },
            children: (
              <>
                <option value="">Select operator</option>
                <option value="gt">Greater than</option>
                <option value="lt">Less than</option>
                <option value="eq">Equals</option>
                <option value="fail">Fail (boolean false)</option>
              </>
            ),
          })}
          {operator !== "fail" &&
            field("webhook_condition.value", "Webhook value", {
              helperText:
                operator === "eq"
                  ? "Text, JSON number or boolean; quote numeric strings."
                  : "Numeric threshold",
            })}
          <Typography variant="caption" color="text.secondary">
            Results include evaluation values and explanations. Delivery retries
            once; the receiving endpoint should tolerate duplicates.
            {saved
              ? " Use Clear to turn delivery off."
              : " The signing secret is shown here once the task is saved. Clear the URL to disable."}
          </Typography>
        </>
      )}
    </Box>
  );
};

TaskWebhookFields.propTypes = {
  control: PropTypes.object.isRequired,
  disabled: PropTypes.bool,
};

export default TaskWebhookFields;
