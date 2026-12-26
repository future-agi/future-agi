import { Box, Button, Stack, Typography } from "@mui/material";

import { formatRunCreditsWithUnit } from "src/api/simulate-environments/runCost";
import Iconify from "src/components/iconify";
import ViewerLock from "../../../../components/ViewerLock";
import useSimulationAccess from "../../../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../../../workspace.constants";
import { useRegradeEvals } from "../useRegradeEvals";

export interface DebugAnalysisScoringWarning {
  kind: "tool_evaluation_disabled";
  affectedCallIds: string[];
  affectedCallCount: number;
  affectedGoals: string[];
  message: string;
  estimatedRegradeCredits: number | null;
  regradeCallCount: number;
}

interface ToolCheckWarningNoteProps {
  envId?: string | null;
  executionId: string;
  warning: DebugAnalysisScoringWarning | null | undefined;
  canRegrade: boolean;
  onViewCalls?: (callIds: string[]) => void;
  onRegraded?: () => void;
}

function ctaLabel(estimatedCredits: number | null, isPending: boolean): string {
  if (isPending) return "Re-grading…";
  if (estimatedCredits != null && estimatedCredits > 0) {
    return `Turn on tool-call checks and re-grade · ≈ ${formatRunCreditsWithUnit(estimatedCredits)}`;
  }
  return "Turn on tool-call checks and re-grade";
}

/**
 * Compact heuristic warning surfaced inside Debug failures when diagnosis flags
 * possible missed work on calls whose checks passed while tool-call checks are
 * turned off. Always sits as an outlined note above the primary Run Epoch CTA.
 */
export default function ToolCheckWarningNote({
  envId,
  executionId,
  warning,
  canRegrade,
  onViewCalls,
  onRegraded,
}: ToolCheckWarningNoteProps) {
  const access = useSimulationAccess();
  const { regrade, isPending } = useRegradeEvals({ envId, executionId });

  if (!warning) return null;

  const handleTurnOnAndRegrade = () => {
    regrade([], {
      enableToolEvaluation: true,
      onSuccess: onRegraded,
    });
  };

  return (
    <Box
      data-testid="tool-check-scoring-warning"
      sx={{
        px: 1.5,
        py: 1.25,
        borderRadius: "8px",
        border: "1px solid",
        borderColor: "status.warning.border",
        bgcolor: "status.warning.bg",
      }}
    >
      <Stack direction="row" alignItems="flex-start" spacing={1}>
        <Iconify
          icon="solar:danger-triangle-linear"
          width={14}
          sx={{ color: "status.warning.fg", flexShrink: 0, mt: "2px" }}
        />
        <Box flex={1} minWidth={0}>
          <Typography sx={{ typography: "s3", color: "text.primary" }}>
            {warning.message}
          </Typography>
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            flexWrap="wrap"
            useFlexGap
            sx={{ mt: 1 }}
          >
            {envId && (
              <ViewerLock
                locked={!access.canRun}
                title={WORKSPACE_COPY.viewer.runEvals}
              >
                <Button
                  size="small"
                  variant="outlined"
                  color="inherit"
                  data-testid="tool-check-regrade-btn"
                  disabled={!access.canRun || !canRegrade || isPending}
                  onClick={handleTurnOnAndRegrade}
                >
                  {ctaLabel(warning.estimatedRegradeCredits, isPending)}
                </Button>
              </ViewerLock>
            )}
            {onViewCalls && warning.affectedCallIds.length > 0 && (
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                data-testid="tool-check-view-calls-btn"
                onClick={() => onViewCalls(warning.affectedCallIds)}
              >
                {`View ${warning.affectedCallCount} ${warning.affectedCallCount === 1 ? "call" : "calls"}`}
              </Button>
            )}
          </Stack>
        </Box>
      </Stack>
    </Box>
  );
}
