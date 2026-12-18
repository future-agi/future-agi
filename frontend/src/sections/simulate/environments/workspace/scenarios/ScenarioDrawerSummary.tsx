import { Box, Stack, Typography } from "@mui/material";
import type { HarnessProofControlApi } from "src/generated/api-contracts/api.schemas";
import { RECENT_RUN_OUTCOME } from "src/api/simulate-environments/scenarioHistory";
import { DRAFT_CHANGE_KIND } from "src/api/simulate-environments/scenarios";
import { LIFECYCLE_STATE, wrongWayRows } from "./lifecycleView";

interface RecentRunOutcomeSummary {
  outcome?: string;
}

interface SubGoalSummary {
  critical?: boolean;
  must_pass?: boolean;
}

export interface ScenarioSummaryRow {
  subTasks?: Array<SubGoalSummary | string>;
  draftChange?: string | null;
  recentRuns?: RecentRunOutcomeSummary[] | null;
  lifecycle?: {
    state?: string;
    proof?: {
      proved?: boolean;
      controls?: readonly HarnessProofControlApi[];
    } | null;
  } | null;
}

const DRAFT_CHANGE_LABELS: Record<string, string> = {
  [DRAFT_CHANGE_KIND.ADDED]: "Added",
  [DRAFT_CHANGE_KIND.CHANGED]: "Changed",
  [DRAFT_CHANGE_KIND.UNCHANGED]: "None",
};

const DRAFT_CHANGE_CAPTIONS: Record<string, string> = {
  [DRAFT_CHANGE_KIND.ADDED]: "Unsaved addition",
  [DRAFT_CHANGE_KIND.CHANGED]: "Edited",
  [DRAFT_CHANGE_KIND.UNCHANGED]: "As written",
};

function formatRecentRuns(runs?: RecentRunOutcomeSummary[] | null): {
  value: string;
  caption: string;
} {
  if (!Array.isArray(runs) || runs.length === 0) {
    return { value: "Not run", caption: "No runs yet" };
  }
  const passedCount = runs.filter(
    (run) => run.outcome === RECENT_RUN_OUTCOME.PASSED,
  ).length;
  const failedCount = runs.filter(
    (run) => run.outcome === RECENT_RUN_OUTCOME.FAILED,
  ).length;
  const flakyCount = runs.filter(
    (run) => run.outcome === RECENT_RUN_OUTCOME.FLAKY,
  ).length;
  const otherCount = runs.length - passedCount - failedCount - flakyCount;

  if (passedCount === runs.length) {
    return {
      value: `${passedCount}/${runs.length}`,
      caption: "All passed",
    };
  }

  const captionParts: string[] = [];
  if (failedCount > 0) captionParts.push(`${failedCount} failed`);
  if (flakyCount > 0) captionParts.push(`${flakyCount} flaky`);
  if (otherCount > 0) captionParts.push(`${otherCount} inconclusive`);

  return {
    value: `${passedCount}/${runs.length}`,
    caption: captionParts.join(" · "),
  };
}

function formatSubGoalsCaption(
  subTasks?: Array<SubGoalSummary | string>,
): string {
  if (!Array.isArray(subTasks) || subTasks.length === 0) return "None";
  const criticalCount = subTasks.filter(
    (goal) =>
      typeof goal === "object" &&
      goal !== null &&
      (goal.critical === true || goal.must_pass === true),
  ).length;
  if (criticalCount > 0) return `${criticalCount} critical`;
  return "All graded";
}

function formatChecks(
  lifecycle?: ScenarioSummaryRow["lifecycle"],
  benchmarkGraded = false,
): {
  value: string;
  caption: string;
  captionTone: string;
} {
  if (benchmarkGraded) {
    return {
      value: "Benchmark",
      caption: "Graded by the benchmark",
      captionTone: "text.subtitle",
    };
  }
  const proof = lifecycle?.proof ?? null;
  const proofControls =
    proof && Array.isArray(proof.controls) ? proof.controls : [];
  if (proofControls.length > 0) {
    const outcomes: ReadonlyArray<{ result?: string }> = wrongWayRows(lifecycle);
    const caughtCount = outcomes.filter(
      (outcome) => outcome.result === "caught",
    ).length;
    const allCaught = caughtCount === outcomes.length;
    return {
      value: `${caughtCount}/${outcomes.length}`,
      caption: allCaught
        ? "All checks pass"
        : `${outcomes.length - caughtCount} missed`,
      captionTone: allCaught ? "text.subtitle" : "status.danger.fg",
    };
  }
  if (proof?.proved) {
    return {
      value: "Proved",
      caption: "All checks pass",
      captionTone: "text.subtitle",
    };
  }
  if (lifecycle?.state === LIFECYCLE_STATE.DRAFT) {
    return {
      value: "Not proved",
      caption: "Needs validation",
      captionTone: "text.subtitle",
    };
  }
  return { value: "—", caption: "Not checked", captionTone: "text.subtitle" };
}

export default function ScenarioDrawerSummary({
  row,
  benchmarkGraded = false,
}: {
  row: ScenarioSummaryRow;
  benchmarkGraded?: boolean;
}) {
  const subGoalCount = Array.isArray(row.subTasks) ? row.subTasks.length : 0;
  const recentRuns = formatRecentRuns(row.recentRuns);
  const checks = formatChecks(row.lifecycle, benchmarkGraded);
  const changesLabel =
    (row.draftChange && DRAFT_CHANGE_LABELS[row.draftChange]) || "None";
  const changesCaption =
    (row.draftChange && DRAFT_CHANGE_CAPTIONS[row.draftChange]) || "As written";

  const tiles = [
    {
      label: "Recent runs",
      value: recentRuns.value,
      caption: recentRuns.caption,
      captionTone: "text.subtitle",
    },
    {
      label: "Sub-goals",
      value: String(subGoalCount),
      caption: formatSubGoalsCaption(row.subTasks),
      captionTone: "text.subtitle",
    },
    {
      label: "Checks",
      value: checks.value,
      caption: checks.caption,
      captionTone: checks.captionTone,
    },
    {
      label: "Changes",
      value: changesLabel,
      caption: changesCaption,
      captionTone: "text.subtitle",
    },
  ];

  return (
    <Box
      data-testid="scenario-summary-tiles"
      sx={{
        display: "grid",
        gridTemplateColumns: { xs: "repeat(2, 1fr)", sm: "repeat(4, 1fr)" },
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        overflow: "hidden",
      }}
    >
      {tiles.map((tile, index) => (
        <Stack
          key={tile.label}
          spacing={0.25}
          sx={(theme) => ({
            px: 1.75,
            py: 1.5,
            borderLeft:
              index > 0 ? { sm: `1px solid ${theme.palette.divider}` } : "none",
            borderTop:
              index >= 2
                ? { xs: `1px solid ${theme.palette.divider}`, sm: "none" }
                : "none",
          })}
        >
          <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
            {tile.label}
          </Typography>
          <Typography
            sx={{
              typography: "m3",
              fontWeight: "fontWeightSemiBold",
              fontVariantNumeric: "tabular-nums",
              color: "text.primary",
            }}
          >
            {tile.value}
          </Typography>
          <Typography sx={{ typography: "s3", color: tile.captionTone }}>
            {tile.caption}
          </Typography>
        </Stack>
      ))}
    </Box>
  );
}
