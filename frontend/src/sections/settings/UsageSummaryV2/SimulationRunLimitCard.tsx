import { useEffect, useState } from "react";
import { enqueueSnackbar } from "notistack";
import {
  Alert,
  Box,
  Button,
  InputAdornment,
  Skeleton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Section from "src/components/section";
import {
  SIMULATION_CREDIT_RATE_LABEL,
  SIMULATION_CREDIT_USD,
  formatRunCreditsUsd,
  creditLimitInputValue,
  formatCreditLimit,
  parseCreditLimitInput,
  parseCredits,
} from "src/api/simulate-environments/runCost";
import {
  useSimulationRunPolicy,
  useUpdateSimulationRunPolicy,
} from "src/api/simulate-environments/runPolicy";
import type { SimulationRunPolicyApi } from "src/generated/api-contracts/api.schemas";

interface PolicyErrorShape {
  statusCode?: number;
  error?: string;
  message?: string;
  detail?: string;
}

function formatPolicyError(err: unknown): string {
  const e = (err ?? {}) as PolicyErrorShape;
  if (e.statusCode === 403) {
    return "Only workspace or organization admins can update the per-run limit.";
  }
  if (e.error === "run_limit_unavailable") {
    return "Run credit limits are only available with cloud billing.";
  }
  return (
    e.message ||
    e.detail ||
    "Couldn't save the per-run limit. Try again in a moment."
  );
}

type RunKind = SimulationRunPolicyApi["limited_runs"][number];

const RUN_NAMES: Record<RunKind, string> = {
  environment: "environment run",
  voice: "voice simulation",
  text: "text simulation",
};

/** What a server that does not send `limited_runs` yet holds the limit for. */
const LIMITED_BEFORE: RunKind[] = ["environment", "voice"];

/** Two sentences: for which runs the limit holds, and which start without it. */
function describeLimitedRuns(limited: RunKind[]): [string, string | null] {
  const runs = limited.map((kind) => RUN_NAMES[kind]);
  const holds = [runs.slice(0, -1).join(", "), ...runs.slice(-1)]
    .filter(Boolean)
    .join(" or ");
  const others = (["voice", "text"] as const).filter(
    (kind) => !limited.includes(kind),
  );
  const names = others.join(" and ");
  // Where the server does not name voice, some voice runs are limited all the same.
  const state = others.includes("voice") ? "can go over it" : "are not limited";
  return [
    `The most one ${holds} can use at standard rates.`,
    names
      ? `${names[0].toUpperCase()}${names.slice(1)} simulations outside an environment ${state}.`
      : null,
  ];
}

/**
 * Workspace per-run simulation credit ceiling card on Settings -> Usage Summary.
 * The card names the runs that the server holds it for, and those that start
 * without a limit.
 * Hidden when cloud billing is off (`billing_active !== true`). Admins can set
 * or clear `max_run_credits`; members see the active limit read-only.
 */
export default function SimulationRunLimitCard() {
  const policyQuery = useSimulationRunPolicy();
  const updatePolicy = useUpdateSimulationRunPolicy();

  const policy = policyQuery.data;
  // The limit is stored as a decimal, so it can arrive as "130.00"; it reads as 130.
  const serverLimit = parseCredits(policy?.max_run_credits);
  const serverValue = creditLimitInputValue(serverLimit);

  const [inputValue, setInputValue] = useState(serverValue);
  const [saveError, setSaveError] = useState<string | null>(null);

  useEffect(() => {
    setInputValue(serverValue);
  }, [serverValue]);

  if (policyQuery.isLoading) {
    return (
      <Box sx={{ mt: 4 }}>
        <Skeleton variant="rounded" height={116} />
      </Box>
    );
  }

  if (policyQuery.isError || !policy || policy.billing_active !== true) {
    return null;
  }

  const [limitHolds, limitDoesNotHold] = describeLimitedRuns(
    policy.limited_runs ?? LIMITED_BEFORE,
  );
  const typed = parseCreditLimitInput(inputValue);
  const validationError = typed.error;
  const parsedValue = typed.value;

  const unchanged = !validationError && parsedValue === serverLimit;

  const handleSave = () => {
    if (validationError || unchanged) return;
    setSaveError(null);
    updatePolicy.mutate(parsedValue, {
      onSuccess: (updated) => {
        setSaveError(null);
        enqueueSnackbar(
          parseCredits(updated.max_run_credits) != null
            ? `Max credits per run set to ${formatCreditLimit(updated.max_run_credits)}`
            : "Max credits per run cleared",
          { variant: "success" },
        );
      },
      onError: (err) => {
        setSaveError(formatPolicyError(err));
      },
    });
  };

  return (
    <Box sx={{ mt: 4 }} data-testid="simulation-run-limit-card">
      <Stack spacing={0.25} sx={{ mb: 1.5 }}>
        <Typography sx={{ typography: "m1", fontWeight: 600 }}>
          Simulation limits
        </Typography>
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          Members can lower a run&apos;s limit, never raise it.
        </Typography>
      </Stack>

      <Section variant="panel">
        <Stack
          direction={{ xs: "column", sm: "row" }}
          alignItems={{ xs: "flex-start", sm: "center" }}
          justifyContent="space-between"
          spacing={2}
        >
          <Box minWidth={0}>
            <Typography sx={{ typography: "s1", fontWeight: 600 }}>
              Max credits per run
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              {limitHolds} Leave empty for no workspace limit.
            </Typography>
            {limitDoesNotHold && (
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                {limitDoesNotHold}
              </Typography>
            )}
          </Box>

          {policy.can_edit ? (
            <Stack
              direction="row"
              alignItems="center"
              spacing={1.25}
              useFlexGap
              flexWrap="wrap"
              sx={{ flexShrink: 0 }}
            >
              <TextField
                size="small"
                value={inputValue}
                placeholder="No limit"
                disabled={updatePolicy.isPending}
                onChange={(event) => {
                  setInputValue(event.target.value);
                  setSaveError(null);
                }}
                error={Boolean(validationError || saveError)}
                inputProps={{
                  inputMode: "decimal",
                  "aria-label": "Max credits per run",
                  "data-testid": "run-policy-max-credits-input",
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
                  width: 190,
                  "& .MuiInputBase-input": {
                    typography: "s2",
                    textAlign: "right",
                    fontVariantNumeric: "tabular-nums",
                  },
                }}
              />
              <Typography
                data-testid="run-policy-usd-equivalent"
                sx={{
                  typography: "s3",
                  color: "text.secondary",
                  whiteSpace: "nowrap",
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {parsedValue != null
                  ? `≈ ${formatRunCreditsUsd(parsedValue)} (1 credit = $${SIMULATION_CREDIT_USD})`
                  : `1 credit = $${SIMULATION_CREDIT_USD}`}
              </Typography>
              <Button
                variant="contained"
                size="small"
                data-testid="run-policy-save-btn"
                disabled={
                  updatePolicy.isPending ||
                  Boolean(validationError) ||
                  unchanged
                }
                onClick={handleSave}
                sx={{ whiteSpace: "nowrap" }}
              >
                {updatePolicy.isPending ? "Saving…" : "Save limit"}
              </Button>
            </Stack>
          ) : (
            <Stack
              alignItems={{ xs: "flex-start", sm: "flex-end" }}
              spacing={0.25}
            >
              <Typography
                data-testid="run-policy-readonly-value"
                sx={{
                  typography: "s1",
                  fontWeight: 600,
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {serverLimit != null
                  ? `${formatCreditLimit(serverLimit)} credits (${SIMULATION_CREDIT_RATE_LABEL})`
                  : "No limit"}
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                Only workspace or organization admins can change this limit.
              </Typography>
            </Stack>
          )}
        </Stack>

        {(validationError || saveError) && (
          <Alert
            severity="error"
            data-testid="run-policy-error"
            sx={{ mt: 1.5 }}
          >
            <Typography sx={{ typography: "s3" }}>
              {validationError || saveError}
            </Typography>
          </Alert>
        )}
      </Section>
    </Box>
  );
}
