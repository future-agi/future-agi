import {
  Alert,
  Box,
  InputAdornment,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { formatRunCreditsRange } from "src/api/simulate-environments/runCost";
import type { HarnessRunCostEstimateApi } from "src/generated/api-contracts/api.schemas";
import {
  unavailableCostReasonText,
  validateRunMaxCredits,
} from "./runCostValidation";

const STOP_AT_TOOLTIP_VOICE =
  "Credits used at list rates (simulation + platform evaluations, before your monthly free tier). New calls stop once billed spend plus held pending evaluations reaches this limit. Running calls finish.";

const STOP_AT_TOOLTIP_CHAT =
  "Credits used at list rates (simulation + platform evaluations, before your monthly free tier). New scenarios stop once billed spend plus held pending evaluations reaches this limit. Running scenarios finish.";

const OPTION_A_LIMIT_NOTE_VOICE =
  "At the limit, new calls stop while running calls finish. Pending evaluations count toward the limit at list rates.";

const OPTION_A_LIMIT_NOTE_CHAT =
  "At the limit, new scenarios stop while running scenarios finish. Pending evaluations count toward the limit at list rates.";

function formatAssumptions(assumptions: string[], voice?: boolean): string {
  const joined = assumptions.join(" ");
  if (voice !== false) return joined;
  return joined
    .replace(
      /\band voice-platform minutes aren't included\b/gi,
      "isn't included",
    )
    .replace(/\s+and voice-platform minutes\b/gi, "")
    .replace(/\bper-call\b/gi, "per-scenario");
}

export interface RunCostSectionProps {
  cost: HarnessRunCostEstimateApi | null | undefined;
  value: string;
  onChange: (next: string) => void;
  totalCalls?: number | null;
  voice?: boolean;
  disabled?: boolean;
  serverError?: string | null;
}

/**
 * Cost section in the Run simulation dialog: history-based credit range at
 * list rates (or an honest "Can't estimate" state) plus the per-run Stop at
 * credit limit capped by the workspace maximum.
 */
export default function RunCostSection({
  cost,
  value,
  onChange,
  totalCalls = null,
  voice,
  disabled = false,
  serverError = null,
}: RunCostSectionProps) {
  if (!cost || cost.reason === "billing_off") return null;

  const validation = validateRunMaxCredits(value, cost, voice);
  const inputError = validation.error || serverError;
  const unavailableLine = !cost.available
    ? unavailableCostReasonText(cost.reason, voice)
    : null;

  const effectiveLimit = validation.error
    ? null
    : validation.value ?? cost.max_allowed ?? null;

  const isChat = voice === false;
  const stopAtTooltip = isChat ? STOP_AT_TOOLTIP_CHAT : STOP_AT_TOOLTIP_VOICE;
  const limitNote = isChat
    ? OPTION_A_LIMIT_NOTE_CHAT
    : OPTION_A_LIMIT_NOTE_VOICE;

  let coversText: string | null = null;
  if (
    cost.available &&
    effectiveLimit != null &&
    cost.high != null &&
    effectiveLimit < cost.high &&
    cost.per_call_high != null &&
    cost.per_call_high > 0
  ) {
    const calls =
      totalCalls != null && totalCalls > 0
        ? totalCalls
        : Math.round(cost.high / cost.per_call_high);
    if (calls > 0) {
      const covered = Math.max(
        0,
        Math.min(calls, Math.floor(effectiveLimit / cost.per_call_high)),
      );
      const unit = isChat
        ? calls === 1
          ? "scenario"
          : "scenarios"
        : calls === 1
          ? "call"
          : "calls";
      coversText = `Covers ~${covered.toLocaleString("en-US")} of ${calls.toLocaleString("en-US")} ${unit}`;
    }
  }

  return (
    <Stack
      spacing={1.25}
      data-testid="run-cost-section"
      sx={{
        pt: 1.5,
        borderTop: "1px solid",
        borderColor: "divider",
      }}
    >
      <Typography sx={{ typography: "m3" }}>Cost</Typography>

      <Stack spacing={0.5}>
        <Stack
          direction="row"
          alignItems="baseline"
          justifyContent="space-between"
          spacing={1.5}
        >
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            Estimated cost
          </Typography>
          <Typography
            data-testid="run-cost-estimate"
            sx={{
              typography: "s1",
              fontWeight: 600,
              fontVariantNumeric: "tabular-nums",
              textAlign: "right",
            }}
          >
            {cost.available && cost.low != null && cost.high != null
              ? formatRunCreditsRange(cost.low, cost.high)
              : "Can't estimate"}
          </Typography>
        </Stack>

        {cost.available && cost.assumptions.length > 0 && (
          <Typography
            data-testid="run-cost-assumptions"
            sx={{ typography: "s3", color: "text.secondary" }}
          >
            {formatAssumptions(cost.assumptions, voice)}
          </Typography>
        )}

        {!cost.available && unavailableLine && (
          <Typography
            data-testid="run-cost-unavailable-reason"
            sx={{ typography: "s3", color: "text.secondary" }}
          >
            {unavailableLine}
          </Typography>
        )}
      </Stack>

      <Stack
        direction="row"
        alignItems="flex-start"
        justifyContent="space-between"
        spacing={2}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.5}
          sx={{ pt: 0.875, flexShrink: 0 }}
        >
          <Typography
            component="label"
            htmlFor="run-stop-at-credits"
            sx={{ typography: "s2", color: "text.secondary" }}
          >
            Stop at
          </Typography>
          <Tooltip arrow title={stopAtTooltip}>
            <Box
              component="span"
              tabIndex={0}
              aria-label="How the run limit works"
              sx={{
                display: "inline-flex",
                color: "text.tertiary",
                cursor: "help",
              }}
            >
              <Iconify icon="solar:info-circle-linear" width={14} />
            </Box>
          </Tooltip>
        </Stack>

        <Box sx={{ width: 200, flexShrink: 0 }}>
          <TextField
            id="run-stop-at-credits"
            size="small"
            fullWidth
            value={value}
            disabled={disabled}
            placeholder={
              cost.max_allowed != null ? String(cost.max_allowed) : "No limit"
            }
            onChange={(event) => onChange(event.target.value)}
            error={Boolean(inputError)}
            inputProps={{
              inputMode: "numeric",
              "aria-label": "Stop at credits",
              "data-testid": "run-max-credits-input",
            }}
            InputProps={{
              endAdornment: (
                <InputAdornment position="end">
                  <Typography
                    sx={{ typography: "s3", color: "text.secondary" }}
                  >
                    credits
                  </Typography>
                </InputAdornment>
              ),
            }}
            sx={{
              "& .MuiInputBase-input": {
                typography: "s2",
                textAlign: "right",
                fontVariantNumeric: "tabular-nums",
              },
            }}
          />
          {cost.max_allowed != null && !inputError && (
            <Typography
              data-testid="run-cost-max-allowed"
              sx={{
                typography: "s3",
                color: "text.tertiary",
                textAlign: "right",
                mt: 0.5,
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {`max ${cost.max_allowed.toLocaleString("en-US")}`}
            </Typography>
          )}
        </Box>
      </Stack>

      {inputError && (
        <Alert severity="error" data-testid="run-cost-error">
          <Typography sx={{ typography: "s3" }}>{inputError}</Typography>
        </Alert>
      )}

      {coversText && (
        <Typography
          data-testid="run-cost-covers"
          sx={{
            typography: "s3",
            fontWeight: 500,
            color: "status.warning.fg",
            textAlign: "right",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {coversText}
        </Typography>
      )}

      {effectiveLimit != null && !inputError && (
        <Typography
          data-testid="run-cost-limit-note"
          sx={{ typography: "s3", color: "text.tertiary" }}
        >
          {limitNote}
        </Typography>
      )}
    </Stack>
  );
}
