import type { ComponentType, ReactNode } from "react";
import { Box, Button, Link, Skeleton, Stack, Typography } from "@mui/material";
import type { HarnessRunWarningApi } from "src/generated/api-contracts/api.schemas";
import {
  DRAFTS_COPY,
  RUN_DIALOG_COPY as COPY,
} from "../../workspace.constants";
import RunPlanNoteJs from "../RunPlanNote";
import { RUN_PLAN_COPY } from "../readiness/readiness.constants";
import type { RunError, RunFix, Split } from "./runDialog.types";
import type useRunScenarios from "./useRunScenarios";

// Its `action = null` default reads as the type `null` from here.
const RunPlanNote = RunPlanNoteJs as unknown as ComponentType<{
  severity?: "info" | "warning";
  action?: ReactNode;
  children?: ReactNode;
  "data-testid"?: string;
}>;

const STOP_SX = { typography: "s3", color: "error.main" };

const RetryButton = ({ onClick }: { onClick: () => void }) => (
  <Button variant="outlined" size="small" color="inherit" onClick={onClick}>
    {COPY.retryPlan}
  </Button>
);

export function VersionsFailedNote({ onRetry }: { onRetry: () => void }) {
  return (
    <RunPlanNote severity="warning" action={<RetryButton onClick={onRetry} />}>
      {COPY.loadError}
    </RunPlanNote>
  );
}

/** What a re-run could not keep from its run: its versions, to take the defaults instead, or its split. */
export function RerunNotes({
  fellBack,
  agentOnly,
  splitDropped,
  onAccept,
}: {
  fellBack: boolean;
  agentOnly: boolean;
  splitDropped: boolean;
  onAccept: () => void;
}) {
  return (
    <>
      {fellBack && (
        <RunPlanNote
          severity="warning"
          data-testid="rerun-fallback"
          action={
            <Button
              variant="outlined"
              size="small"
              color="inherit"
              onClick={onAccept}
            >
              {COPY.acceptVersions}
            </Button>
          }
        >
          {agentOnly ? COPY.rerunAgentFallback : COPY.rerunFallback}
        </RunPlanNote>
      )}
      {splitDropped && (
        <RunPlanNote data-testid="rerun-split-fallback">
          {COPY.split.rerunFallback}
        </RunPlanNote>
      )}
    </>
  );
}

type OpenDrafts = {
  stale: boolean;
  pieces: ("environment" | "suite")[];
  environment?: { updatedAt?: string | null } | null;
  suite?: { updatedAt?: string | null } | null;
};

/** Unsaved changes aren't in the run; while Fix is offered, where to review them. */
export function DraftsNote({
  drafts,
  fixOffered,
  fixRun,
  onReviewChanges,
}: {
  drafts: OpenDrafts;
  fixOffered: boolean;
  fixRun: RunFix | null;
  onReviewChanges?: () => void;
}) {
  // A draft the fix itself left is the fix; a later edit is someone else's.
  const draftsFromFix =
    fixRun?.state === "done" &&
    fixRun.draft &&
    drafts.pieces.every(
      (piece) =>
        new Date(drafts[piece]?.updatedAt || 0) <= new Date(fixRun.finished_at),
    );
  const text = () => {
    if (fixOffered && drafts.stale) return RUN_PLAN_COPY.draftStale;
    if (fixOffered && draftsFromFix) return RUN_PLAN_COPY.draftFix;
    return DRAFTS_COPY.notInRun;
  };
  return (
    <RunPlanNote
      data-testid="run-drafts-note"
      action={
        fixOffered && onReviewChanges && !drafts.stale ? (
          <Button variant="outlined" size="small" onClick={onReviewChanges}>
            {RUN_PLAN_COPY.reviewChanges}
          </Button>
        ) : null
      }
    >
      {text()}
    </RunPlanNote>
  );
}

export function BlockedNote({
  reason,
  docsPath,
}: {
  reason: string;
  docsPath?: string;
}) {
  return (
    <Typography sx={STOP_SX} data-testid="run-blocked">
      {reason}
      {docsPath && (
        <>
          {" "}
          <Link
            href={`https://docs.futureagi.com${docsPath}`}
            target="_blank"
            rel="noopener noreferrer"
            underline="hover"
            data-testid="run-blocked-docs-link"
          >
            Setup documentation
          </Link>
        </>
      )}
    </Typography>
  );
}

export function RefusalNote({ children }: { children: ReactNode }) {
  return (
    <Typography role="alert" sx={STOP_SX} data-testid="run-error">
      {children}
    </Typography>
  );
}

/** The scenarios this run asked for that couldn't be read, each with the way on. */
export function ScenarioReadNotes({
  unknownPicks,
  members,
  failedSplit,
  onPickAll,
  onRetrySplit,
}: {
  // The server's word on picks the picked version lacks.
  unknownPicks: string | null;
  members: ReturnType<typeof useRunScenarios>["members"];
  // The split whose scenarios couldn't be read; a refused one is the dialog's own error.
  failedSplit: Split | null;
  onPickAll: () => void;
  onRetrySplit: () => void;
}) {
  const failure = members.error as
    | (RunError & { response?: { status?: number } })
    | null
    | undefined;
  const status = failure?.statusCode ?? failure?.response?.status ?? 0;
  const membersRefused = status >= 400 && status < 500;
  return (
    <>
      {unknownPicks && (
        <RunPlanNote
          severity="warning"
          data-testid="run-unknown-picks"
          action={
            <Button size="small" color="inherit" onClick={onPickAll}>
              {COPY.pickAll}
            </Button>
          }
        >
          {unknownPicks}
        </RunPlanNote>
      )}
      {members.isError && (
        <RunPlanNote
          severity="warning"
          data-testid="run-members-failed"
          action={
            // A refused read (4xx) fails the same way again; only a server failure is worth retrying.
            !membersRefused && (
              <RetryButton
                onClick={() =>
                  members.data ? members.fetchNextPage() : members.refetch()
                }
              />
            )
          }
        >
          {COPY.membersError}
        </RunPlanNote>
      )}
      {failedSplit && (
        <RunPlanNote
          severity="warning"
          data-testid="run-split-failed"
          action={<RetryButton onClick={onRetrySplit} />}
        >
          {COPY.split.loadError(failedSplit)}
        </RunPlanNote>
      )}
    </>
  );
}

/** Where the plan's own read stands, and its warnings. Kept rendered while empty so the live region is announced. */
export function PlanStatus({
  loading,
  failed,
  warnings,
  onRetry,
}: {
  loading: boolean;
  failed: boolean;
  warnings: HarnessRunWarningApi[];
  onRetry: () => void;
}) {
  return (
    <Stack
      spacing={1}
      aria-live="polite"
      data-testid="run-plan"
      sx={{ "&:empty": { mt: 0 } }}
    >
      {loading && (
        <Box role="progressbar" aria-busy="true" aria-label={COPY.checking}>
          <Skeleton variant="rounded" height={32} />
        </Box>
      )}
      {failed && (
        <RunPlanNote
          severity="warning"
          data-testid="run-plan-failed"
          action={<RetryButton onClick={onRetry} />}
        >
          {COPY.planError}
        </RunPlanNote>
      )}
      {warnings.map((warning) => (
        <RunPlanNote
          key={`${warning.code}:${warning.piece || ""}`}
          severity="warning"
          data-testid="run-warning"
        >
          {warning.message}
        </RunPlanNote>
      ))}
    </Stack>
  );
}
