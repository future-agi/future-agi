import { useEffect, useState } from "react";
import { Link as RouterLink } from "react-router-dom";
import {
  Box,
  Button,
  InputAdornment,
  Link,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { useResumeRun } from "src/api/simulate-environments/rerunScenarios";
import {
  MAX_RUN_CREDITS,
  creditLimitInputValue,
  formatCreditLimit,
  parseCreditLimitInput,
  parseCredits,
} from "src/api/simulate-environments/runCost";
import { useSimulationRunPolicy } from "src/api/simulate-environments/runPolicy";
import type { RunCostSummaryApi } from "src/generated/api-contracts/api.schemas";
import ViewerLock from "../../../components/ViewerLock";
import useSimulationAccess from "../../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../../workspace.constants";

interface RefusalShape {
  error?: string;
  message?: string;
  detail?: string;
  max_allowed?: number | string | null;
  current_usage?: number | string | null;
}

function formatResumeRefusal(err: unknown): string {
  const e = (err ?? {}) as RefusalShape;
  if (e.message) return e.message;
  if (e.detail) return e.detail;
  switch (e.error) {
    case "run_limit_too_low":
      return parseCredits(e.current_usage) != null
        ? `Enter a limit above the ${formatCreditLimit(e.current_usage)} credits already used.`
        : "Enter a limit above the credits already used on this run.";
    case "run_limit_over_policy":
      return parseCredits(e.max_allowed) != null
        ? `Cannot exceed the workspace maximum of ${formatCreditLimit(e.max_allowed)} credits per run.`
        : "Exceeds the workspace maximum credits per run.";
    case "run_limit_reached":
      return "Raise the run limit above current spend to continue.";
    case "run_limit_unpriced":
      return "No price is set for this simulation, so a credit limit cannot be enforced.";
    case "run_limit_unavailable":
      return "Run credit limits are unavailable on this deployment.";
    default:
      return "Couldn't resume this run. Try again in a moment.";
  }
}

function suggestedNewLimit(
  cost: RunCostSummaryApi,
  policyMax: number | null,
): string {
  const spentFloor = Math.floor(parseCredits(cost.credits) ?? 0) + 1;
  const currentMax = parseCredits(cost.max_credits) ?? 0;
  const doubled = Math.max(spentFloor, currentMax > 0 ? currentMax * 2 : 100);
  if (policyMax != null) {
    if (policyMax < spentFloor) return "";
    return creditLimitInputValue(Math.min(doubled, policyMax));
  }
  return creditLimitInputValue(Math.min(doubled, MAX_RUN_CREDITS));
}

export interface StoppedAtLimitBannerProps {
  executionId: string;
  cost: RunCostSummaryApi | null | undefined;
  live?: boolean;
  /** Whether the run still has unstarted calls that can be resumed. Defaults to true. */
  resumable?: boolean;
  /** Optional policy ceiling override for unit tests. */
  policyMaxOverride?: number | null;
}

/**
 * Full-width warning banner shown under the run header when a run stopped at
 * its per-run credit limit ("Raise limit and continue") or at the workspace
 * allowance (plain "Resume").
 */
export default function StoppedAtLimitBanner({
  executionId,
  cost,
  live = false,
  resumable = true,
  policyMaxOverride = undefined,
}: StoppedAtLimitBannerProps) {
  const access = useSimulationAccess();
  const [raising, setRaising] = useState(false);
  const [limitInput, setLimitInput] = useState("");
  const [limitTouched, setLimitTouched] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);

  const isRunStop = cost?.stopped_by === "run_limit";
  const isOrgStop = cost?.stopped_by === "org_limit";

  useEffect(() => {
    setRaising(false);
    setLimitInput("");
    setLimitTouched(false);
    setSubmitError(null);
  }, [executionId]);

  const policyQuery = useSimulationRunPolicy({
    enabled: Boolean(
      isRunStop && !live && resumable && policyMaxOverride === undefined,
    ),
  });
  const policyMax =
    policyMaxOverride !== undefined
      ? policyMaxOverride
      : policyQuery.data?.billing_active
        ? parseCredits(policyQuery.data.max_run_credits)
        : null;

  useEffect(() => {
    if (!raising || limitTouched || !cost) return;
    setLimitInput(suggestedNewLimit(cost, policyMax));
  }, [raising, limitTouched, cost, policyMax]);

  const resume = useResumeRun(executionId, { suppressToast: isRunStop });

  if (!cost || cost.reason === "billing_off" || live) return null;
  if (!isRunStop && !isOrgStop) return null;

  const notStarted = cost.not_started ?? 0;
  const callNoun = notStarted === 1 ? "call" : "calls";

  const spent = parseCredits(cost.credits) ?? 0;
  const spentAtPolicyMax = policyMax != null && spent >= policyMax;

  let validationError: string | null = null;
  let parsedLimit: number | null = null;
  if (isRunStop && raising) {
    const typed = parseCreditLimitInput(limitInput);
    const num = typed.value;
    if (typed.error) {
      validationError = typed.error;
    } else if (num == null) {
      validationError = null;
    } else if (num <= spent) {
      validationError = `Must be above ${formatCreditLimit(spent)} credits already used.`;
    } else if (policyMax != null && num > policyMax) {
      validationError = `Cannot exceed the workspace maximum of ${formatCreditLimit(policyMax)} credits per run.`;
    } else {
      parsedLimit = num;
    }
  }

  const openRaise = () => {
    setSubmitError(null);
    setLimitTouched(false);
    setLimitInput(suggestedNewLimit(cost, policyMax));
    setRaising(true);
  };

  const handleRaiseSubmit = () => {
    if (parsedLimit == null) return;
    setSubmitError(null);
    resume.mutate(
      { maxCredits: parsedLimit },
      {
        onSuccess: () => {
          setRaising(false);
          setSubmitError(null);
        },
        onError: (err) => {
          setSubmitError(formatResumeRefusal(err));
        },
      },
    );
  };

  const handleOrgResume = () => {
    setSubmitError(null);
    resume.mutate(undefined, {
      onError: (err) => {
        setSubmitError(formatResumeRefusal(err));
      },
    });
  };

  const headline = isRunStop
    ? notStarted > 0
      ? `Stopped at limit · ${notStarted} ${callNoun} not started, not charged`
      : "Stopped at limit · no new calls started"
    : notStarted > 0
      ? `Stopped at workspace allowance · ${notStarted} ${callNoun} not started, not charged`
      : "Stopped at workspace allowance · no new calls started";

  return (
    <Box
      data-testid="stopped-at-limit-banner"
      data-stopped-by={cost.stopped_by}
      sx={{
        px: 3,
        py: 1.25,
        borderBottom: "1px solid",
        borderColor: "divider",
        bgcolor: "status.warning.bg",
        flexShrink: 0,
      }}
    >
      <Stack
        direction={{ xs: "column", sm: "row" }}
        alignItems={{ xs: "flex-start", sm: "center" }}
        justifyContent="space-between"
        spacing={1.5}
      >
        <Stack direction="row" alignItems="center" spacing={1.25} minWidth={0}>
          <Iconify
            icon="solar:wallet-money-linear"
            width={16}
            sx={{ color: "status.warning.fg", flexShrink: 0 }}
          />
          <Box minWidth={0}>
            <Typography sx={{ typography: "s2", fontWeight: 600 }}>
              {headline}
            </Typography>
            {resumable && isOrgStop && (
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                Your workspace reached its usage allowance. Finished calls are
                kept and will not be charged again.{" "}
                <Link
                  component={RouterLink}
                  to={paths.dashboard.settings.usageSummary}
                  underline="always"
                  sx={{ color: "inherit" }}
                >
                  View Usage &amp; Billing
                </Link>
              </Typography>
            )}
            {isRunStop && raising && spentAtPolicyMax && (
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                {`Spend has reached the workspace maximum of ${formatCreditLimit(policyMax)} credits per run. Ask an admin to raise it in `}
                <Link
                  component={RouterLink}
                  to={paths.dashboard.settings.usageSummary}
                  underline="always"
                  sx={{ color: "inherit" }}
                >
                  Usage &amp; Billing
                </Link>
                .
              </Typography>
            )}
          </Box>
        </Stack>

        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{ flexShrink: 0 }}
        >
          {resumable && isRunStop && !raising && (
            <ViewerLock
              locked={!access.canRun}
              title={WORKSPACE_COPY.viewer.run}
            >
              <Button
                size="small"
                variant="contained"
                color="primary"
                data-testid="raise-limit-open-btn"
                disabled={!access.canRun}
                onClick={openRaise}
                sx={{ whiteSpace: "nowrap" }}
              >
                Raise limit and continue
              </Button>
            </ViewerLock>
          )}

          {resumable && isRunStop && raising && (
            <>
              <TextField
                size="small"
                value={limitInput}
                disabled={resume.isPending || spentAtPolicyMax}
                onChange={(event) => {
                  setLimitTouched(true);
                  setLimitInput(event.target.value);
                  setSubmitError(null);
                }}
                error={Boolean(validationError || submitError)}
                inputProps={{
                  inputMode: "decimal",
                  "aria-label": "New credit limit",
                  "data-testid": "raise-limit-input",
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
                  width: 170,
                  bgcolor: "background.paper",
                  borderRadius: 1,
                  "& .MuiInputBase-input": {
                    typography: "s2",
                    textAlign: "right",
                    fontVariantNumeric: "tabular-nums",
                  },
                }}
              />
              <ViewerLock
                locked={!access.canRun}
                title={WORKSPACE_COPY.viewer.run}
              >
                <Button
                  size="small"
                  variant="contained"
                  color="primary"
                  data-testid="raise-limit-submit-btn"
                  disabled={
                    !access.canRun ||
                    resume.isPending ||
                    spentAtPolicyMax ||
                    parsedLimit == null
                  }
                  onClick={handleRaiseSubmit}
                  sx={{ whiteSpace: "nowrap" }}
                >
                  {resume.isPending ? "Continuing…" : "Continue"}
                </Button>
              </ViewerLock>
              <Button
                size="small"
                color="inherit"
                disabled={resume.isPending}
                onClick={() => {
                  setRaising(false);
                  setSubmitError(null);
                }}
              >
                Cancel
              </Button>
            </>
          )}

          {resumable && isOrgStop && (
            <ViewerLock
              locked={!access.canRun}
              title={WORKSPACE_COPY.viewer.run}
            >
              <Button
                size="small"
                variant="contained"
                color="primary"
                data-testid="org-limit-resume-btn"
                disabled={!access.canRun || resume.isPending}
                onClick={handleOrgResume}
                startIcon={<Iconify icon="solar:play-linear" width={15} />}
                sx={{ whiteSpace: "nowrap" }}
              >
                {resume.isPending ? "Resuming…" : "Resume"}
              </Button>
            </ViewerLock>
          )}
        </Stack>
      </Stack>

      {isRunStop && raising && (validationError || submitError) && (
        <Typography
          role="alert"
          data-testid="raise-limit-error"
          sx={{ typography: "s3", color: "error.main", mt: 0.75, pl: 3.25 }}
        >
          {validationError || submitError}
        </Typography>
      )}
      {isOrgStop && submitError && (
        <Typography
          role="alert"
          data-testid="raise-limit-error"
          sx={{ typography: "s3", color: "error.main", mt: 0.75, pl: 3.25 }}
        >
          {submitError}
        </Typography>
      )}
    </Box>
  );
}
