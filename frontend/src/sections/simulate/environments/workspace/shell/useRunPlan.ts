import { useEffect, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";

import { runSimulationTarget } from "src/api/simulate-environments/runs";
import useRunSubmission from "./useRunSubmission";
import type { RunRequest, VersionPicks } from "./runSubmissionApi";
import type { WorkspaceEnv } from "./workspaceShell.types";

interface OpenRunPlan
  extends Pick<
    RunRequest,
    "ids" | "exclude" | "seed" | "maxCredits" | "rerun"
  > {
  trials: number;
  initialPicks?: VersionPicks;
  request: number;
  collapsed?: boolean;
}

type StartRunOptions = Pick<
  OpenRunPlan,
  "initialPicks" | "seed" | "exclude" | "maxCredits" | "rerun"
>;

interface RunPlanOptions {
  env: WorkspaceEnv | null;
  envId: string;
  source: string | null;
  unscorable: Set<string>;
  liveViewEnabled: boolean;
  versioningPending: boolean;
  onCreditError: (error: unknown) => void;
}

/**
 * The run plan the page has open, and everything that opens, folds or closes it.
 * It is held above the tabs and the run page, so a plan survives moving between them.
 */
export default function useRunPlan({
  env,
  envId,
  source,
  unscorable,
  liveViewEnabled,
  versioningPending,
  onCreditError,
}: RunPlanOptions) {
  const navigate = useNavigate();
  // { ids, trials, initialPicks, seed, request, collapsed } of the run awaiting version picks.
  const [runDialog, setRunDialog] = useState<OpenRunPlan | null>(null);
  const submissionEnvId = env?.id || envId;
  const submission = useRunSubmission({
    submissionEnvId,
    unscorable,
    liveViewEnabled,
    onOpenRun: () => setRunDialog(null),
    onCreditError,
  });
  const { submitUnconfirmed, runPendingForCurrent, resetSubmission } =
    submission;
  const previousSubmissionEnvRef = useRef(submissionEnvId);
  useEffect(() => {
    if (
      previousSubmissionEnvRef.current &&
      submissionEnvId &&
      previousSubmissionEnvRef.current !== submissionEnvId
    ) {
      setRunDialog(null);
    }
    previousSubmissionEnvRef.current = submissionEnvId;
  }, [submissionEnvId]);
  const runRequests = useRef(0);
  // Where runs go through the run plan (every harness environment, whether
  // versioning is enabled or not).
  const planned = source === "harness";
  // The review of the unsaved changes; WorkspaceDraftBar keeps it in the URL.
  const [searchParams, setSearchParams] = useSearchParams();
  const changesReviewOpen = searchParams.has("reviewChanges");
  const release = env?.benchmarkRelease;
  const lockedRepeats =
    release?.isLocked && release.repeats && release.repeats > 0
      ? release.repeats
      : null;
  // The open plan's scenarios, as ticked in its list or in the scenarios table; both read them from here.
  const setRunPlanKeys = (ids?: string[], exclude?: string[]) =>
    setRunDialog((open) => open && { ...open, ids, exclude });
  // With versioning on, a run first asks which versions to use; a re-run
  // pre-selects the versions it ran with.
  const startRun = (
    ids?: string[],
    trials = 1,
    { initialPicks, seed, exclude, maxCredits, rerun }: StartRunOptions = {},
  ) => {
    if (submitUnconfirmed || runPendingForCurrent) return;
    const effectiveTrials = lockedRepeats ?? trials;
    if (source !== "harness") {
      navigate(runSimulationTarget(env));
      return;
    }
    if (versioningPending) return;
    resetSubmission();
    runRequests.current += 1;
    setRunDialog({
      ids,
      exclude,
      trials: effectiveTrials,
      initialPicks,
      seed,
      maxCredits,
      rerun,
      request: runRequests.current,
    });
  };
  // The table's Run with a plan already open only changes its scenarios; a re-run (with its own picks) starts anew.
  const startRunFromTab = (
    ids?: string[],
    trials?: number,
    options: StartRunOptions = {},
  ) => {
    if (runDialog && !options.initialPicks) {
      setRunPlanKeys(ids, options.exclude);
      openRunPlan();
      return;
    }
    startRun(ids, trials, options);
  };
  // Opens the run plan, or expands it when collapsed; never starts a run.
  const openRunPlan = () => {
    if ((submitUnconfirmed || runPendingForCurrent) && !runDialog) return;
    if (!runDialog) {
      startRun(undefined, 1);
      return;
    }
    runRequests.current += 1;
    const request = runRequests.current;
    setRunDialog((open) => open && { ...open, request, collapsed: false });
  };
  // Only one drawer shows at a time: the run plan waits as its tab, and comes back when the review closes if the
  // review folded it.
  const [reviewFoldedPlan, setReviewFoldedPlan] = useState(false);
  const openReview = () => {
    setReviewFoldedPlan(Boolean(runDialog && !runDialog.collapsed));
    setRunDialog((open) => open && { ...open, collapsed: true });
    setSearchParams(
      (current) => {
        const next = new URLSearchParams(current);
        next.set("reviewChanges", "1");
        return next;
      },
      { replace: true },
    );
  };
  // The review closes from its own drawer: on that close, bring back the plan it folded.
  const reviewWasOpen = useRef(changesReviewOpen);
  useEffect(() => {
    const closed = reviewWasOpen.current && !changesReviewOpen;
    reviewWasOpen.current = changesReviewOpen;
    if (!closed) return;
    if (reviewFoldedPlan)
      setRunDialog((open) => open && { ...open, collapsed: false });
    setReviewFoldedPlan(false);
  }, [changesReviewOpen, reviewFoldedPlan]);

  return {
    planned,
    runDialog,
    setRunDialog,
    setRunPlanKeys,
    startRun,
    startRunFromTab,
    openRunPlan,
    openReview,
    changesReviewOpen,
    lockedRepeats,
    submission,
  };
}

export type RunPlan = ReturnType<typeof useRunPlan>;
