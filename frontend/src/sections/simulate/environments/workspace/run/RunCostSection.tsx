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
import {
  SIMULATION_CREDIT_RATE_LABEL,
  creditLimitInputValue,
  formatCreditLimit,
  formatRunCreditsUsd,
  parseCredits,
} from "src/api/simulate-environments/runCost";
import type { HarnessRunCostEstimateApi } from "src/generated/api-contracts/api.schemas";
import { validateRunMaxCredits } from "./runCostValidation";

const STOP_AT_TOOLTIP = `Simulation credits used at standard rates (1 simulation credit = ${formatRunCreditsUsd(1)}, covering active sandbox compute, model credits, and Evals before included plan allowances). New calls stop once billed spend plus held pending evaluations reaches this limit. Running calls finish.`;

const OPTION_A_LIMIT_NOTE =
  "At the limit, new calls stop while running calls finish. Pending evaluations count toward the limit at standard rates.";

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
 * Cost section in the Run simulation dialog: total calls and the per-run Stop at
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

  const maxAllowed = parseCredits(cost.max_allowed);
  const high = parseCredits(cost.high);
  const perCallHigh = parseCredits(cost.per_call_high);
  const effectiveLimit = validation.error
    ? null
    : validation.value ?? maxAllowed;

  let coversText: string | null = null;
  if (
    cost.available &&
    effectiveLimit != null &&
    high != null &&
    effectiveLimit < high &&
    perCallHigh != null &&
    perCallHigh > 0
  ) {
    const calls =
      totalCalls != null && totalCalls > 0
        ? totalCalls
        : Math.round(high / perCallHigh);
    if (calls > 0) {
      const covered = Math.max(
        0,
        Math.min(calls, Math.floor(effectiveLimit / perCallHigh)),
      );
      coversText = `Covers ~${covered.toLocaleString("en-US")} of ${calls.toLocaleString("en-US")} ${calls === 1 ? "call" : "calls"}`;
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
      <Typography
        data-testid="run-cost-basis-note"
        sx={{ typography: "s3", color: "text.secondary" }}
      >
        RL environments bill active sandbox minutes plus model credits and
        Evals.
      </Typography>

      {totalCalls != null && totalCalls > 0 && (
        <Stack
          direction="row"
          alignItems="baseline"
          justifyContent="space-between"
          spacing={1.5}
        >
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            Total calls
          </Typography>
          <Typography
            data-testid="run-cost-total-calls"
            sx={{
              typography: "s1",
              fontWeight: 600,
              fontVariantNumeric: "tabular-nums",
              textAlign: "right",
            }}
          >
            {totalCalls.toLocaleString("en-US")}
          </Typography>
        </Stack>
      )}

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
          <Tooltip arrow title={STOP_AT_TOOLTIP}>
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
              maxAllowed != null
                ? creditLimitInputValue(maxAllowed)
                : "No limit"
            }
            onChange={(event) => onChange(event.target.value)}
            error={Boolean(inputError)}
            inputProps={{
              inputMode: "decimal",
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
          {maxAllowed != null && !inputError && (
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
              {`max ${formatCreditLimit(maxAllowed)} (${formatRunCreditsUsd(maxAllowed)})`}
            </Typography>
          )}
          {effectiveLimit != null && !inputError && (
            <Typography
              data-testid="run-cost-usd-equivalent"
              sx={{
                typography: "s3",
                color: "text.tertiary",
                textAlign: "right",
                mt: 0.25,
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {`= ${formatRunCreditsUsd(effectiveLimit)} (${SIMULATION_CREDIT_RATE_LABEL})`}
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
          {OPTION_A_LIMIT_NOTE}
        </Typography>
      )}
    </Stack>
  );
}
