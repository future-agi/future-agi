import React, {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  Box,
  CircularProgress,
  GlobalStyles,
  Link,
  Stack,
  Typography,
} from "@mui/material";
import { useParams } from "react-router";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import EvaluationDrawer from "src/sections/common/EvaluationDrawer/EvaluationDrawer";
import {
  isCanonicalRunCatalogUnavailableError,
  isDatasetRunsCatalogFallback,
  isEmptyInlineRunCatalog,
  useDatasetRuns,
  useExperimentDetail,
} from "src/api/develop/runs";
import ClassicExperimentDataView from "src/sections/experiment-detail-classic/ExperimentData/ClassicExperimentDataView";
import { useEvalMovementRefusal } from "src/api/develop/eval-movement";
import { isPhoneToastWidth } from "src/components/snackbar/toastPlacement";

import { runResultsKey } from "src/api/develop/run-results";
import { pollIntervalFor } from "src/sections/common/Runs/runStatus";
import { useExperimentDetailContext } from "../experiment-context";
import RunResultsView from "../results/RunResultsView";
import ExperimentRunHistory, {
  useExperimentComparison,
} from "../ExperimentRunHistory";
import useResultsUrlState, {
  experimentDefaultBaseline,
} from "../results/useResultsUrlState";

/**
 * Baseline on the experiment page: `baseline=` if it is one of its runs,
 * else the dataset's pinned baseline when it is one of them (R3 MUST 3:
 * TS #2 → #2B, as on the leaderboard), else run A (C18).
 */
export function experimentBaseline(runIds, requested, pinnedId) {
  return experimentDefaultBaseline(runIds, requested, pinnedId);
}

// OME-965 · one state table for the dataset pin and All evaluations (K2):
// Drawer / eligible CI summary          | Note / action
// Closed / any                          | No note; Results toolbar and Back.
// Open / pending, success, wrong error  | No note; existing list action, Close.
// Open / unknown or null catalog alone  | No note; existing list action, Close.
// Open / exact settled 409, current key | One L-60 note, below the title;
//                                         existing list action, Close.
// Newer confirmed catalog or old scope  | Earlier attempts cannot show a note.
// The exact 409 is quiet in every row; unrelated errors keep ordinary reporting
// with the phone toast below the protected experiment and drawer headers.
// Opening focuses Close; dismissal returns to the Results opener. The view's
// URL baseline is an independent choice, not a dataset pin.

const NOTE =
  "This comparison uses the baseline selected for this view. Evaluation movement is unavailable because the dataset has no pinned baseline.";

function resultsEvalOpener(host) {
  const bar = host?.querySelector('[data-action-bar="results"]');
  return [
    ...(bar?.querySelectorAll(
      '[data-action="addEvaluations"], [aria-label="More actions"]',
    ) ?? []),
  ].find(
    (button) =>
      !button.disabled &&
      !button.closest(
        '[aria-hidden="true"][data-measure-kind], [data-measure-id]',
      ),
  );
}

// Like Compare runs, reserve the phone heading only for the lifetime of
// this route. The snackbar still owns placement and reporting elsewhere.
function useEvaluationToastFloor(hostRef, open, experimentId, ready) {
  const [bottom, setBottom] = useState(null);
  useLayoutEffect(() => {
    const host = hostRef.current;
    if (!host) return undefined;
    const main = host.closest("main") ?? host.parentElement;
    const selector = main?.querySelector('[aria-label="Switch experiment"]');
    const back = [...(main?.querySelectorAll("button") ?? [])].find(
      (button) => button.textContent.trim() === "Back",
    );
    const header = open
      ? host.querySelector("[data-experiment-evaluations-header]")
      : null;
    const paper = header?.closest(".MuiDrawer-paper");
    const status = paper?.querySelector('[role="status"]');
    const targets = [selector, back, header, status].filter(Boolean);
    const measure = () => {
      if (!isPhoneToastWidth(window.innerWidth)) {
        setBottom(null);
        return;
      }
      // A populated list places Add right below the title and note; an
      // unrelated toast must not cover that action either.
      const add = [...(paper?.querySelectorAll("button") ?? [])].find(
        (button) => button.textContent.trim() === "Add",
      );
      const protectedTargets = add ? [...targets, add] : targets;
      const floor = Math.max(
        0,
        ...protectedTargets.map((target) => {
          const rect = target.getBoundingClientRect();
          return rect.width > 0 && rect.height > 0 ? rect.bottom : 0;
        }),
      );
      setBottom(floor ? Math.ceil(floor) : null);
    };
    measure();
    const observer =
      typeof ResizeObserver === "function" ? new ResizeObserver(measure) : null;
    targets.forEach((target) => observer?.observe(target));
    // The list can settle after the drawer opens without changing the
    // paper's size. Re-measure when it replaces the skeleton or empty state.
    const listChanges =
      paper && typeof MutationObserver === "function"
        ? new MutationObserver(measure)
        : null;
    listChanges?.observe(paper, { childList: true, subtree: true });
    window.addEventListener("resize", measure);
    window.addEventListener("scroll", measure, true);
    return () => {
      observer?.disconnect();
      listChanges?.disconnect();
      window.removeEventListener("resize", measure);
      window.removeEventListener("scroll", measure, true);
    };
  }, [hostRef, open, experimentId, ready]);
  return bottom;
}

