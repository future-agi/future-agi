import type { MouseEvent } from "react";
import { useMemo, useState } from "react";
import { Box, Button, Popover, Stack, Typography } from "@mui/material";
import { enqueueSnackbar } from "notistack";

import Iconify from "src/components/iconify";
import {
  fixErrorOf,
  useContinueFixRun,
  useFixRun,
} from "src/api/simulate-environments/fixRuns";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "src/sections/simulate/environments/workspace/workspace.constants";
import { ExtendEpochFields } from "src/sections/simulate/environments/workspace/improvements/ExtendEpochControls";
import type { PausedEpochLike } from "src/sections/simulate/environments/workspace/improvements/extendEpoch";
import {
  MAX_LINEAGE_CREDITS,
  buildExtendPlan,
  resolveContinuePayload,
  resolveSelections,
} from "src/sections/simulate/environments/workspace/improvements/extendEpoch";
import {
  fixName,
  formatCredits,
} from "src/sections/simulate/environments/workspace/improvements/fixRunView";

export default function IssueContinueButton({
  fix,
  label,
}: {
  fix: PausedEpochLike;
  label: string;
}) {
  const { canRun } = useSimulationAccess();
  // When the issue header only holds a job summary, read the full Epoch record so
  // budget/spend floors match before the user opens the popover.
  const { fix: fullFix } = useFixRun(fix.summary && fix.id ? fix.id : null);
  const resolvedFix = fullFix ?? fix;
  const cont = useContinueFixRun(resolvedFix);
  const plan = useMemo(() => buildExtendPlan(resolvedFix), [resolvedFix]);

  const [anchorEl, setAnchorEl] = useState<HTMLElement | null>(null);
  const [selectedBudget, setSelectedBudget] = useState<number>(0);
  const [selectedMinutes, setSelectedMinutes] = useState<number>(0);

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
    notifyMe: Boolean(resolvedFix.notify_me),
  });

  const openPopover = (e: MouseEvent<HTMLElement>) => {
    setSelectedBudget(plan.defaultBudget);
    setSelectedMinutes(plan.defaultExtraMinutes);
    setAnchorEl(e.currentTarget);
  };
  const closePopover = () => setAnchorEl(null);

  const handleSubmit = () => {
    if (!payload) return;
    cont.mutate(payload, {
      onSuccess: () => {
        closePopover();
      },
      onError: (err) => {
        enqueueSnackbar(
          fixErrorOf(err).message || "Could not continue this epoch",
          { variant: "error" },
        );
      },
    });
  };

  return (
    <>
      <ViewerLock locked={!canRun} title={WORKSPACE_COPY.viewer.run}>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={!canRun || cont.isPending}
          startIcon={<Iconify icon="solar:play-linear" width={14} />}
          onClick={openPopover}
          data-testid="issue-continue-epoch"
        >
          {label}
        </Button>
      </ViewerLock>
      <Popover
        open={Boolean(anchorEl)}
        anchorEl={anchorEl}
        onClose={closePopover}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        <Box sx={{ p: 2, width: 320 }} data-testid="issue-continue-popover">
          <Typography sx={{ typography: "s2", fontWeight: 600 }}>
            {`Continue ${fixName(resolvedFix)} from checkpoint`}
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.secondary", mt: 0.5 }}>
            {!plan.canAddCredits
              ? `Budget already at max ${formatCredits(MAX_LINEAGE_CREDITS)}. Add time to resume.`
              : plan.isOutOfTime
                ? "Add time or raise the total budget to resume where this epoch paused."
                : "Raise the total budget (and optionally add time) to resume where this epoch paused."}
          </Typography>
          <Stack spacing={1.5} sx={{ mt: 1.5 }}>
            <ExtendEpochFields
              plan={plan}
              budget={effectiveBudget}
              minutes={effectiveMinutes}
              onBudgetChange={setSelectedBudget}
              onMinutesChange={setSelectedMinutes}
              fullWidth
            />
            <Stack direction="row" justifyContent="flex-end" spacing={1}>
              <Button
                size="small"
                variant="outlined"
                onClick={closePopover}
                disabled={cont.isPending}
              >
                Cancel
              </Button>
              <Button
                size="small"
                variant="contained"
                color="primary"
                disabled={!canRun || cont.isPending || !payload}
                startIcon={<Iconify icon="solar:play-linear" width={14} />}
                onClick={handleSubmit}
                data-testid="issue-continue-submit"
              >
                {cont.isPending ? "Starting..." : "Continue"}
              </Button>
            </Stack>
          </Stack>
        </Box>
      </Popover>
    </>
  );
}
