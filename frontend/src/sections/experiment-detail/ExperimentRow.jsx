import {
  Box,
  Button,
  Divider,
  IconButton,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Stack,
  Typography,
  useMediaQuery,
} from "@mui/material";
import { experimentDescription } from "./experimentDescription";
import React, { useEffect, useMemo, useRef, useState } from "react";
import { useLocation, useNavigate, useParams } from "react-router";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import { isSurfaceShown } from "src/launch/launchSwitch";
import CustomTooltip from "src/components/tooltip";
import axios, { endpoints } from "src/utils/axios";
import { getRequestErrorMessage } from "src/utils/errorUtils";
import { create } from "src/utils/zustand";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import useDatasetAccess from "src/sections/common/Access/useDatasetAccess";
import { runAllowed } from "src/sections/common/Access/accessModel";
import AuditDrawer from "src/sections/common/Audit/AuditDrawer";
import { useDatasetRuns, useExperimentDetail } from "src/api/develop/runs";
import {
  experimentStatusRefreshInterval,
  isExperimentPending,
} from "src/api/develop/experiment-status-refresh";
import { useScoringResultsRefresh } from "src/api/develop/experiment-scoring-refresh";
import { useDevelopDatasetList } from "src/api/develop/develop-detail";
import {
  pollIntervalFor,
  getRunStatus,
  runProgressOf,
} from "src/sections/common/Runs/runStatus";
import { stopRuns } from "src/api/develop/experiment-run-actions";
import {
  isRunControlNotEnabled,
  resumeExperimentRuns,
  stopExperimentRuns,
  useRunControlState,
} from "src/sections/common/ExperimentRunControl/runControlAvailability";
import NotInReleaseButton from "src/components/NotInRelease/NotInReleaseButton";
import { NOT_IN_RELEASE } from "src/components/NotInRelease/notInRelease";
import { resumeOutcomeOf } from "src/sections/common/Runs/runResume";
import { experimentRefOf } from "src/sections/common/Runs/runLabel";
import { visuallyHidden } from "@mui/utils";
import {
  needsLegacyStop,
  rerunPauseReason,
  resumableRunsOf,
} from "src/sections/common/ExperimentRunControl/rerunPauseGuard";
import HoverCard from "src/sections/common/ux/oneview/HoverCard";
import ConfirmDialog from "src/sections/common/ux/ConfirmDialog";
import notify from "src/sections/common/ux/toast";
import { fmtCount, fmtTimeRelative } from "src/sections/common/format/fmt";
import { StatusChip } from "src/sections/common/Runs/RunStatusChip";
import { newestRuns } from "src/sections/common/Runs/rescoreTargets";
import RunPickerPopover from "src/sections/common/Runs/RunPickerPopover";
import VersionChip from "src/sections/common/Datasets/VersionChip";
import SplitChips from "src/sections/common/Datasets/SplitChips";
import { useMatrix, useRunConfigs } from "src/api/develop/r2";
import { useDatasetKind } from "src/sections/common/Datasets/datasetKind";
import { openRerunWithChanges } from "src/sections/common/RunSources/rerunBus";
import { useRerunSubmissionHeld } from "src/sections/common/RunSources/rerunSubmission";
import BackButton from "../develop-detail/Common/BackButton";
import {
  useLiveCounts,
  useResultsQueryBlocked,
  withSharedCounts,
} from "./results/liveCountShare";
import {
  evalFailuresTip,
  missingScoresOf,
  useEvalFailures,
  withEvalFailures,
} from "./results/evalFailureShare";
import useResultsUrlState, {
  experimentDefaultBaseline,
} from "./results/useResultsUrlState";
import {
  matrixHistoryRuns,
  useExperimentComparison,
} from "./ExperimentRunHistory";
import { sortForView } from "./results/sortModel";
import IterateButton, { iterateDoorHref } from "./iterate/IterateButton";
import { iterableFocusOf } from "./iterate/iterateModel";
import {
  headerShipTone,
  headerStatusText,
  nothingRanYet,
} from "./matrix/headerVerdict";
import {
  changedConfigItem,
  failedItemText,
  rerunPlan,
} from "./ExperimentBarRightSection/rerunPlan";
import {
  allItemLabel,
  rerunHereOf,
} from "./ExperimentBarRightSection/rerunHere";
import { configDiff } from "src/sections/common/Runs/configDiff";
import { estimateText } from "src/sections/common/Runs/rerunEstimate";
import DevelopExperimentSelect, {
  experimentStatusOf,
} from "./DevelopExperimentSelect";
import { canRerunHere, runKindOf } from "src/sections/common/Runs/runKind";
import {
  HTTP_RESEND_COPY,
  httpFailedRowsLines,
  httpRefusalMessage,
  isUnknownRequestOutcome,
  newHttpActionKey,
} from "src/sections/common/Runs/httpResendCopy";
import { experimentUrl } from "src/sections/develop-detail/ExperimentTab/leaderboardModel";
import { visibleRuns } from "src/sections/develop-detail/ExperimentTab/attemptsModel";
import {
  RERUN_TOOLTIP,
  experimentLabel,
  rerunAllBody,
  rerunChangedBody,
  rerunFailedBody,
  rerunSomeBody,
  startedRunsOf,
  startedToast,
  waitingRerunText,
} from "src/sections/common/Runs/rerunCopyModel";
import { backoffLine } from "src/sections/common/Runs/errorCause";

// Request identity and synchronous busy state outlive header remounts, but
// never logout. Copy the Map on every write so reset's initial Map stays empty.
const useHttpFailedActions = create(() => ({ byExperiment: new Map() }));
const httpFailedActionFor = (experimentId) =>
  useHttpFailedActions.getState().byExperiment.get(experimentId);
const updateHttpFailedAction = (action, changes) => {
  const { byExperiment } = useHttpFailedActions.getState();
  if (byExperiment.get(action.experimentId) !== action) return false;
  Object.assign(action, changes);
  useHttpFailedActions.setState({ byExperiment: new Map(byExperiment) });
  return true;
};
const finishHttpFailed = (action) => {
  const { byExperiment } = useHttpFailedActions.getState();
  if (byExperiment.get(action.experimentId) !== action) return false;
  const next = new Map(byExperiment);
  next.delete(action.experimentId);
  useHttpFailedActions.setState({ byExperiment: next });
  return true;
};
const isHttpFailedTarget = (run) =>
  run.source === "http" || runKindOf(run) === "http";

// How long an experiment may still read Running after its last run ended,
// with the reads of its status that take place meanwhile.
const SETTLE_MS = 10_000;

/**
 * What Stop says when what it would stop ended while its confirm was open
 * (finished, failed or stopped elsewhere): nothing was sent.
 * @param {"run"|"runs"|"experiment"} what
 */
export function noLongerRunning(what) {
  if (what === "experiment")
    return "This experiment is no longer running; nothing was stopped.";
  return what === "run"
    ? "This run is no longer running; nothing was stopped."
    : "These runs are no longer running; nothing was stopped.";
}

/** Compare-page URL from an experiment page (PRODUCT-SPEC §3.10.2). */
export function compareUrl({ datasetId, runIds, baselineId, tab, from }) {
  const params = new URLSearchParams({
    runs: runIds.join(","),
    baseline: baselineId,
  });
  if (from) params.set("from", from);
  return `/dashboard/develop/${datasetId}/compare/${tab}?${params.toString()}`;
}

/**
 * Experiment page header (PRODUCT-SPEC §3.10.2): Back · experiment switcher
 * · status · dataset version + splits; right: `Compare with dataset
 * baseline #1A` (when the pinned baseline is in another experiment) ·
 * `Compare with…` · `Rerun ▾` · `Stop` while running.
 */