/**
 * Experiment Data tab (PRODUCT-SPEC §3.10.1): the results surface over this
 * experiment's runs only. A single-run experiment is the same grid with one
 * run. `Add Evaluations` keeps the dataset's EvaluationDrawer.
 */
function ExperimentDataView() {
  const { experimentId } = useParams();
  const queryClient = useQueryClient();
  const { evaluateOpen, setEvaluateOpen } = useExperimentDetailContext();
  const url = useResultsUrlState();
  const {
    data: experiment,
    isLoading,
    isError,
    error,
    failureReason,
  } = useExperimentDetail(experimentId, {
    retry: (count, err) =>
      !isCanonicalRunCatalogUnavailableError(err) && count < 3,
    meta: { errorHandled: true },
    refetchInterval: (query) =>
      pollIntervalFor(query.state.data?.data?.result?.runs ?? []),
  });
  const useClassicResultsFallback =
    isCanonicalRunCatalogUnavailableError(error) ||
    isCanonicalRunCatalogUnavailableError(failureReason) ||
    isDatasetRunsCatalogFallback(experiment) ||
    isEmptyInlineRunCatalog(experiment);

  const allRuns = useMemo(() => experiment?.runs ?? [], [experiment]);
  // The runs a link names, kept inside the experiment's readable catalog,
  // else the Run history group; the page header reads the same runs. Named
  // runs whose set-ups differ keep the Run history group, and the line
  // above the grid says why.
  const { history, runs, linked, apart } = useExperimentComparison(allRuns);
  const runIds = useMemo(() => runs.map((r) => r.run_id), [runs]);
  const datasetId = experiment?.dataset_id;
  const { data: datasetRuns } = useDatasetRuns(datasetId, {
    enabled: Boolean(datasetId) && !useClassicResultsFallback,
  });
  const hostRef = useRef(null);
  const openerRef = useRef(null);
  const wasOpen = useRef(false);
  const [movementScope, setMovementScope] = useState(null);
  // The experiment whose scores of the expected answers are open.
  const [expectedOf, setExpectedOf] = useState(null);
  const noteEligibleRuns = useCallback((scope, baseline, eligible) => {
    setMovementScope(eligible ? { scope, baseline, eligible } : null);
  }, []);
  const openEvaluations = useCallback(
    (trigger) => {
      // The menu item unmounts. The real More button is the return target.
      openerRef.current =
        trigger instanceof Element &&
        trigger.matches('[data-action="addEvaluations"]')
          ? trigger
          : resultsEvalOpener(hostRef.current);
      setEvaluateOpen(true);
    },
    [setEvaluateOpen],
  );
  useEffect(() => {
    if (!evaluateOpen && wasOpen.current) {
      const opener = openerRef.current;
      const fallback = resultsEvalOpener(hostRef.current);
      (opener?.isConnected && !opener.disabled ? opener : fallback)?.focus({
        preventScroll: true,
      });
      openerRef.current = null;
    }
    wasOpen.current = evaluateOpen;
  }, [evaluateOpen]);
  const toastFloor = useEvaluationToastFloor(
    hostRef,
    evaluateOpen,
    experimentId,
    Boolean(datasetId),
  );
  const defaultBaseline = experimentBaseline(
    runIds,
    null,
    datasetRuns?.pinned_run_id,
  );
  const baselineId =
    url.baseline === "none"
      ? "none"
      : experimentBaseline(runIds, url.baseline, datasetRuns?.pinned_run_id);

  const eligible =
    movementScope?.scope === experimentId &&
    movementScope.baseline === baselineId
      ? movementScope.eligible
      : "";
  const noPin = useEvalMovementRefusal(experimentId, datasetId, eligible);

  const refresh = useCallback(async () => {
    const readResults = () =>
      queryClient.invalidateQueries({ queryKey: runResultsKey(datasetId) });
    readResults();
    // A quick evaluator can finish between these two reads: the detail then
    // says Completed (so nothing polls) while the results were read before
    // the scores landed. Results read after the detail cannot miss them; one
    // still scoring is followed by the header (useScoringResultsRefresh).
    await queryClient.invalidateQueries({
      queryKey: ["experiment", experimentId],
    });
    readResults();
  }, [queryClient, datasetId, experimentId]);

  // Column options for the Evaluate drawer's mapping (user columns only).
  const { data: columnOptions } = useQuery({
    queryKey: ["experiment-column-config", experimentId],
    queryFn: () =>
      axios.get(endpoints.develop.experiment.experimentDetail(experimentId), {
        params: { column_config_only: true },
      }),
    select: (res) =>
      (res?.data?.result?.column_config ?? [])
        .filter(
          (c) =>
            !["evaluation", "experiment"].includes(c?.origin_type) &&
            !c?.name?.startsWith("Experiment"),
        )
        .map((c) => ({
          headerName: c.name,
          field: c.id,
          originType: c.origin_type,
          dataType: c.data_type,
        })),
    enabled: !!experimentId && evaluateOpen,
    refetchOnWindowFocus: false,
  });

  if (useClassicResultsFallback) {
    const partialRuns = experiment?.partial_runs_total ?? 0;
    return (
      <>
        {partialRuns > 0 && (
          <Typography
            role="status"
            typography="s2"
            color="text.secondary"
            sx={{ px: 2, pt: 1 }}
          >
            {`This view has all of the newest results. ${
              partialRuns === 1
                ? "1 recorded run holds only a part of them and is"
                : `${partialRuns} recorded runs hold only a part of them and are`
            } not shown.`}
          </Typography>
        )}
        <ClassicExperimentDataView />
      </>
    );
  }
  if (isLoading || (!experiment && !isError)) {
    return (
      <Stack
        alignItems="center"
        justifyContent="center"
        sx={{ flex: 1, py: 8 }}
      >
        <CircularProgress size={24} />
      </Stack>
    );
  }
  if (isError || !datasetId) {
    return (
      <Box sx={{ px: 2, py: 4 }}>
        <Typography typography="s1" color="text.secondary">
          This experiment could not be loaded.
        </Typography>
      </Box>
    );
  }

  // The evaluations score the expected answers too. Those scores belong to no
  // run: the original view, which every run writes as well, shows them.
  const scoresExpected =
    Boolean(experiment.column_id) && experiment.user_eval_metrics?.length > 0;
  const showExpected = scoresExpected && expectedOf === experimentId;
  const expectedNote = scoresExpected && (
    <Typography
      typography="s2"
      color="text.secondary"
      component="div"
      sx={{ px: 2, pt: 1 }}
    >
      {showExpected
        ? "The newest results, with the scores of the expected answers. "
        : "The evaluations score the expected answers too. "}
      <Link
        component="button"
        type="button"
        onClick={() => setExpectedOf(showExpected ? null : experimentId)}
        sx={{ typography: "s2", verticalAlign: "baseline" }}
      >
        {showExpected ? "Back to the runs" : "Show these scores"}
      </Link>
    </Typography>
  );
  if (showExpected) {
    return (
      <>
        {expectedNote}
        <ClassicExperimentDataView />
      </>
    );
  }

  return (
    <Box ref={hostRef} sx={{ display: "contents" }}>
      <GlobalStyles
        styles={{
          "@media (max-width:599.95px)": {
            'body [data-menu-item="addEvaluations"]': { minHeight: 44 },
            ...(toastFloor != null && {
              "body .fa-toasts-phone": {
                top: `max(calc(env(safe-area-inset-top, 0px) + 8px), ${toastFloor + 8}px) !important`,
                maxHeight: `calc(100dvh - ${toastFloor + 16}px)`,
                overflowY: "auto",
              },
            }),
          },
        }}
      />
      <ExperimentRunHistory
        history={history}
        selectedRuns={linked ?? undefined}
        apartRuns={apart ?? undefined}
      />
      {expectedNote}
      <RunResultsView
        datasetId={datasetId}
        runIds={runIds}
        baselineId={baselineId}
        mode="experiment"
        experimentId={experimentId}
        initialRuns={runs}
        onBaselineChange={(id) => {
          const inDefaultGroup =
            !history?.groups?.length || history.runs === history.groups[0];
          url.patch({
            baseline: id === defaultBaseline ? null : id,
            ...(!inDefaultGroup && runs[0]?.run_id
              ? { history: runs[0].run_id }
              : {}),
          });
        }}
        onAddEvaluations={openEvaluations}
        onEvalMovementRunsChange={noteEligibleRuns}
        onExperimentEdited={refresh}
      />
      <EvaluationDrawer
        open={evaluateOpen}
        onClose={() => setEvaluateOpen(false)}
        allColumns={columnOptions ?? []}
        refreshGrid={refresh}
        module="experiment"
        id={datasetId}
        showAdd
        showTest
        runLabel="Add & Run"
        experimentList
        listStatus={evaluateOpen && noPin ? NOTE : undefined}
      />
    </Box>
  );
}

export default ExperimentDataView;
