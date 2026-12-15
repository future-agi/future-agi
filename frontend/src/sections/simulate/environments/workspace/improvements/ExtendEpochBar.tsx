import { useEffect, useMemo, useState } from "react";
import { Box, Button, Stack, Typography } from "@mui/material";
import { enqueueSnackbar } from "notistack";

import Iconify from "src/components/iconify";
import type { AgentFixRunDetailApi } from "src/generated/api-contracts/api.schemas";
import {
  fixErrorOf,
  useContinueFixRun,
} from "src/api/simulate-environments/fixRuns";

import ViewerLock from "../../components/ViewerLock";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../workspace.constants";

import { ExtendEpochFields } from "./ExtendEpochControls";
import {
  MAX_LINEAGE_CREDITS,
  buildExtendPlan,
  resolveContinuePayload,
  resolveSelections,
} from "./extendEpoch";
import { formatCredits, formatMinutes, winnerOf } from "./fixRunView";

export default function ExtendEpochBar({
  fix,
}: {
  fix: AgentFixRunDetailApi;
}) {
  const { canRun } = useSimulationAccess();
  const cont = useContinueFixRun(fix);

  const plan = useMemo(() => buildExtendPlan(fix), [fix]);
  const [selectedBudget, setSelectedBudget] = useState<number>(
    () => plan?.defaultBudget ?? 0,
  );
  const [selectedMinutes, setSelectedMinutes] = useState<number>(
    () => plan?.defaultExtraMinutes ?? 0,
  );
  const planBudgetDefault = plan?.defaultBudget ?? 0;
  const planMinutesDefault = plan?.defaultExtraMinutes ?? 0;
  const planCap = plan?.currentCap ?? 0;
  useEffect(() => {
    setSelectedBudget(planBudgetDefault);
    setSelectedMinutes(planMinutesDefault);
  }, [fix.id, fix.state, planCap, planBudgetDefault, planMinutesDefault]);

  if (!plan) return null;

  const { effectiveBudget, effectiveMinutes } = resolveSelections(
    plan,
    selectedBudget,
    selectedMinutes,
  );
  const payload = resolveContinuePayload({
    plan,
    selectedBudget: effectiveBudget,
    selectedMinutes: effectiveMinutes,
    notifyMe: fix.notify_me,
  });
  if (!payload) return null;

  const hasWinner = Boolean(winnerOf(fix));
  const addsUpTo =
    effectiveBudget > 0
      ? Math.max(0, Math.round(effectiveBudget - plan.lineageSpent))
      : 0;

  let heading = "Raise budget and continue";
  if (plan.isOutOfTime) {
    heading = hasWinner
      ? "Stopped at time limit — add time to keep exploring or ship the winner"
      : "Add time and continue";
  } else if (hasWinner) {
    heading =
      "Stopped at budget — raise budget or time to keep exploring, or ship the winner";
  }

  let subtitle: string;
  if (plan.isOutOfTime && !plan.canAddCredits) {
    subtitle = `Budget already at max ${formatCredits(MAX_LINEAGE_CREDITS)} (${formatCredits(plan.lineageSpent)} spent). Adds +${formatMinutes(effectiveMinutes)} and resumes from checkpoint.`;
  } else if (plan.isOutOfTime) {
    const budgetPart =
      effectiveBudget > 0
        ? ` and raises total budget to ${formatCredits(effectiveBudget)}`
        : "";
    subtitle = `Total budget ${formatCredits(plan.currentCap)} (${formatCredits(plan.lineageSpent)} spent). Adds +${formatMinutes(effectiveMinutes)}${budgetPart} and resumes from checkpoint.`;
  } else {
    const timePart =
      effectiveMinutes > 0 ? ` and +${formatMinutes(effectiveMinutes)}` : "";
    subtitle = `Total budget ${formatCredits(plan.currentCap)} (${formatCredits(plan.lineageSpent)} spent total). Adds up to ${addsUpTo.toLocaleString("en-US")} credits${timePart} and resumes from checkpoint.`;
  }

  const buttonLabel = cont.isPending
    ? "Starting..."
    : plan.isOutOfTime
      ? effectiveBudget > 0
        ? "Extend and continue"
        : "Add time and continue"
      : effectiveMinutes > 0
        ? "Extend and continue"
        : "Raise budget and continue";

  const handleContinue = () => {
    cont.mutate(payload, {
      onError: (err) => {
        enqueueSnackbar(
          fixErrorOf(err).message || "Could not continue this epoch",
          { variant: "error" },
        );
      },
    });
  };

  return (
    <Box
      data-testid="extend-epoch-bar"
      sx={{
        mb: 2,
        p: 2,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        bgcolor: "background.paper",
      }}
    >
      <Stack
        direction={{ xs: "column", sm: "row" }}
        alignItems={{ xs: "flex-start", sm: "center" }}
        justifyContent="space-between"
        spacing={2}
      >
        <Box minWidth={0}>
          <Typography sx={{ typography: "s2", fontWeight: 600 }}>
            {heading}
          </Typography>
          <Typography
            sx={{
              typography: "s3",
              color: "text.secondary",
              mt: 0.25,
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {subtitle}
          </Typography>
        </Box>
        <Stack
          direction="row"
          alignItems="center"
          flexWrap="wrap"
          spacing={1}
          sx={{ flexShrink: 0 }}
        >
          <ExtendEpochFields
            plan={plan}
            budget={effectiveBudget}
            minutes={effectiveMinutes}
            onBudgetChange={setSelectedBudget}
            onMinutesChange={setSelectedMinutes}
          />
          <ViewerLock locked={!canRun} title={WORKSPACE_COPY.viewer.run}>
            <Button
              size="small"
              // eslint-disable-next-line no-restricted-syntax -- ds: primary vs secondary CTA priority
              variant={hasWinner ? "outlined" : "contained"}
              color="primary"
              disabled={!canRun || cont.isPending}
              startIcon={<Iconify icon="solar:play-linear" width={16} />}
              onClick={handleContinue}
            >
              {buttonLabel}
            </Button>
          </ViewerLock>
        </Stack>
      </Stack>
    </Box>
  );
}
