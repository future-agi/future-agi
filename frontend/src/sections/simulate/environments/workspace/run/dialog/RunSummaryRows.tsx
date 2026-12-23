import { Box, Stack, Typography } from "@mui/material";
import StatusBadge from "src/components/status-badge/StatusBadge";
import type { HarnessRunPlanBlockerApi } from "src/generated/api-contracts/api.schemas";
import { RUN_DIALOG_COPY as COPY } from "../../workspace.constants";
import {
  LIVE_RUN_PLAN_COPY,
  READINESS_LINE_STATUS,
  READINESS_LINE_STATUS_ROLE,
  formatExecutionLimits as formatExecutionLimitsJs,
} from "../liveRunPlan.constants";
import { askedScenarioCount, conversationsCount } from "./runCounts";
import type { ReadyView, RunEnv, RunPlan, RunScope } from "./runDialog.types";

type LimitOverrides = {
  callTimeoutSeconds?: number | null;
  maxTurns?: number | null;
  jobMaxDurationSeconds?: number | null;
};

// Its `= null` defaults read as the type `null` from here.
const formatExecutionLimits = formatExecutionLimitsJs as unknown as (
  limits: LimitOverrides,
) => string | null;

/** Why the run can't start, and how many scenarios that holds back when the held-back box above doesn't say. */
export function RunHoldSummary({
  scope,
  blocked,
  plan,
  planBlockers,
  readyView,
}: {
  scope: RunScope;
  blocked: string | null;
  plan?: RunPlan;
  planBlockers: HarnessRunPlanBlockerApi[];
  readyView: ReadyView | null;
}) {
  const heldBackCount = scope.selection?.held_back?.count ?? 0;
  if (!planBlockers.length && !readyView?.holdsRun && !(heldBackCount > 0))
    return null;
  const cantStartReason =
    planBlockers[0]?.message ||
    readyView?.stateReason ||
    readyView?.open?.find(
      (item) => item.status === READINESS_LINE_STATUS.BLOCKED,
    )?.reason ||
    blocked ||
    null;
  const planHeldBack = plan?.held_back ?? 0;
  const unnamedHeldBack =
    planHeldBack > 0 ? planHeldBack : askedScenarioCount(scope);
  const fallbackHeldBackCount = heldBackCount > 0 ? 0 : unnamedHeldBack;
  return (
    <>
      <Stack
        direction="row"
        spacing={1.5}
        alignItems="center"
        data-testid="run-plan-cant-start-summary"
      >
        <Typography
          sx={{
            typography: "s3",
            color: "text.secondary",
            width: 96,
            flexShrink: 0,
          }}
        >
          {LIVE_RUN_PLAN_COPY.readinessSummaryLabel}
        </Typography>
        <Stack
          direction="row"
          spacing={0.75}
          alignItems="center"
          sx={{ minWidth: 0, flex: 1 }}
        >
          <Box sx={{ flexShrink: 0 }}>
            <StatusBadge
              status={READINESS_LINE_STATUS.BLOCKED}
              role={READINESS_LINE_STATUS_ROLE[READINESS_LINE_STATUS.BLOCKED]}
              label={LIVE_RUN_PLAN_COPY.cantStartTitle}
              variant="dot"
            />
          </Box>
          {cantStartReason && (
            <Typography
              noWrap
              sx={{
                typography: "s3",
                color: "text.secondary",
                minWidth: 0,
              }}
            >
              {`· ${cantStartReason}`}
            </Typography>
          )}
        </Stack>
      </Stack>
      {fallbackHeldBackCount > 0 && (
        <Box
          data-testid="run-plan-held-back-summary"
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            p: 1.5,
          }}
        >
          <Typography sx={{ typography: "s2", mb: cantStartReason ? 0.75 : 0 }}>
            <Box component="span" sx={{ fontWeight: "fontWeightSemiBold" }}>
              {`${COPY.heldBackLabel} · ${fallbackHeldBackCount}`}
            </Box>
            <Box component="span" sx={{ color: "text.secondary" }}>
              {` · ${LIVE_RUN_PLAN_COPY.heldBackSubtitle}`}
            </Box>
          </Typography>
          {cantStartReason && (
            <Stack direction="row" spacing={1} alignItems="center">
              <StatusBadge
                status={READINESS_LINE_STATUS.BLOCKED}
                role={READINESS_LINE_STATUS_ROLE[READINESS_LINE_STATUS.BLOCKED]}
                label=""
                variant="dot"
                sx={{ gap: 0, flexShrink: 0 }}
              />
              <Typography
                noWrap
                sx={{
                  typography: "s3",
                  color: "text.primary",
                  flex: 1,
                  minWidth: 0,
                }}
              >
                {cantStartReason}
              </Typography>
              <Typography
                sx={{
                  typography: "s3",
                  color: "text.secondary",
                  flexShrink: 0,
                }}
              >
                {LIVE_RUN_PLAN_COPY.heldBackScenariosCount(
                  fallbackHeldBackCount,
                )}
              </Typography>
            </Stack>
          )}
        </Box>
      )}
    </>
  );
}

/** How many conversations the run makes, and the limits each one and the whole run keep. */
export function RunSizeRows({
  scope,
  held,
  plan,
  runnable,
  trials,
  shownTrials,
  env,
  executionLimits,
}: {
  scope: RunScope;
  held: boolean;
  plan?: RunPlan;
  runnable: number | null;
  // The trials the run plan holds.
  trials: number;
  // The ones the run makes: a benchmark release's own, else the same.
  shownTrials: number;
  env?: RunEnv;
  executionLimits: LimitOverrides | null;
}) {
  const conversations = conversationsCount(scope, {
    held,
    plan,
    trials,
    runnable,
  });
  const executionLimitsText = formatExecutionLimits({
    callTimeoutSeconds: executionLimits?.callTimeoutSeconds ?? null,
    maxTurns:
      executionLimits?.maxTurns ?? env?.endConditions?.max_turns ?? null,
    jobMaxDurationSeconds:
      executionLimits?.jobMaxDurationSeconds ??
      env?.endConditions?.max_duration_seconds ??
      null,
  });
  return (
    <>
      {conversations != null && runnable != null && (
        <Stack
          direction="row"
          spacing={1.5}
          alignItems="center"
          data-testid="run-plan-conversations"
        >
          <Typography
            sx={{
              typography: "s3",
              color: "text.secondary",
              width: 96,
              flexShrink: 0,
            }}
          >
            {LIVE_RUN_PLAN_COPY.conversationsLabel}
          </Typography>
          <Typography sx={{ typography: "s2", color: "text.primary" }}>
            {LIVE_RUN_PLAN_COPY.conversationsFormula(
              shownTrials,
              runnable,
              conversations,
            )}
          </Typography>
        </Stack>
      )}
      {executionLimitsText && (
        <Stack
          direction="row"
          spacing={1.5}
          alignItems="center"
          data-testid="run-plan-limits"
        >
          <Typography
            sx={{
              typography: "s3",
              color: "text.secondary",
              width: 96,
              flexShrink: 0,
            }}
          >
            {LIVE_RUN_PLAN_COPY.limitsLabel}
          </Typography>
          <Typography sx={{ typography: "s2", color: "text.primary" }}>
            {executionLimitsText}
          </Typography>
        </Stack>
      )}
    </>
  );
}
