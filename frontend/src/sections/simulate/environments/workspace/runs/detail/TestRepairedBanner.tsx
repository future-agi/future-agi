import { Box, Button, Stack, Typography } from "@mui/material";

import { formatRunCreditsWithUnit } from "src/api/simulate-environments/runCost";
import Iconify from "src/components/iconify";
import ViewerLock from "../../../components/ViewerLock";
import useSimulationAccess from "../../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../../workspace.constants";
import { useRegradeEvals } from "./useRegradeEvals";

export interface ChangedEvalRef {
  id: string;
  name: string;
}

export interface RegradeAvailable {
  changedEvals: ChangedEvalRef[];
  toolEvaluationAdded: boolean;
  regradeCallCount: number;
  scenarioCount: number;
  estimatedCredits: number | null;
}

interface TestRepairedBannerProps {
  envId?: string | null;
  executionId: string;
  regradeAvailable: RegradeAvailable | null | undefined;
  canRegrade: boolean;
}

function describeChanges(regradeAvailable: RegradeAvailable): string {
  const names = regradeAvailable.changedEvals.map((item) => item.name);
  const parts: string[] = [];
  if (names.length === 1) {
    parts.push(`${names[0]} changed`);
  } else if (names.length === 2) {
    parts.push(`${names[0]} and ${names[1]} changed`);
  } else if (names.length > 2) {
    parts.push(`${names[0]} and ${names.length - 1} more evals changed`);
  }
  if (regradeAvailable.toolEvaluationAdded) {
    parts.push("tool-call checks were turned on");
  }
  return parts.join(" and ");
}

function buttonLabel(
  estimatedCredits: number | null,
  isPending: boolean,
): string {
  if (isPending) return "Re-grading…";
  if (estimatedCredits != null && estimatedCredits > 0) {
    return `Re-grade · ≈ ${formatRunCreditsWithUnit(estimatedCredits)}`;
  }
  return "Re-grade";
}

/**
 * One-line banner shown under the run header when re-gradable evaluations were
 * edited or tool-call evaluation was turned on after this run was graded.
 */
export default function TestRepairedBanner({
  envId,
  executionId,
  regradeAvailable,
  canRegrade,
}: TestRepairedBannerProps) {
  const access = useSimulationAccess();
  const { regrade, isPending } = useRegradeEvals({ envId, executionId });

  if (!envId || !regradeAvailable) return null;
  if (
    regradeAvailable.changedEvals.length === 0 &&
    !regradeAvailable.toolEvaluationAdded
  ) {
    return null;
  }

  const changeText = describeChanges(regradeAvailable);
  const count =
    regradeAvailable.scenarioCount > 0
      ? regradeAvailable.scenarioCount
      : regradeAvailable.regradeCallCount;
  const unit =
    regradeAvailable.scenarioCount > 0
      ? count === 1
        ? "scenario"
        : "scenarios"
      : count === 1
        ? "call"
        : "calls";

  const handleRegrade = () => {
    regrade(regradeAvailable.changedEvals, {
      ...(regradeAvailable.toolEvaluationAdded && {
        enableToolEvaluation: true,
      }),
    });
  };

  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      data-testid="test-repaired-banner"
      sx={{
        px: 3,
        py: 1,
        borderBottom: "1px solid",
        borderColor: "divider",
        bgcolor: "status.warning.bg",
        flexShrink: 0,
      }}
    >
      <Iconify
        icon="solar:restart-linear"
        width={14}
        sx={{ color: "status.warning.fg", flexShrink: 0 }}
      />
      <Typography
        noWrap
        sx={{ typography: "s2", color: "text.secondary", flex: 1, minWidth: 0 }}
      >
        <Box component="span" sx={{ fontWeight: 600, color: "text.primary" }}>
          Test repaired since this run
        </Box>
        {changeText ? ` — ${changeText}.` : "."}
        {` Re-grade ${count} ${unit} from saved calls.`}
      </Typography>
      <ViewerLock
        locked={!access.canRun}
        title={WORKSPACE_COPY.viewer.runEvals}
      >
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          data-testid="test-repaired-regrade-btn"
          disabled={!access.canRun || !canRegrade || isPending}
          onClick={handleRegrade}
          sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
        >
          {buttonLabel(regradeAvailable.estimatedCredits, isPending)}
        </Button>
      </ViewerLock>
    </Stack>
  );
}