const ExperimentRow = () => {
  const navigate = useNavigate();
  // One view (A3-02/03), by width only: below 1440 px the version, split
  // and dataset-baseline chips fold into a HoverCard on the experiment name
  // and into ⋯.
  const narrow = useMediaQuery("(max-width:1439.95px)");
  // Walk row 38a: the one-line header squeezed Back, the switcher and
  // the status on phones and tablets. Keep the groups on separate rows
  // through the dashboard's compact sidebar widths.
  const wrapHeader = useMediaQuery("(max-width:1023.95px)");
  const [moreAnchor, setMoreAnchor] = useState(null);
  const [confirm, setConfirm] = useState(null); // {kind:"stop"|"rerun"}
  const [pendingStop, setPendingStop] = useState(null);
  const { pathname, search } = useLocation();
  const { experimentId } = useParams();
  const queryClient = useQueryClient();
  const { role } = useAuthContext();
  const roleEdit = !!RolePermission.DATASETS[PERMISSIONS.UPDATE][role];
  // the interface contract (§9 the interface contract transfer, M6): the experiment's audit log.
  const [auditOpen, setAuditOpen] = useState(false);
  // IT-R3 G6 P2: the Rerun menu anchors to a wrapper that never remounts.
  // (The tooltip around the button unmounts it while the menu is open, so a
  // ref on the button pointed at a detached node and the menu opened at the
  // window's top-left corner.)
  const rerunAnchorRef = useRef(null);
  const [rerunOpen, setRerunOpen] = useState(false);
  // IT-R5 G6 P1: `Compare ▾` (to baseline / with…) and the picker it opens.
  const [compareAnchor, setCompareAnchor] = useState(null);
  const compareRef = useRef(null);
  const [pickerSignal, setPickerSignal] = useState(0);
  const tab = pathname.endsWith("/summary")
    ? "summary"
    : pathname.endsWith("/matrix")
      ? "matrix"
      : "data";

  const detail = useExperimentDetail(experimentId, {
    refetchInterval: (query) =>
      pollIntervalFor(query.state.data?.data?.result?.runs ?? []) ||
      experimentStatusRefreshInterval(query),
  });
  const { data: experiment } = detail;
  // The header is on every tab of the experiment, so an evaluation scored on
  // finished runs reaches whichever tab is open.
  useScoringResultsRefresh(experimentId, detail);
  const runs = useMemo(() => experiment?.runs ?? [], [experiment]);
  const runIds = runs.map((r) => r.run_id);
  const datasetId = experiment?.dataset_id;
  // the interface contract §9 (M6): Stop, Resume and Rerun need run access on the dataset.
  // When the access read is unavailable (no route in this build, or a
  // failure that is not a refusal) the role decides; the server still
  // checks every run.
  const access = useDatasetAccess(datasetId);
  const canEdit = runAllowed(access, roleEdit);
  const { data: datasetRuns } = useDatasetRuns(datasetId);
  const pinnedId = datasetRuns?.pinned_run_id ?? null;
  const pinned = (datasetRuns?.results ?? []).find(
    (r) => r.run_id === pinnedId,
  );
  const showBaselineChip = pinned && !runIds.includes(pinned.run_id);
  const { data: datasets } = useDevelopDatasetList();
  const datasetName =
    (datasets ?? []).find((d) => d.datasetId === datasetId)?.name ?? null;
  const here = `${pathname}${search}`;
  const { kind: datasetKind } = useDatasetKind(datasetId);
  const rowNoun = datasetKind === "task_suite" ? "task" : "row";
  // IT-R3 G6 P2: the menu's numbers come from the runs' own cells (rows that
  // failed a check vs errored, cost, wall time) and their configs (where).
  // W4 (walk 1111): the server lines up only runs that share one dataset
  // version, trial plan and evaluators. Read the newest such group (the Data
  // tab's Run history group) with a baseline from it, never every run: after
  // an evaluation Re-run added a run with other evaluators, the every-run
  // read was refused ("mixed comparison is not supported") as a red toast.
  // These numbers are optional, so a refusal leaves them out quietly.
  // The Data tab compares the runs a link names (a dataset row's Compare
  // side by side opens some of this experiment's runs); while it is open the
  // header reads those runs too, so its verdict never judges a run the page
  // does not show. The other tabs show the Run history group.
  const comparison = useExperimentComparison(runs, {
    forMatrix: tab === "matrix",
  });
  const historyRuns =
    tab === "matrix"
      ? matrixHistoryRuns(comparison.history)
      : comparison.history.runs;
  const comparableRuns = pathname.endsWith("/data")
    ? comparison.runs
    : historyRuns;
  const matrixRunIds = comparableRuns.map((r) => r.run_id);
  const urlBaseline = new URLSearchParams(search).get("baseline");
  const baselineAmong = (ids) =>
    experimentDefaultBaseline(ids, urlBaseline, pinnedId);
  const matrixBaselineId = baselineAmong(matrixRunIds);
  const { data: matrix } = useMatrix(
    { datasetId, runIds: matrixRunIds, baselineId: matrixBaselineId },
    {
      enabled: Boolean(datasetId) && matrixRunIds.length > 0 && canEdit,
      meta: { errorHandled: true },
    },
  );
  // The Rerun menu acts on the experiment's runs, not on the runs a link
  // compares, so its numbers always read the whole Run history group. With
  // no link this is the same read as the one above, and they share one
  // request.
  const historyRunIds = historyRuns.map((r) => r.run_id);
  const { data: historyMatrix } = useMatrix(
    {
      datasetId,
      runIds: historyRunIds,
      baselineId: baselineAmong(historyRunIds),
    },
    {
      enabled: Boolean(datasetId) && historyRunIds.length > 0 && canEdit,
      meta: { errorHandled: true },
    },
  );
  const { data: r1 } = useRunConfigs(datasetId, {
    enabled: Boolean(datasetId) && canEdit,
  });
  // IT-R5 G6 P1 (rule 38): ONE contained purple primary. The page's ship
  // line (same candidate and compare as the Matrix / Summary) decides it:
  // `Don't ship …` → `Test a fix`; otherwise `Rerun`.
  const { data: headlineRuns } = useDatasetRuns(datasetId, {
    include: "metrics,config",
    refetchOnWindowFocus: false,
  });
  const pageBaselineId =
    tab === "matrix" ? matrixBaselineId : baselineAmong(runIds);
  // The tone reads the same runs and baseline as the matrix it is given.
  const shipTone = useMemo(
    () =>
      headerShipTone({
        matrix,
        runIds: matrixRunIds,
        baselineId: matrixBaselineId,
        cand: new URLSearchParams(search).get("cand"),
        runs: headlineRuns?.results ?? [],
        noun: datasetKind === "task_suite" ? "task" : "row",
      }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [
      matrix,
      matrixRunIds.join(","),
      matrixBaselineId,
      search,
      headlineRuns,
      datasetKind,
    ],
  );
  const iterateShown = isSurfaceShown("exp.results.iterateDock");
  const fixFirst = iterateShown && shipTone === "worse";
  // dataset integration FE-0: Test a fix targets only a run it applies to (a prompt or
  // agent run); TS #3's code and harness runs get no door here either.
  const fixTarget = iterableFocusOf({
    runIds,
    runs: headlineRuns?.results ?? [],
    baselineId: pageBaselineId,
    cand: new URLSearchParams(search).get("cand"),
    urlBaseline,
  });
  const fixTargetLabel =
    runs.find((r) => r.run_id === fixTarget)?.label ??
    (headlineRuns?.results ?? []).find((r) => r.run_id === fixTarget)?.label ??
    null;
  const fixHref =
    iterateShown && fixTarget
      ? iterateDoorHref({ pathname, search, runId: fixTarget, experimentId })
      : null;
  // dataset integration FE-0 (owner Q12): the menu reruns only the runs Future AGI can
  // start again itself, read with their configs (rerunHere.js).
  const candParam = new URLSearchParams(search).get("cand");
  const rerunHere = useMemo(
    // the interface contract kept runs: a rerun starts from the newest run of each config.
    () =>
      rerunHereOf(
        visibleRuns(runs, ""),
        [r1?.results, headlineRuns?.results],
        candParam,
      ),
    [runs, r1, headlineRuns, candParam],
  );
  const plan = useMemo(
    () => rerunPlan(historyMatrix, rerunHere.here),
    [historyMatrix, rerunHere],
  );
  const failedItem = failedItemText(plan, rowNoun);
  // L2 G9: runs whose config differs from the run they came from.
  const changedItem = useMemo(() => {
    const withConfig = (r) => ({
      ...r,
      config:
        (r1?.results ?? []).find((x) => x.run_id === r.run_id)?.config ??
        r.config,
    });
    const all = (headlineRuns?.results ?? []).map(withConfig);
    // the interface contract: from the newest run of each config, as Re-run all.
    const mine = visibleRuns(runs, "").map((r) => {
      const listed = all.find((x) => x.run_id === r.run_id);
      return withConfig({
        ...r,
        parent_run_id: r.parent_run_id ?? listed?.parent_run_id ?? null,
        // L3 G9 (fix 8): carried rows and the config it last ran fully on.
        iteration: r.iteration ?? listed?.iteration ?? null,
        config: r.config ?? listed?.config,
      });
    });
    return changedConfigItem(mine.filter(canRerunHere), all, (a, b) =>
      configDiff(a, b),
    );
  }, [runs, r1, headlineRuns]);
  const changesRun = rerunHere.changesRun;
  const canRerunAny = rerunHere.here.length > 0;
  const fromParam = new URLSearchParams(search).get("from");
  const status = experimentStatusOf(runs);
  // options-truth L2 finalize: while the Data tab is open its grid's counts
  // win (one number on the page); status words stay this poll's.
  const gridCounts = useLiveCounts((s) =>
    experimentId ? s.byExperiment[experimentId] ?? null : null,
  );
  const gridState = useLiveCounts((s) =>
    experimentId ? s.stateByExperiment[experimentId] ?? null : null,
  );
  // The header renders before the Data outlet. Read its exact current query
  // scope, not just the last scope published by the outlet's layout effect.
  // Keep these inputs aligned with RunResultsView's view construction: the
  // runs the Data tab compares, with its baseline (`baseline=none` kept).
  const resultsUrl = useResultsUrlState();
  const resultsParams = new URLSearchParams(search);
  const gridBaselineId = urlBaseline === "none" ? "none" : matrixBaselineId;
  const gridView = {
    runIds: matrixRunIds,
    baselineId: gridBaselineId,
    pills: resultsUrl.pills,
    filter: resultsUrl.filter || undefined,
    show: matrixRunIds.length > 1 ? resultsUrl.show : "all",
    search: resultsParams.get("search") ?? "",
    sort: sortForView(resultsParams.get("sort"), {
      runIds: matrixRunIds,
      baselineId: gridBaselineId,
    }),
    agg:
      resultsUrl.agg === "run" || resultsUrl.agg === "pass"
        ? undefined
        : resultsUrl.agg,
    mixVersions: resultsUrl.mixVersions,
  };
  const gridScope = JSON.stringify([datasetId, gridView]);
  const queryBlocked = useResultsQueryBlocked(
    datasetId,
    gridView,
    tab === "data" && Boolean(datasetId),
  );
  const currentGridState =
    tab === "data" &&
    gridState?.datasetId === datasetId &&
    gridState?.scopeKey === gridScope
      ? gridState
      : null;
  const countsBlocked = queryBlocked || Boolean(currentGridState?.blocked);
  const countedRuns = useMemo(
    () =>
      withSharedCounts(
        runs,
        currentGridState ? gridCounts : null,
        countsBlocked ? { datasetId, blocked: true } : currentGridState,
        datasetId,
      ),
    [runs, gridCounts, currentGridState, countsBlocked, datasetId],
  );
  const activeRuns = countedRuns.filter((r) => getRunStatus(r).active);
  // Rerun with changes waits for work in progress, except to send again a
  // submission whose start the server did not confirm: the experiment then
  // reads Queued, and that identical retry is what confirms it.
  const rerunChangesHeld = useRerunSubmissionHeld(experimentId);
  const rerunChangesPending =
    !rerunChangesHeld &&
    (isExperimentPending(experiment?.status) || activeRuns.length > 0);
  const stoppedRuns = countedRuns.filter(
    (r) => getRunStatus(r).key === "Cancelled",
  );
  const resumableRuns = resumableRunsOf(runs);
  // What the server said about pausing single runs ("unknown" until a Stop
  // or Resume answers). Resume and "resume later" show only while it is on.
  const runControl = useRunControlState();
  const retryStop = needsLegacyStop(runs, runControl);
  const rerunBlocked = rerunPauseReason(runs, runControl);
  const rerunReasonId = `rerun-paused-${experimentId}`;
  const canResumeLater = runControl === "on";
  // An experiment running with no active run to name (made before runs were
  // recorded, or running work no run row shows, such as an evaluation of
  // finished runs) still spends: while it runs, Stop cancels it whole with
  // the empty-body stop, as production's Stop does, whatever the run-control
  // setting. Running and Queued are the states that stop accepts.
  const isGoing = ["Running", "Queued"].includes(
    getRunStatus(experiment?.status).key,
  );
  const hasActiveRun = activeRuns.length > 0;
  // When its last run finishes, the experiment itself reads finished a few
  // seconds later: Stop is not offered meanwhile. If it still runs after
  // that, or runs again, there is something to stop.
  const [settlingId, setSettlingId] = useState(null);
  const readId = useRef(null);
  const isRead = Boolean(experiment);
  const endedAt = Math.max(...runs.map((r) => Date.parse(r.completed_at)));
  useEffect(() => {
    if (!isRead) return undefined;
    const isFirstRead = readId.current !== experimentId;
    readId.current = experimentId;
    if (hasActiveRun || !isGoing) {
      setSettlingId(hasActiveRun ? experimentId : null);
      return undefined;
    }
    // Opened just after the last run ended. A run without its end, or with
    // one still to come by this clock, is no reason to hide Stop.
    const age = Date.now() - endedAt;
    if (isFirstRead && age >= 0 && age < SETTLE_MS) setSettlingId(experimentId);
    const timer = setTimeout(() => setSettlingId(null), SETTLE_MS);
    return () => clearTimeout(timer);
  }, [experimentId, isRead, hasActiveRun, isGoing, endedAt]);
  const justFinished =
    settlingId === experimentId &&
    runs.length > 0 &&
    runs.every((r) =>
      ["Completed", "PartialCompleted", "Failed"].includes(getRunStatus(r).key),
    );
  const wholeStopOnly =
    !hasActiveRun && (retryStop || (isGoing && !justFinished));
  const failedRuns = rerunHere.here.filter(
    (r) => (r.progress?.errors ?? 0) > 0,
  );
  const progressOf = (list) =>
    list.reduce(
      (acc, r) => {
        const p = runProgressOf(r);
        return {
          done: acc.done + (p.done ?? 0),
          // L7c g5 (ledger:header-status-pill): rows scored, the count
          // every run chip's bar shows.
          finished: acc.finished + (p.finished ?? p.done ?? 0),
          total: acc.total + (p.total ?? 0),
          left: acc.left + (p.left ?? 0),
        };
      },
      { done: 0, finished: 0, total: 0, left: 0 },
    );
  const activeProgress = progressOf(activeRuns);
  // Rule 36 / S3: the pill reads the runs' own progress.
  // Unavailable counts are not zero work: keep the status word, not a stale
  // fraction or a false "Nothing ran yet" hint from the masked progress.
  const shownEvalFails = useEvalFailures((s) =>
    experimentId ? s.byExperiment[experimentId] ?? null : null,
  );
  // The newest run of each configuration this page shows, the ones Re-score
  // takes: a run that was run or scored again since keeps its gaps.
  const runEvalFails = missingScoresOf(newestRuns(comparableRuns));
  const evalFails = {
    ...runEvalFails,
    reason: runEvalFails.reason ?? shownEvalFails?.reason ?? null,
  };
  // A finished run whose eval cells failed says so next to its status word.
  const finished = ["Completed", "PartialCompleted"].includes(status?.key);
  const failedTip = finished ? evalFailuresTip(evalFails) : "";
  const statusWord = countsBlocked
    ? status?.label
    : headerStatusText(status, activeProgress);
  const statusText = failedTip
    ? withEvalFailures(statusWord, evalFails)
    : statusWord;
  const notRunYet = !countsBlocked && nothingRanYet(countedRuns, runProgressOf);
  const NOTHING_RAN = "Nothing ran yet · start it from the commands above";
  const stoppedProgress = progressOf(resumableRuns);
  const examples = runProgressOf(runs[0] ?? {}).total ?? 0;
  const costOf = (r) =>
    [r.total_cost, r.cost, r.metrics?.total_cost, r.cost_usd].find((v) =>
      Number.isFinite(v),
    ) ?? null;
  const runCosts = rerunHere.here.map(costOf).filter((v) => v != null);
  const rerunCost = runCosts.length
    ? runCosts.reduce((a, b) => a + b, 0)
    : null;
  // IT-R5 G6 P5: `5 runs × 30 tasks · 450 tries · ~$32.55 · ~11 min · …`
  // from the one estimator (the dialog reads the same per-try numbers).
  const allLine = [
    [
      fmtCount(rerunHere.here.length, "run"),
      examples ? fmtCount(examples, rowNoun) : null,
    ]
      .filter(Boolean)
      .join(" × "),
    estimateText(
      plan.all.estimate?.cost == null && rerunCost
        ? { ...plan.all.estimate, cost: rerunCost }
        : plan.all.estimate,
      rowNoun,
      { rows: false },
    ),
    plan.all.places,
  ]
    .filter(Boolean)
    .join(" · ");
  const stoppedAt = stoppedRuns
    .map((r) => r.stopped_at ?? r.updated_at)
    .filter(Boolean)
    .sort()
    .pop();
  // A run can carry a version with no number: there is no `v…` to name or open.
  const version =
    runs[0]?.dataset_version?.number != null ? runs[0].dataset_version : null;
  const splits = runs[0]?.splits ?? [];
  const openVersion = () =>
    navigate(
      `/dashboard/develop/${datasetId}?tab=data&version=${version.number}`,
    );
  const openPinnedCompare = () =>
    navigate(
      compareUrl({
        datasetId,
        runIds: [pinned.run_id, ...runIds],
        baselineId: pinned.run_id,
        tab,
        from: here,
      }),
    );
  // What the chips say, for the folded (narrow) header.
  const foldedText = [
    version ? `v${version.number}` : null,
    splits.length
      ? `${splits.length === 1 ? "split" : "splits"} ${splits.map((sp) => sp.name).join(", ")}`
      : null,
    showBaselineChip
      ? `dataset baseline ${pinned.label}${experimentRefOf(pinned) ? ` (${experimentRefOf(pinned)})` : ""}`
      : null,
  ]
    .filter(Boolean)
    .join(" · ");

  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: ["experiment", experimentId] });
    queryClient.invalidateQueries({ queryKey: ["develop"] });
  };
  const call = useMutation({
    mutationFn: ({ url, body }) => axios.post(url, body),
    onSuccess: (res, { done, from }) => {
      invalidate();
      // the interface contract kept runs: the new runs the rerun started, with Open.
      const started = startedRunsOf(res);
      if (!started.labels.length)
        return enqueueSnackbar(waitingRerunText(res) || done, {
          variant: "success",
        });
      notify(
        startedToast(
          started.labels,
          (from ?? []).map((r) => r.label),
        ),
        {
          variant: "success",
          key: "exp-rerun",
          action: () => (
            <Button
              size="small"
              color="inherit"
              onClick={() =>
                navigate(
                  experimentUrl(datasetId, experimentId, {
                    runId: started.runIds[0],
                  }),
                )
              }
            >
              Open
            </Button>
          ),
        },
      );
    },
    onError: (e) =>
      enqueueSnackbar(
        getRequestErrorMessage(e, "Could not update the experiment"),
        {
          variant: "error",
        },
      ),
  });

  // dataset integration FE-0: with a run Future AGI cannot start again in the
  // experiment, `All …` reruns exactly the runs it names (rerun-cells
  // `source_ids`, as the leaderboard does); the others keep their results.
  const allLabel = allItemLabel(rerunHere, rowNoun);
  const rerunAll = () =>
    rerunBlocked
      ? undefined
      : rerunHere.allHere
        ? call.mutate({
            url: endpoints.develop.experiment.rerun,
            body: { experiment_ids: [experimentId] },
            done: `Re-running ${experimentLabel(experiment ?? undefined)}`,
            from: rerunHere.here,
          })
        : call.mutate({
            url: endpoints.develop.experiment.reRunExperimentCell(experimentId),
            body: { source_ids: rerunHere.here.map((r) => r.run_id) },
            done: `Re-running ${
              rerunHere.here
                .map((r) => r.label ?? r.name)
                .filter(Boolean)
                .join(", ") || fmtCount(rerunHere.here.length, "run")
            }`,
            from: rerunHere.here,
          });
  // IT-R3 G6 P2: `Failed rows only` re-runs the runs with rows that failed a
  // check or errored (not only errored runs).
  const failedTargets = plan.failed.runs.length
    ? plan.failed.runs.map((r) => r.run)
    : failedRuns;
  const rerunChanged = () =>
    !rerunBlocked &&
    call.mutate({
      url: endpoints.develop.experiment.reRunExperimentCell(experimentId),
      body: { source_ids: changedItem.runs.map((r) => r.run_id) },
      done: `Re-running ${changedItem.runs.map((r) => r.label).join(", ")} (config changed)`,
      from: changedItem.runs,
    });
  const rerunFailed = () =>
    !rerunBlocked &&
    call.mutate({
      url: endpoints.develop.experiment.reRunExperimentCell(experimentId),
      body: {
        source_ids: failedTargets.map((r) => r.run_id),
        failed_only: true,
      },
      done: `Re-running the failed ${rowNoun}s of ${failedTargets.map((r) => r.label).join(", ")}`,
      from: failedTargets,
    });
  const httpFailedCall = useMutation({
    mutationFn: ({ url, body, key }) =>
      axios.post(url, body, { headers: { "Idempotency-Key": key } }),
    retry: false,
    meta: { errorHandled: true },
  });
  // Subscribe to the Map, not the mutable action, so busy/outcome changes
  // from an unmounted sender also update the replacement header.
  const httpFailedActions = useHttpFailedActions((state) => state.byExperiment);
  const heldHttpFailed = httpFailedActions.get(experimentId);
  const httpFailedConfirm =
    confirm?.kind === "failed" ? confirm.httpAction : null;
  const shownFailedTargets = httpFailedConfirm?.runs ?? failedTargets;
  const openFailedConfirm = () => {
    if (rerunBlocked) return;
    const held = httpFailedActionFor(experimentId);
    if (held) return setConfirm({ kind: "failed", httpAction: held });
    const httpCount = failedTargets.filter(isHttpFailedTarget).length;
    if (!httpCount) return setConfirm({ kind: "failed" });
    // Snapshot the selectors and the copy shown, not live polling objects.
    const action = {
      experimentId,
      url: endpoints.develop.experiment.reRunExperimentCell(experimentId),
      runs: failedTargets.map(({ run_id, label, name }) => ({
        run_id,
        label,
        name,
      })),
      lines: [
        rerunFailedBody({ rowNoun, runs: failedTargets }),
        backoffLine(failedTargets),
        ...httpFailedRowsLines(httpCount),
      ],
      body: {
        source_ids: failedTargets.map((r) => r.run_id),
        failed_only: true,
      },
    };
    const next = new Map(useHttpFailedActions.getState().byExperiment);
    next.set(experimentId, action);
    useHttpFailedActions.setState({ byExperiment: next });
    setConfirm({ kind: "failed", httpAction: action });
  };
  const sendHttpFailed = async (action) => {
    if (
      rerunBlocked ||
      !action ||
      action.experimentId !== experimentId ||
      action.busy ||
      httpFailedActionFor(experimentId) !== action
    )
      return;
    // Claim busy synchronously across all mounts before invoking transport.
    updateHttpFailedAction(action, {
      busy: true,
      ...(!action.key
        ? {
            key: newHttpActionKey(),
            body: { ...action.body, acknowledge_http_side_effects: true },
          }
        : {}),
    });
    try {
      await httpFailedCall.mutateAsync(action);
      // A late response after reset must neither restore nor delete a newer
      // account's action, nor publish a stale success/refusal notification.
      if (!finishHttpFailed(action)) return;
      queryClient.invalidateQueries({
        queryKey: ["experiment", action.experimentId],
      });
      queryClient.invalidateQueries({ queryKey: ["develop"] });
      enqueueSnackbar(HTTP_RESEND_COPY.failedRowsStarted, {
        variant: "success",
      });
    } catch (error) {
      if (isUnknownRequestOutcome(error)) {
        updateHttpFailedAction(action, { unconfirmed: true });
      } else if (finishHttpFailed(action)) {
        enqueueSnackbar(
          httpRefusalMessage(error, HTTP_RESEND_COPY.failedRowsFailed),
          {
            variant: "error",
          },
        );
      }
    } finally {
      updateHttpFailedAction(action, { busy: false });
    }
  };
  // CR#37: Stop asks by name with counts, then toasts with Undo (= resume).
  const labels = (list) => list.map((r) => r.label).join(", ");
  const resume = async (list = resumableRuns, { quiet } = {}) => {
    try {
      const res = await resumeExperimentRuns(
        experimentId,
        list.map((r) => r.run_id),
      );
      // The server said run control is off: nothing was sent.
      if (res === null) {
        notify(NOT_IN_RELEASE, { key: "exp-resume", variant: "info" });
        return;
      }
      invalidate();
      // options-truth L7b G4: the response says which runs resumed; a
      // refused run shows its own message, never `Resumed`.
      const { resumed, refused } = resumeOutcomeOf(res?.data?.result);
      if (refused.length)
        notify(refused.join(" "), { key: "exp-resume", variant: "error" });
      if (!quiet && resumed.length)
        notify(
          `Resumed ${labels(list.filter((r) => resumed.some((x) => x.run_id === r.run_id)))} · ${fmtCount(
            resumed.reduce((n, x) => n + (x.pending ?? 0), 0),
            "example",
          )} left`,
          { key: "exp-resume", variant: "success" },
        );
    } catch (e) {
      // Run control is off on this server: Resume shows disabled with the
      // shared line from now on; say the same line here.
      if (isRunControlNotEnabled(e)) {
        notify(NOT_IN_RELEASE, { key: "exp-resume", variant: "info" });
        return;
      }
      notify(getRequestErrorMessage(e, "Could not resume the runs"), {
        key: "exp-resume",
        variant: "error",
      });
    }
  };
  // Cooperative Stop acknowledges a signal, not a final count. Only detail
  // projects its persisted STOPPED phase; R1/R3 retain the stored run status.
  useEffect(() => {
    if (!pendingStop) return;
    if (pendingStop.experimentId !== experimentId) {
      setPendingStop(null);
      return;
    }
    const settled = pendingStop.runs.map((r) =>
      runs.find((current) => current.run_id === r.run_id),
    );
    if (!settled.every((r) => r && getRunStatus(r).key === "Cancelled")) return;
    const known = settled.every(
      (r) =>
        Number.isFinite(r.progress?.done) && Number.isFinite(r.progress?.total),
    );
    const countLine = known
      ? `${settled.reduce((n, r) => n + r.progress.done, 0)} of ${fmtCount(
          settled.reduce((n, r) => n + r.progress.total, 0),
          rowNoun,
        )} kept`
      : "kept-row count unavailable";
    notify(`Stopped ${pendingStop.label} · ${countLine}`, {
      key: "exp-stop",
      undo: { onUndo: () => resume(pendingStop.runs, { quiet: false }) },
    });
    setPendingStop(null);
    // Undo calls Resume later; settlement follows only the scoped detail read.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [experimentId, pendingStop, rowNoun, runs]);
  // The runs the open Stop confirm names: the ones that were active when it
  // opened, read live, so the confirm keeps naming them and shows their
  // latest progress even if they end while it is open.
  const confirmRuns = (confirm?.runs ?? activeRuns).map(
    (r) => countedRuns.find((x) => x.run_id === r.run_id) ?? r,
  );
  const confirmProgress = progressOf(confirmRuns);
  // Stop names every run the confirm named that is still active. When the
  // server answers that run control is off, the experiment is stopped with
  // the empty-body stop instead (the classic page's Stop), so a running
  // experiment always stops spending.
  const stop = async (asked = activeRuns) => {
    const list = activeRuns.filter((r) =>
      asked.some((a) => a.run_id === r.run_id),
    );
    // Every run ended while the confirm was open: nothing to stop, and no
    // request (an empty selection is no stop at all).
    if (!list.length) {
      invalidate();
      notify(noLongerRunning(asked.length === 1 ? "run" : "runs"), {
        key: "exp-stop",
        variant: "info",
      });
      return;
    }
    const p = progressOf(list);
    try {
      const { response: res, whole } = await stopExperimentRuns(
        experimentId,
        list.map((r) => r.run_id),
      );
      invalidate();
      // The whole stop: rows whose call was already sent still finish, and
      // are saved and counted, so no count is final while any are in flight.
      // An HTTP endpoint's answer that arrives after the stop is not saved,
      // so with an HTTP source the toast only says the rows will finish. The
      // experiment's HTTP sources are its http_configs (HTTP sources have no
      // run of their own in the catalog). Only rows actually in flight are
      // announced: none, or no count given, falls through to the count.
      if (whole && res?.data?.result?.rows_in_flight > 0) {
        const kept = !(experiment?.http_configs?.length > 0);
        notify(
          `Stopped ${labels(list)}. Rows already sent will finish${
            kept ? " and be kept" : ""
          }.`,
          { key: "exp-stop" },
        );
        return;
      }
      // A response with explicit final counts can stand alone.
      // Production acknowledges only run_id/name/status: wait for detail.
      const stopped = (res?.data?.result?.runs ?? []).filter((r) =>
        list.some((askedRun) => askedRun.run_id === r.run_id),
      );
      if (
        !whole &&
        (stopped.length !== list.length ||
          !stopped.every(
            (r) =>
              getRunStatus(r).key === "Cancelled" &&
              Number.isFinite(r.done) &&
              Number.isFinite(r.total),
          ))
      ) {
        setPendingStop({ experimentId, runs: list, label: labels(list) });
        notify(
          `Stop requested for ${labels(list)}. Waiting for stopped state and kept-row count.`,
          {
            key: "exp-stop",
            variant: "info",
          },
        );
        return;
      }
      const kept = stopped.length
        ? stopped.reduce((n, r) => n + (r.done ?? 0), 0)
        : p.done;
      const of = stopped.length
        ? stopped.reduce((n, r) => n + (r.total ?? 0), 0)
        : p.total;
      notify(
        // L7c g5 (action:stop-resume): the ledger's noun (rows / tasks).
        `Stopped ${labels(list)} · ${kept} of ${fmtCount(of, rowNoun)} kept`,
        // A cancelled experiment has nothing to resume, so no Undo.
        whole
          ? { key: "exp-stop" }
          : {
              key: "exp-stop",
              undo: { onUndo: () => resume(list, { quiet: false }) },
            },
      );
    } catch (e) {
      notify(getRequestErrorMessage(e, "Could not stop the runs"), {
        key: "exp-stop",
        variant: "error",
      });
    }
  };
  // A running experiment with no active run to name: the empty-body stop
  // (production's Stop) cancels it whole, with or without run control.
  const stopWhole = async () => {
    // It ended while the confirm was open: nothing to stop, no request.
    if (!wholeStopOnly) {
      invalidate();
      notify(noLongerRunning("experiment"), {
        key: "exp-stop",
        variant: "info",
      });
      return;
    }
    try {
      await stopRuns(experimentId);
      invalidate();
      notify(`Stopped ${experiment?.name ?? "the experiment"}`, {
        key: "exp-stop",
      });
    } catch (e) {
      notify(getRequestErrorMessage(e, "Could not stop the experiment"), {
        key: "exp-stop",
        variant: "error",
      });
    }
  };

  return (
    // IT-R2 G2 P9: on desktop, keep the actions at full width on one line
    // while the experiment name ellipsizes. On narrower screens the left
    // group takes its own row and the actions take the next, with both
    // groups able to wrap internally so every control stays on screen.
    <Box
      sx={{
        paddingTop: 1.5,
        paddingX: 1,
        display: "flex",
        justifyContent: "space-between",
        gap: 2,
        alignItems: "center",
        flexWrap: "nowrap",
        ...(wrapHeader && { flexWrap: "wrap", rowGap: 1 }),
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        gap={1.5}
        sx={{
          minWidth: 0,
          flex: "1 1 auto",
          overflow: "hidden",
          ...(wrapHeader && {
            flex: "1 1 100%",
            flexWrap: "wrap",
            rowGap: 1,
            overflow: "visible",
          }),
        }}
      >
        {/* IT-R3 G6 P2 (rule 25): Back goes to the parent (the page that
            opened this one, else the dataset's Experiments tab), never
            history -1. */}
        <BackButton
          onBack={() =>
            navigate(
              fromParam && fromParam.startsWith("/")
                ? fromParam
                : `/dashboard/develop/${datasetId}?tab=experiments`,
            )
          }
        />
        {/* L7c g6 (exp:description): the description the user typed shows
            under the experiment title (one line, full text on hover). */}
        <Stack sx={{ minWidth: 0 }}>
          {narrow && foldedText ? (
            <HoverCard
              component="div"
              trigger={
                <DevelopExperimentSelect
                  experiment={experiment}
                  maxWidth={240}
                />
              }
              // The select is the control: hover shows the card, a click opens
              // the select (never pins), Tab reaches the select itself.
              triggerProps={{
                onClick: undefined,
                onKeyDown: undefined,
                tabIndex: -1,
                role: undefined,
                "aria-expanded": undefined,
                "data-testid": "experiment-name-card",
              }}
              triggerSx={{ display: "inline-flex", minWidth: 0 }}
              title={experiment?.name ?? "Experiment"}
              actions={
                <Stack direction="row" gap={0.5} sx={{ flexWrap: "wrap" }}>
                  {version && (
                    <Button size="small" onClick={openVersion}>
                      {`Open dataset v${version.number}`}
                    </Button>
                  )}
                  {showBaselineChip && (
                    <Button size="small" onClick={openPinnedCompare}>
                      {`Compare with ${pinned.label}`}
                    </Button>
                  )}
                </Stack>
              }
            >
              {foldedText}
            </HoverCard>
          ) : (
            <DevelopExperimentSelect
              experiment={experiment}
              maxWidth={narrow ? 240 : 340}
            />
          )}
          {experimentDescription(experiment) ? (
            <Typography
              typography="s3"
              color="text.secondary"
              noWrap
              title={experimentDescription(experiment)}
              data-testid="experiment-description"
              sx={{ pl: 1, maxWidth: narrow ? 300 : 520 }}
            >
              {experimentDescription(experiment)}
            </Typography>
          ) : null}
        </Stack>
        {status && (
          <CustomTooltip
            show={(stoppedRuns.length > 0 && !activeRuns.length) || !!failedTip}
            size="small"
            placement="bottom"
            arrow
            title={
              stoppedRuns.length > 0 && !activeRuns.length
                ? `Stopped${stoppedAt ? ` ${fmtTimeRelative(stoppedAt)}` : ""} · ${progressOf(stoppedRuns).done} of ${fmtCount(progressOf(stoppedRuns).total, rowNoun)} kept`
                : failedTip
            }
          >
            <span>
              <StatusChip
                // Never green while scores are missing.
                status={failedTip ? "PartialCompleted" : status.key}
                label={statusText ?? undefined}
              />
            </span>
          </CustomTooltip>
        )}
        {!narrow && version && (
          <VersionChip version={version} onClick={openVersion} />
        )}
        {!narrow && splits.length > 0 && <SplitChips splits={splits} max={2} />}
      </Stack>
      <Stack
        direction="row"
        alignItems="center"
        gap={1}
        sx={{
          ml: "auto",
          flexShrink: 0,
          ...(wrapHeader && {
            ml: 0,
            flex: "1 1 100%",
            minWidth: 0,
            flexWrap: "wrap",
          }),
        }}
      >
        {/* IT-R5 G6 P1: one `Compare ▾` (to the dataset baseline, with…)
            instead of two buttons. */}
        {datasetId && (
          <>
            <Box
              component="span"
              ref={compareRef}
              sx={{ display: "inline-flex", flexShrink: 0 }}
            >
              <Button
                variant="outlined"
                color="inherit"
                size="medium"
                startIcon={<Iconify icon="solar:transfer-horizontal-linear" width={14} />}
                endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={14} />}
                aria-haspopup="menu"
                aria-expanded={Boolean(compareAnchor) || undefined}
                onClick={(e) => setCompareAnchor(e.currentTarget)}
                data-testid="exp-compare-menu"
                sx={{ whiteSpace: "nowrap", typography: "s1" }}
              >
                Compare
              </Button>
            </Box>
            <Menu
              anchorEl={compareAnchor}
              open={Boolean(compareAnchor)}
              onClose={() => setCompareAnchor(null)}
              anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
              transformOrigin={{ vertical: "top", horizontal: "right" }}
              slotProps={{ paper: { sx: { minWidth: 260, mt: 0.5 } } }}
            >
              {showBaselineChip && (
                <MenuItem
                  onClick={() => {
                    setCompareAnchor(null);
                    openPinnedCompare();
                  }}
                  aria-label={`Compare with dataset baseline ${pinned.label}`}
                  data-testid="exp-compare-baseline"
                >
                  <ListItemIcon>
                    <Iconify icon="solar:flag-linear" width={16} />
                  </ListItemIcon>
                  <ListItemText
                    primary={`to baseline ${pinned.label}`}
                    secondary={`The dataset baseline${experimentRefOf(pinned) ? ` (${experimentRefOf(pinned)})` : ""}, next to these runs`}
                    primaryTypographyProps={{ typography: "s1" }}
                    secondaryTypographyProps={{ typography: "s3" }}
                  />
                </MenuItem>
              )}
              <MenuItem
                onClick={() => {
                  setCompareAnchor(null);
                  setPickerSignal((n) => n + 1);
                }}
                data-testid="exp-compare-with"
              >
                <ListItemIcon>
                  <Iconify icon="solar:add-circle-linear" width={16} />
                </ListItemIcon>
                <ListItemText
                  primary="with…"
                  secondary="Pick runs from this or other experiments"
                  primaryTypographyProps={{ typography: "s1" }}
                  secondaryTypographyProps={{ typography: "s3" }}
                />
              </MenuItem>
            </Menu>
          </>
        )}
        {datasetId && (
          // IT-R2 G2 P1: `Runs in this experiment` first, then `Other
          // experiments on Support ops tasks` (#3B OpenAI Agents SDK, #3C
          // CrewAI…); the ticked runs open side by side in the Matrix.
          <RunPickerPopover
            datasetId={datasetId}
            excludeIds={[]}
            includeIds={runIds}
            datasetName={datasetName ?? undefined}
            label="Compare with…"
            openSignal={pickerSignal}
            anchorEl={compareRef.current}
            onPick={(picks) => {
              if (picks.length < 2) return;
              const baselineId =
                pinnedId && picks.includes(pinnedId)
                  ? pinnedId
                  : picks.find((id) => runIds.includes(id)) ?? picks[0];
              navigate(
                compareUrl({
                  datasetId,
                  runIds: [
                    baselineId,
                    ...picks.filter((id) => id !== baselineId),
                  ],
                  baselineId,
                  tab: "matrix",
                  from: here,
                }),
              );
            }}
          />
        )}
        {/* the interface contract (§9 transfer, M6): who ran, deleted and re-scored here. */}
        <CustomTooltip show size="small" arrow title="Audit log">
          <IconButton
            aria-label="Audit log"
            onClick={() => setAuditOpen(true)}
            data-testid="exp-audit-log"
            sx={{
              border: "1px solid",
              borderColor: "divider",
              width: 38,
            }}
          >
            <Iconify icon="solar:history-linear" width={16} />
          </IconButton>
        </CustomTooltip>
        {auditOpen && (
          <AuditDrawer
            open
            onClose={() => setAuditOpen(false)}
            scope={`experiment:${experimentId}`}
            title={experiment?.name ?? undefined}
          />
        )}
        {fixFirst && (
          // Rule 38: the page says Don't ship → `Test a fix` is the one
          // contained purple primary (Rerun is outlined). IterateButton is
          // G3's (outlined); the look is set here until it takes a variant.
          <Box
            component="span"
            sx={{
              display: "inline-flex",
              flexShrink: 0,
              "& [data-testid=iterate-button]:not(.Mui-disabled)": {
                bgcolor: "primary.main",
                color: "primary.contrastText",
                borderColor: "primary.main",
                "&:hover": { bgcolor: "primary.dark" },
              },
            }}
            data-testid="exp-primary-fix"
          >
            <IterateButton
              datasetId={datasetId}
              experimentId={experimentId}
              runIds={runIds}
              baselineId={pageBaselineId}
            />
          </Box>
        )}
        {/* The primary action: Stop while running, Resume when stopped
            (CR#37, where Stop was), else Rerun ▾ (CR#38). */}
        {(activeRuns.length > 0 || wholeStopOnly) && canEdit ? (
          <CustomTooltip
            show
            size="small"
            arrow
            title={
              activeRuns.length > 0
                ? `Stop ${labels(activeRuns)}. Every ${rowNoun} done when you stop is kept${canResumeLater ? "; resume later" : ""}.`
                : `Stop this experiment. Every ${rowNoun} done when you stop is kept.`
            }
          >
            <Button
              variant="outlined"
              color="error"
              size="medium"
              startIcon={<Iconify icon="solar:stop-circle-linear" width={16} />}
              onClick={() => {
                // options-truth L7b G4 (action:stop-resume): the confirm
                // reads the runs' progress now, not the last poll.
                queryClient.invalidateQueries({
                  queryKey: ["experiment", experimentId],
                });
                // The confirm keeps naming the runs active now, even if
                // they end while it is open.
                setConfirm({
                  kind: activeRuns.length > 0 ? "stop" : "stop-whole",
                  runs: activeRuns,
                });
              }}
              data-testid="exp-stop"
            >
              Stop
            </Button>
          </CustomTooltip>
        ) : resumableRuns.length > 0 && canEdit ? (
          runControl === "off" ? (
            // The server does not resume single runs here: Resume stays in
            // place, disabled, with the shared line, and sends nothing.
            <NotInReleaseButton
              variant="contained"
              color="primary"
              size="medium"
              startIcon={<Iconify icon="solar:play-circle-linear" width={16} />}
              data-testid="exp-resume"
            >
              {`Resume ${stoppedProgress.left} left`}
            </NotInReleaseButton>
          ) : (
            <CustomTooltip
              show
              size="small"
              arrow
              title={`Resume ${labels(resumableRuns)} where they stopped`}
            >
              <Button
                variant="contained"
                color="primary"
                size="medium"
                startIcon={
                  <Iconify icon="solar:play-circle-linear" width={16} />
                }
                onClick={() => resume()}
                data-testid="exp-resume"
              >
                {`Resume ${stoppedProgress.left} left`}
              </Button>
            </CustomTooltip>
          )
        ) : null}
        {/* dataset integration FE-0: absent when no run here can be started again or
            fixed (e.g. TS #3: code and harness runs only). */}
        {canEdit && (fixHref || canRerunAny) && (
          <Box
            component="span"
            ref={rerunAnchorRef}
            sx={{ display: "inline-flex", flexShrink: 0 }}
            data-testid="exp-rerun-anchor"
          >
            {rerunBlocked && (
              <Box component="span" id={rerunReasonId} sx={visuallyHidden}>
                {rerunBlocked}
              </Box>
            )}
            <CustomTooltip
              show={!rerunOpen}
              title={rerunBlocked || (notRunYet ? NOTHING_RAN : RERUN_TOOLTIP)}
              size="small"
              arrow
            >
              {/* P9: while Stop / Resume holds the primary slot, Rerun is its
                icon (same menu), so the row keeps its width. */}
              {activeRuns.length || resumableRuns.length ? (
                <span style={{ display: "inline-flex" }}>
                  <IconButton
                    aria-label="Rerun"
                    aria-describedby={rerunBlocked ? rerunReasonId : undefined}
                    onClick={() => !rerunBlocked && setRerunOpen(true)}
                    disabled={call.isPending || Boolean(rerunBlocked)}
                    sx={{
                      border: "1px solid",
                      borderColor: "divider",
                      width: 38,
                      color: "primary.main",
                    }}
                  >
                    <Iconify icon="solar:restart-linear" width={16} />
                  </IconButton>
                </span>
              ) : (
                <span style={{ display: "inline-flex" }}>
                  <Button
                    variant="outlined"
                    color="primary"
                    size="medium"
                    startIcon={<Iconify icon="solar:restart-linear" width={16} />}
                    endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={14} />}
                    onClick={() => !rerunBlocked && setRerunOpen(true)}
                    aria-describedby={rerunBlocked ? rerunReasonId : undefined}
                    disabled={
                      call.isPending || notRunYet || Boolean(rerunBlocked)
                    }
                    aria-label={
                      notRunYet ? `Rerun · ${NOTHING_RAN}` : undefined
                    }
                    data-testid="exp-rerun"
                  >
                    Rerun
                  </Button>
                </span>
              )}
            </CustomTooltip>
          </Box>
        )}
        {/* Splits alone have no action here; the name card lists them. */}
        {narrow && (version || showBaselineChip) && (
          <>
            <CustomTooltip show size="small" arrow title="More actions">
              <IconButton
                aria-label="More actions"
                onClick={(e) => setMoreAnchor(e.currentTarget)}
                sx={{
                  border: "1px solid",
                  borderColor: "divider",
                  width: 38,
                }}
              >
                <Iconify icon="solar:menu-dots-linear" width={16} />
              </IconButton>
            </CustomTooltip>
            <Menu
              anchorEl={moreAnchor}
              open={Boolean(moreAnchor)}
              onClose={() => setMoreAnchor(null)}
              anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
              transformOrigin={{ vertical: "top", horizontal: "right" }}
              slotProps={{ paper: { sx: { minWidth: 260, mt: 0.5 } } }}
            >
              {showBaselineChip && (
                <MenuItem
                  onClick={() => {
                    setMoreAnchor(null);
                    openPinnedCompare();
                  }}
                >
                  <ListItemIcon>
                    <Iconify icon="solar:flag-linear" width={16} />
                  </ListItemIcon>
                  <ListItemText
                    primary={`Compare with dataset baseline ${pinned.label}`}
                    primaryTypographyProps={{ typography: "s1" }}
                  />
                </MenuItem>
              )}
              {version && (
                <MenuItem
                  onClick={() => {
                    setMoreAnchor(null);
                    openVersion();
                  }}
                >
                  <ListItemIcon>
                    <Iconify icon="solar:branching-paths-up-linear" width={16} />
                  </ListItemIcon>
                  <ListItemText
                    primary={`Open dataset v${version.number}`}
                    secondary={
                      splits.length
                        ? `Splits: ${splits.map((sp) => sp.name).join(", ")}`
                        : undefined
                    }
                    primaryTypographyProps={{ typography: "s1" }}
                    secondaryTypographyProps={{ typography: "s3" }}
                  />
                </MenuItem>
              )}
            </Menu>
          </>
        )}
        <Menu
          anchorEl={() => rerunAnchorRef.current}
          open={rerunOpen}
          onClose={() => setRerunOpen(false)}
          anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
          transformOrigin={{ vertical: "top", horizontal: "right" }}
          slotProps={{
            paper: {
              // MenuItem is nowrap by default: with many runs the cost /
              // place line ran past the 420 px edge and was cut off.
              sx: {
                minWidth: 300,
                maxWidth: 420,
                mt: 0.5,
                "& .MuiMenuItem-root": { whiteSpace: "normal" },
              },
              "data-testid": "exp-rerun-menu",
            },
          }}
        >
          {/* dataset integration FE-0 (owner Q12): each item is absent (not disabled)
              when it would act on a run Future AGI cannot start again or
              change itself (code, harness, voice, upload). MUI Menu takes
              no Fragment, so every item carries its own condition. */}
          {fixHref && (
            <MenuItem
              onClick={() => {
                setRerunOpen(false);
                navigate(fixHref);
              }}
              data-testid="exp-rerun-test-fix"
            >
              <ListItemIcon>
                <Iconify icon="solar:branching-paths-up-linear" width={16} />
              </ListItemIcon>
              <ListItemText
                primary={
                  fixTargetLabel
                    ? `Test a fix on ${fixTargetLabel}`
                    : "Test a fix…"
                }
                secondary="Change the model, settings or tools, rerun some rows, compare"
                primaryTypographyProps={{ typography: "s1" }}
                secondaryTypographyProps={{ typography: "s3" }}
              />
            </MenuItem>
          )}
          {fixHref && canRerunAny && <Divider />}
          {canRerunAny && (
            <MenuItem
              onClick={() => {
                setRerunOpen(false);
                setConfirm({ kind: "rerun" });
              }}
              data-testid="exp-rerun-all"
              disabled={Boolean(rerunBlocked)}
            >
              <ListItemIcon>
                <Iconify icon="solar:restart-linear" width={16} />
              </ListItemIcon>
              <ListItemText
                primary={allLabel}
                secondary={rerunBlocked || allLine}
                primaryTypographyProps={{ typography: "s1" }}
                secondaryTypographyProps={{ typography: "s3" }}
              />
            </MenuItem>
          )}
          {/* IT-R3 G6 P2: disabled items stay readable, greyed, with the
              reason (never struck through). */}
          {canRerunAny && (
            <MenuItem
              disabled={
                (!failedItem.enabled && !heldHttpFailed) ||
                Boolean(rerunBlocked)
              }
              onClick={() => {
                setRerunOpen(false);
                openFailedConfirm();
              }}
              sx={{ "&.Mui-disabled": { opacity: 1 } }}
              data-testid="exp-rerun-failed"
            >
              <ListItemIcon
                sx={{ opacity: failedItem.enabled || heldHttpFailed ? 1 : 0.5 }}
              >
                <Iconify icon="solar:danger-circle-linear" width={16} />
              </ListItemIcon>
              <ListItemText
                primary={
                  heldHttpFailed?.unconfirmed
                    ? HTTP_RESEND_COPY.checkAgain
                    : failedItem.primary
                }
                secondary={
                  rerunBlocked ||
                  (heldHttpFailed?.unconfirmed
                    ? HTTP_RESEND_COPY.checkAgainHelp
                    : failedItem.enabled
                      ? [failedItem.secondary, plan.failed.places]
                          .filter(Boolean)
                          .join(" · ")
                      : failedItem.secondary)
                }
                primaryTypographyProps={{
                  typography: "s1",
                  color:
                    failedItem.enabled || heldHttpFailed
                      ? "text.primary"
                      : "text.disabled",
                }}
                secondaryTypographyProps={{
                  typography: "s3",
                  color: "text.secondary",
                }}
              />
            </MenuItem>
          )}
          {changesRun && (
            <MenuItem
              disabled={rerunChangesPending}
              onClick={() => {
                if (rerunChangesPending) return;
                setRerunOpen(false);
                openRerunWithChanges({ runId: changesRun.run_id });
              }}
              data-testid="exp-rerun-changes"
            >
              <ListItemIcon>
                <Iconify icon="solar:refresh-linear" width={16} />
              </ListItemIcon>
              <ListItemText
                primary="Rerun with changes…"
                secondary={`Start from ${changesRun.label}${changesRun.name ? ` ${changesRun.name}` : ""}, change a setting, compare`}
                primaryTypographyProps={{ typography: "s1" }}
                secondaryTypographyProps={{ typography: "s3" }}
              />
            </MenuItem>
          )}
          {canRerunAny && <Divider />}
          {canRerunAny && (
            <MenuItem
              disabled={!changedItem.enabled || Boolean(rerunBlocked)}
              onClick={() => {
                setRerunOpen(false);
                setConfirm({ kind: "changed" });
              }}
              sx={{ "&.Mui-disabled": { opacity: 1 } }}
              data-testid="exp-rerun-changed-configs"
            >
              <ListItemIcon sx={{ opacity: changedItem.enabled ? 1 : 0.5 }}>
                <Iconify icon="solar:tuning-2-linear" width={16} />
              </ListItemIcon>
              <ListItemText
                primary={changedItem.primary}
                secondary={rerunBlocked || changedItem.secondary}
                primaryTypographyProps={{
                  typography: "s1",
                  color: changedItem.enabled ? "text.primary" : "text.disabled",
                }}
                secondaryTypographyProps={{
                  typography: "s3",
                  color: "text.secondary",
                }}
              />
            </MenuItem>
          )}
        </Menu>
      </Stack>
      <ConfirmDialog
        open={confirm?.kind === "stop"}
        title={`Stop ${labels(confirmRuns)}?`}
        // L7c g5 (action:stop-resume): the count here can be a poll behind
        // the run, so it says `about`; the toast then reads the server's
        // count from the stop response. One noun with the ledger.
        // "Resume later" is promised only once the server said it resumes
        // single runs.
        body={`So far about ${confirmProgress.done} of ${fmtCount(confirmProgress.total, rowNoun)} are done; every ${rowNoun} done when you stop is kept.${canResumeLater ? " You can resume the others later." : ""}`}
        items={confirmRuns.map((r) => `${r.label ?? ""} ${r.name ?? ""}`.trim())}
        confirmLabel="Stop run"
        cancelLabel="Keep running"
        danger
        onConfirm={() => {
          const asked = confirm?.runs ?? activeRuns;
          setConfirm(null);
          stop(asked);
        }}
        onClose={() => setConfirm(null)}
      />
      <ConfirmDialog
        open={confirm?.kind === "stop-whole"}
        title={`Stop ${experiment?.name ?? "this experiment"}?`}
        body={`Every ${rowNoun} done when you stop is kept.`}
        confirmLabel="Stop experiment"
        cancelLabel="Keep running"
        danger
        onConfirm={() => {
          setConfirm(null);
          stopWhole();
        }}
        onClose={() => setConfirm(null)}
      />
      <ConfirmDialog
        open={
          confirm?.kind === "failed" &&
          (!httpFailedConfirm ||
            (httpFailedConfirm.experimentId === experimentId &&
              heldHttpFailed === httpFailedConfirm))
        }
        title={
          httpFailedConfirm
            ? HTTP_RESEND_COPY.failedRowsTitle
            : `Rerun ${fmtCount(plan.failed.rows + plan.failed.errored, `failed ${rowNoun}`)} across ${fmtCount(failedTargets.length, "run")}?`
        }
        body={[
          ...(httpFailedConfirm?.lines ?? [
            rerunFailedBody({ rowNoun, runs: failedTargets }),
            backoffLine(failedTargets),
          ]),
          httpFailedConfirm?.unconfirmed
            ? HTTP_RESEND_COPY.checkAgainHelp
            : null,
        ]
          .filter(Boolean)
          .join(" ")}
        items={shownFailedTargets.map((r) =>
          `${r.label ?? ""} ${r.name ?? ""}`.trim(),
        )}
        confirmLabel={
          httpFailedConfirm?.unconfirmed
            ? HTTP_RESEND_COPY.checkAgain
            : httpFailedConfirm
              ? HTTP_RESEND_COPY.failedRowsConfirm
              : `Rerun failed ${rowNoun}s`
        }
        confirmDisabled={Boolean(rerunBlocked)}
        cancelLabel={
          httpFailedConfirm
            ? httpFailedConfirm.unconfirmed
              ? HTTP_RESEND_COPY.close
              : HTTP_RESEND_COPY.cancel
            : "Keep results"
        }
        danger={false}
        busy={Boolean(httpFailedConfirm?.busy)}
        onConfirm={() => {
          if (rerunBlocked) return;
          if (httpFailedConfirm) return sendHttpFailed(httpFailedConfirm);
          // Polling/config hydration can turn a native dialog into an HTTP
          // selection. Show its informed snapshot and require another click.
          if (
            httpFailedActionFor(experimentId) ||
            failedTargets.some(isHttpFailedTarget)
          )
            return openFailedConfirm();
          setConfirm(null);
          rerunFailed();
        }}
        onClose={() => {
          if (httpFailedConfirm?.busy) return;
          if (httpFailedConfirm && !httpFailedConfirm.key)
            finishHttpFailed(httpFailedConfirm);
          setConfirm(null);
        }}
      />
      <ConfirmDialog
        open={confirm?.kind === "changed"}
        title={`Rerun ${fmtCount(changedItem.runs.length, "run")} whose config changed?`}
        body={rerunChangedBody({
          secondary: changedItem.secondary,
          rowNoun,
          runs: changedItem.runs,
        })}
        items={changedItem.runs.map((r) => `${r.label ?? ""} ${r.name ?? ""}`.trim())}
        confirmLabel="Rerun"
        confirmDisabled={Boolean(rerunBlocked)}
        cancelLabel="Keep results"
        danger={false}
        onConfirm={() => {
          setConfirm(null);
          rerunChanged();
        }}
        onClose={() => setConfirm(null)}
      />
      <ConfirmDialog
        open={confirm?.kind === "rerun"}
        title={`Re-run ${experimentLabel(experiment ?? undefined)}?`}
        body={
          rerunHere.allHere
            ? rerunAllBody({ rowNoun, allLine, runs: rerunHere.here })
            : rerunSomeBody({ rowNoun, allLine, runs: rerunHere.here })
        }
        confirmLabel="Re-run all"
        confirmDisabled={Boolean(rerunBlocked)}
        cancelLabel="Keep results"
        danger={false}
        onConfirm={() => {
          setConfirm(null);
          rerunAll();
        }}
        onClose={() => setConfirm(null)}
      />
    </Box>
  );
};

export default ExperimentRow;
