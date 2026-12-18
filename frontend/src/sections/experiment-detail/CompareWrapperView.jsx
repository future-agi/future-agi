import React, {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { isSurfaceShown } from "src/launch/launchSwitch";
import {
  Box,
  Button,
  GlobalStyles,
  Link,
  Stack,
  Typography,
  useMediaQuery,
} from "@mui/material";
import {
  Link as RouterLink,
  useLocation,
  useNavigate,
  useParams,
} from "react-router-dom";
import Iconify from "src/components/iconify";
import { shareLinkOf, shareLinkSummary } from "./results/shareLink";
import { copyText } from "src/sections/common/ux/CopyButton";
import notify from "src/sections/common/ux/toast";
import { fmtCount } from "src/sections/common/format/fmt";
import { useDatasetKind } from "src/sections/common/Datasets/datasetKind";
import { getRunStatus } from "src/sections/common/Runs/runStatus";
import { useDatasetRuns } from "src/api/develop/runs";
import { useDevelopDatasetList } from "src/api/develop/develop-detail";
import BackButton from "../develop-detail/Common/BackButton";
import LeaderboardCrumbs from "./LeaderboardCrumbs";
import LeaderboardRunHeading, {
  leaderboardLanding,
} from "./LeaderboardRunHeading";
import ExperimentBar from "./ExperimentBar";
import RunResultsView from "./results/RunResultsView";
import useResultsUrlState, {
  MAX_COMPARE_RUNS,
} from "./results/useResultsUrlState";
import ExperimentAnalysisView from "./ExperimentSummary/Analysis/ExperimentAnalysisView";
import { useMatrix, useRunConfigs } from "src/api/develop/r2";
import {
  rowsPill,
  serializePills,
} from "src/sections/common/Results/filterPills";
import {
  CompareSummaryContext,
  buildCompareSummary,
  evaluatorsOfMatrix,
} from "./compareSummary";
import { useCandidateRunId } from "src/api/develop/analysis";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { readR2Params } from "src/sections/common/Analysis/analysisLinks";
import ConfigDiffStrip from "src/sections/common/Runs/ConfigDiffStrip";
import { stripCandidate } from "src/sections/common/Runs/configDiff";
import MatrixView from "./matrix/MatrixView";
import { lineUpLine, matrixBaselineIds } from "./matrix/comparableRuns";
import { resolveComparePlan } from "./results/comparePlan";
import PathsView from "./paths/PathsView"; // R4-F frozen line
import IterateButton from "./iterate/IterateButton";
import IterateDock from "./iterate/IterateDock";
import RunActionConfirmHost from "src/sections/develop-detail/Experiment/RunActionConfirmHost";
import IterateResultBanner from "./iterate/IterateResultBanner";
import LineageRibbon from "./iterate/LineageRibbon";
import CandidateSelect from "./results/CandidateSelect";
import { defaultCompare, versionTags } from "./results/pageCandidate";
import BaselinePicker from "src/sections/common/Runs/BaselinePicker";
import { useRunColors } from "src/sections/common/Runs/runColors";
import { summaryRunName } from "./ExperimentSummary/Analysis/summaryNames";
import { runShortName } from "src/sections/common/Runs/runLabel";
import { classifyLegacyCompare } from "src/utils/legacyRunIds";
import CompareBlockedState from "./CompareBlockedState";
import { isPhoneToastWidth } from "src/components/snackbar/toastPlacement";

/**
 * Calls `onChange` when the heading row can have moved or re-wrapped
 * without a window resize or scroll: the row changes size (the title
 * wraps), something laid out before it changes size, or an element (a
 * notice, say) is added or removed above it. Without ResizeObserver only
 * the added and removed elements are seen.
 * @returns {() => void} stops watching
 */
function watchHeadingLayout(row, onChange) {
  if (!row) return () => {};
  const ancestors = [];
  for (let el = row.parentElement; el; el = el.parentElement) {
    ancestors.push(el);
    if (el === document.body) break;
  }
  const sizes =
    typeof ResizeObserver === "function" ? new ResizeObserver(onChange) : null;
  const observeSizes = () => {
    if (!sizes) return;
    sizes.disconnect();
    sizes.observe(row);
    [row, ...ancestors.filter((el) => el !== document.body)].forEach((el) => {
      for (let s = el.previousElementSibling; s; s = s.previousElementSibling)
        sizes.observe(s);
    });
  };
  observeSizes();
  const children =
    typeof MutationObserver === "function"
      ? new MutationObserver(() => {
          observeSizes();
          onChange();
        })
      : null;
  ancestors.forEach((el) => children?.observe(el, { childList: true }));
  return () => {
    sizes?.disconnect();
    children?.disconnect();
  };
}

/**
 * OME-146 A4: on a phone the app's toasts sit at the top centre, where they
 * covered Back and the Compare runs title. While this page is open on a
 * phone, the toast stack starts just below the first line of the heading
 * row (Back and the title) instead; nothing else about a toast changes,
 * and the default placement returns when the page closes or widens.
 * @param {React.RefObject<HTMLElement>} rowRef  the heading row
 * @returns {number|null} the protected bottom in px, or null (not a phone)
 */
export function useProtectedHeadingBottom(rowRef) {
  const [bottom, setBottom] = useState(null);
  useLayoutEffect(() => {
    if (typeof window === "undefined") return undefined;
    const measure = () => {
      const row = rowRef.current;
      if (!row || !isPhoneToastWidth(window.innerWidth)) {
        setBottom(null);
        return;
      }
      const kids = [...row.children]
        .map((el) => el.getBoundingClientRect())
        .filter((r) => r.width > 0 && r.height > 0);
      if (!kids.length) {
        setBottom(null);
        return;
      }
      // The first line of the wrapping row (Back), and the title even when
      // the row wraps it onto a later line.
      const top = Math.min(...kids.map((r) => r.top));
      const firstLine = kids.filter((r) => r.top < top + 8);
      const title = row
        .querySelector("[data-compare-heading-title], h1")
        ?.getBoundingClientRect();
      const bottoms = firstLine.map((r) => r.bottom);
      if (title && title.height > 0) bottoms.push(title.bottom);
      setBottom(Math.max(0, Math.round(Math.max(...bottoms))));
    };
    // Scroll and layout changes re-measure at most once per frame.
    let frame = 0;
    const schedule = () => {
      if (frame) return;
      frame = window.requestAnimationFrame(() => {
        frame = 0;
        measure();
      });
    };
    measure();
    const t = setTimeout(measure, 300);
    const stopWatching = watchHeadingLayout(rowRef.current, schedule);
    window.addEventListener("resize", measure);
    window.addEventListener("scroll", schedule, true);
    return () => {
      clearTimeout(t);
      if (frame) window.cancelAnimationFrame(frame);
      stopWatching();
      window.removeEventListener("resize", measure);
      window.removeEventListener("scroll", schedule, true);
    };
  }, [rowRef]);
  return bottom;
}

/** Route-scoped override of the phone toast stack's top (A4). */
export function protectedToastStyles(bottom) {
  const top = `max(calc(env(safe-area-inset-top, 0px) + 8px), ${bottom + 8}px)`;
  return {
    "body .fa-toasts-phone": {
      top: `${top} !important`,
      maxHeight: `calc(100dvh - ${bottom + 16}px)`,
      overflowY: "auto",
    },
  };
}

/** Baseline on the compare page: URL → pinned if in runs → first run (C18). */
export function compareBaseline(
  runIds,
  requested,
  pinnedRunId,
  { allowNone = false } = {},
) {
  if (allowNone && requested === "none") return "none";
  if (requested && runIds.includes(requested)) return requested;
  if (pinnedRunId && runIds.includes(pinnedRunId)) return pinnedRunId;
  return runIds[0] ?? null;
}

/**
 * `Link copied: 5 runs · baseline #2B · Matrix · Differ` (RC#46): what the
 * link opens, so the person pasting it knows.
 */
export function copyLinkMessage({ runCount, baselineLabel, tab, filter }) {
  return [
    `Link copied: ${fmtCount(runCount, "run")}`,
    baselineLabel ? `baseline ${baselineLabel}` : null,
    tab ? tab[0].toUpperCase() + tab.slice(1) : null,
    filter || null,
  ]
    .filter(Boolean)
    .join(" · ");
}

const CompareWrapperView = ({ tab }) => {
  const { search } = useLocation();
  const blocked = classifyLegacyCompare(search);
  if (blocked)
    return (
      <CompareBlockedState tab={tab} nativeRunIds={blocked.nativeRunIds} />
    );
  return <NativeCompareView tab={tab} />;
};

/**
 * Compare runs page (PRODUCT-SPEC §3.10.2, §2.1):
 * `/dashboard/develop/:dataset/compare/data|matrix|summary?runs=&baseline=&from=`.
 * Header Back (→ `from`) · `Compare runs` · `{n} runs · {dataset}` ·
 * Iterate · Copy link; the R2 config strip and lineage ribbon; the same
 * Data · Matrix · Summary tabs as the experiment page.
 */
const NativeCompareView = ({ tab }) => {
  const headingRowRef = useRef(null);
  const protectedBottom = useProtectedHeadingBottom(headingRowRef);
  const { dataset } = useParams();
  const navigate = useNavigate();
  const { pathname, search } = useLocation();
  const url = useResultsUrlState();
  const { patch, baseline: requestedBaselineId } = url;
  // Keep the plan stable when a filter, sort or drawer query changes.
  const linkedKey = url.runIds.join(",");
  const { data: datasetRuns, isLoading: datasetRunsLoading } =
    useDatasetRuns(dataset);
  const pinned = datasetRuns?.pinned_run_id ?? null;
  const onSummary = tab === "summary";
  const cand = readR2Params(search).cand;
  const requestedSummaryCandidate = onSummary ? cand : null;
  // 8a: always read the runs (a link without `runs=` opens the
  // agent's latest version vs its previous one).
  const { data: runConfigs, isLoading: runsLoading } = useRunConfigs(dataset);
  const allRuns = useMemo(() => {
    const catalog = new Map(
      (datasetRuns?.results ?? []).map((run) => [run.run_id, run]),
    );
    (runConfigs?.results ?? []).forEach((run) => {
      catalog.set(run.run_id, { ...catalog.get(run.run_id), ...run });
    });
    return [...catalog.values()];
  }, [datasetRuns?.results, runConfigs?.results]);
  const held = Boolean(runsLoading || datasetRunsLoading);
  // The Data grid and open-row drawer can use the run list's comparison
  // groups without waiting for config/lineage enrichment. Still wait for
  // configs before saving a candidate default into the link.
  const tabHeld = tab === "data" ? Boolean(datasetRunsLoading) : held;
  const landing = tab === "data" ? leaderboardLanding(search) : null;
  const linkedIds = useMemo(
    () => (linkedKey ? linkedKey.split(",") : []),
    [linkedKey],
  );
  const matrixEligible = useMemo(
    () => (tab === "matrix" ? matrixBaselineIds(linkedIds, allRuns) : null),
    [tab, linkedIds, allRuns],
  );
  // Row-aligned tabs use the list's plan. Summary can also read the full
  // selection when the link asks for a pair that doesn't line up.
  const plan = useMemo(() => {
    const options = {
      runs: allRuns,
      preferredBaselineId: pinned,
      requestedBaselineId,
      requestedCandidateId: requestedSummaryCandidate,
      allowNone: onSummary,
      allowSharedEvaluations: onSummary,
    };
    const aligned = resolveComparePlan(linkedIds, options);
    // A singleton without a trial plan can win a tie in the shared planner,
    // but Matrix must prefer a readable baseline when there is one.
    if (!matrixEligible?.length || matrixEligible.includes(aligned.baselineId))
      return aligned;
    return resolveComparePlan(linkedIds, {
      ...options,
      preferredBaselineId: matrixEligible[0],
    });
  }, [
    linkedIds,
    allRuns,
    pinned,
    requestedBaselineId,
    requestedSummaryCandidate,
    onSummary,
    matrixEligible,
  ]);
  const {
    baselineId,
    linkedIds: runIds,
    shownIds,
    leftOut: leftIds,
    sharedEvaluations,
  } = plan;
  const missingPlan = runIds.length > 0 && matrixEligible?.length === 0;
  const baseId = baselineId === "none" ? null : baselineId;
  useEffect(() => {
    if (held || runIds.length || !allRuns.length) return;
    const d = defaultCompare(allRuns);
    if (d)
      patch({ runs: d.runIds.join(","), baseline: d.baselineId, cand: d.cand });
  }, [held, runIds.length, allRuns, patch]);
  // Use the analysis default if the link and version pair have no candidate.
  const analysisCandidate = useCandidateRunId(dataset, {
    runIds: shownIds,
    baselineId: baselineId === "none" ? null : baselineId,
    analysisBaselineId: baselineId ?? undefined,
    cand,
    enabled: !tabHeld && !missingPlan,
  });
  // The strip's focused candidate: `cand=` when it is in view, else the
  // drawer's focused run (`run=`), else the page's candidate (R2-SPEC §2.3).
  // 8a: one candidate per page — cand= › latest version › best verdict.
  const theCandidate =
    held || !baseId || missingPlan
      ? null
      : plan.candidateFor({ cand, fallback: analysisCandidate });
  const candidateId = stripCandidate({
    cand: theCandidate,
    focused: new URLSearchParams(search).get("run") ?? theCandidate,
    baselineId,
    runIds: held ? [] : shownIds,
  });
  // "Show only runs with every evaluator" keeps the full set in `narrowed_from=`
  // so the Summary can say the view is narrowed, name what it left out and
  // undo it. A link whose runs are not inside that set is not narrowed.
  const narrowedFrom = useMemo(() => {
    const ids = (new URLSearchParams(search).get("narrowed_from") ?? "")
      .split(",")
      .filter(Boolean);
    const inside = runIds.every((id) => ids.includes(id));
    return inside && ids.length > runIds.length ? ids : null;
  }, [search, runIds]);
  const narrowed = useMemo(() => {
    if (!narrowedFrom) return undefined;
    const names = new Map(allRuns.map((r) => [r.run_id, summaryRunName(r)]));
    return {
      total: narrowedFrom.length,
      dropped: narrowedFrom
        .filter((id) => !runIds.includes(id))
        .map((id) => names.get(id) ?? "an unlisted run"),
    };
  }, [narrowedFrom, allRuns, runIds]);
  // Repair an old link in one replace so Share copies the resolved pair.
  // A `cand=` on the resolved baseline can name a fix loop's subject.
  const repairBaseline =
    requestedBaselineId &&
    requestedBaselineId !== "none" &&
    requestedBaselineId !== baselineId;
  // Absolute Summary links ignore cand without rewriting the original link.
  const repairCandidate =
    baseId && cand !== theCandidate && cand !== baselineId;
  const repairingLink =
    !held &&
    !missingPlan &&
    allRuns.length > 0 &&
    runIds.length > 0 &&
    Boolean(repairBaseline || repairCandidate);
  useEffect(() => {
    if (!repairingLink) return;
    if (repairBaseline) patch({ baseline: baselineId, cand: theCandidate });
    else patch({ cand: theCandidate });
  }, [repairingLink, repairBaseline, baselineId, theCandidate, patch]);
  const tags = useMemo(() => versionTags(allRuns), [allRuns]);
  const colors = useRunColors(shownIds, baseId);
  const byId = useMemo(
    () => new Map(allRuns.map((run) => [run.run_id, run])),
    [allRuns],
  );
  const runsInView = useMemo(
    () => shownIds.map((id) => byId.get(id)).filter(Boolean),
    [byId, shownIds],
  );
  // Put the compared runs first so their picker colors agree with the tabs.
  const baselineChoices = [
    ...runsInView,
    ...leftIds.map((id) => byId.get(id)).filter(Boolean),
  ];
  const lineUp = held
    ? null
    : lineUpLine({
        shownIds,
        leftIds,
        records: allRuns,
        metricDefs: datasetRuns?.metric_defs ?? runConfigs?.metric_defs ?? [],
        baselineId,
        candidateId: theCandidate,
        scope: "page",
      });
  // Step 24: ONE compare summary per (baseline, candidate, evaluators),
  // built here once from runNumbers.compareRuns over the same matrix read as
  // the Data verdict. The verdict and chips use the success scope, and
  // each column uses its own evaluator scope from that same pair.
  const pairBaseline = baseId;
  const matrixQ = useMatrix(
    {
      datasetId: dataset,
      runIds: shownIds,
      baselineId: pairBaseline,
      measure: "pass_at_1",
    },
    {
      enabled:
        !held &&
        !missingPlan &&
        !sharedEvaluations &&
        shownIds.length > 1 &&
        Boolean(pairBaseline),
      mixedRunsExpected: true,
    },
  );
  const { kind } = useDatasetKind(dataset);
  const compareSummary = useMemo(() => {
    if (!matrixQ.data || !pairBaseline || !theCandidate) return null;
    const labels = Object.fromEntries(
      allRuns.filter((r) => r.label).map((r) => [r.run_id, r.label]),
    );
    return buildCompareSummary({
      matrix: matrixQ.data,
      baselineId: pairBaseline,
      candidateId: theCandidate,
      evaluators: evaluatorsOfMatrix(
        matrixQ.data,
        datasetRuns?.metric_defs ?? [],
        [pairBaseline, theCandidate],
      ),
      labels,
      noun: kind === "task_suite" ? "task" : "row",
      candidateEnded: getRunStatus(
        allRuns.find((r) => r.run_id === theCandidate),
      ).terminal,
    });
  }, [matrixQ.data, pairBaseline, theCandidate, allRuns, datasetRuns, kind]);
  const summaryPillLabels = useMemo(
    () =>
      compareSummary
        ? {
            regressed: `Worse: ${compareSummary.scope}`,
            improved: `Better: ${compareSummary.scope}`,
            changed: `Changed: ${compareSummary.scope}`,
          }
        : null,
    [compareSummary],
  );
  const pills = url.pills;
  const compareSummaryValue = useMemo(() => {
    const context = {
      baselineId: pairBaseline,
      candidateId: theCandidate,
      unavailable:
        matrixQ.isError || matrixQ.data
          ? "Pair counts aren’t available"
          : "Loading pair counts…",
      summary: compareSummary,
    };
    if (!compareSummary) return context;
    const rowsPillOn = (pills ?? []).find((p) => p?.type === "rows");
    const activeShow =
      Object.keys(summaryPillLabels).find(
        (k) => summaryPillLabels[k] === rowsPillOn?.label,
      ) ?? null;
    const rowsOf = {
      regressed: compareSummary.rows.worse,
      improved: compareSummary.rows.better,
      changed: compareSummary.rows.changed,
    };
    const showOnly = (ids, label) => {
      const others = (pills ?? []).filter((p) => p?.type !== "rows");
      const next = ids ? [...others, rowsPill(ids, { label })] : others;
      patch({ filters: serializePills(next) || null, show: null });
    };
    const evaluatorPillLabel = (scope, dir) =>
      `${dir === "improved" ? "Better" : "Worse"}: ${compareSummary.pair}, ${scope.label}`;
    const activeEvaluatorMovement = (scope) =>
      ["improved", "regressed"].find(
        (dir) => evaluatorPillLabel(scope, dir) === rowsPillOn?.label,
      );
    return {
      ...context,
      activeShow: activeShow ?? (rowsPillOn ? null : "all"),
      // A chip shows exactly the rows it counts (a rows filter named by
      // its scope); All clears it.
      showRows: (k) => showOnly(rowsOf[k], summaryPillLabels[k]),
      activeEvaluatorMovement,
      showEvaluatorRows: (scope, dir) => {
        if (activeEvaluatorMovement(scope) === dir) showOnly(null);
        else
          showOnly(
            scope.rows[dir === "improved" ? "better" : "worse"],
            evaluatorPillLabel(scope, dir),
          );
      },
    };
  }, [
    compareSummary,
    summaryPillLabels,
    pills,
    patch,
    pairBaseline,
    theCandidate,
    matrixQ.isError,
    matrixQ.data,
  ]);
  // Below 1440 px the Copy link button is its icon (the header keeps one line).
  const wideHeader = useMediaQuery("(min-width:1440px)");
  const phone = useMediaQuery("(max-width:420px)");
  const { role } = useAuthContext();
  const readOnly = !RolePermission.DATASETS[PERMISSIONS.UPDATE][role];
  const { data: datasets } = useDevelopDatasetList();
  const datasetName = useMemo(
    () => (datasets ?? []).find((d) => d.datasetId === dataset)?.name ?? null,
    [datasets, dataset],
  );

  const setRuns = useCallback(
    (ids) => patch({ runs: ids.slice(0, MAX_COMPARE_RUNS).join(",") || null }),
    [patch],
  );

  const removeRun = (id) => {
    const next = runIds.filter((runId) => runId !== id);
    patch({
      runs: next.join(",") || null,
      baseline: requestedBaselineId === id ? null : requestedBaselineId,
      cand: cand === id ? null : cand,
    });
  };
  const back = () =>
    navigate(
      url.from?.startsWith("/dashboard/")
        ? url.from
        : `/dashboard/develop/${dataset}?tab=experiments`,
    );
  // Opened from a leaderboard: the title keeps the way back to it.
  const fromBoard = /^\/dashboard\/develop\/leaderboards(\/|\?|$)/.test(
    url.from ?? "",
  );

  return (
    <Box
      sx={{
        backgroundColor: "background.paper",
        flex: 1,
        display: "flex",
        flexDirection: "column",
        gap: 1,
        minHeight: 0,
      }}
    >
      {protectedBottom != null &&
      !url.row &&
      (tab === "data" || tab === "summary") ? (
        <GlobalStyles styles={protectedToastStyles(protectedBottom)} />
      ) : null}
      <Stack
        ref={headingRowRef}
        data-testid="compare-heading-row"
        direction="row"
        alignItems="center"
        gap={1.5}
        sx={{
          pt: 1.5,
          px: phone ? 2 : 1,
          flexWrap: "wrap",
          rowGap: 1,
          minWidth: 0,
          // A4: Back is a full 44 px target on a phone.
          "@media (max-width: 599.95px)": {
            "& > :first-of-type .MuiButton-root": {
              minHeight: 44,
              minWidth: 44,
            },
          },
        }}
      >
        <BackButton onBack={back} />
        {landing ? (
          <LeaderboardRunHeading
            landing={landing}
            fallbackName={runShortName(byId.get(landing.runId))}
            datasetName={datasetName}
            datasetHref={`/dashboard/develop/${dataset}`}
          />
        ) : (
          <>
            {fromBoard ? <LeaderboardCrumbs from={url.from} /> : null}
            <Typography
              typography="m3"
              fontWeight="fontWeightSemiBold"
              data-compare-heading-title=""
            >
              Compare runs
            </Typography>
            <Typography
              typography="s1"
              color="text.secondary"
              noWrap={!phone}
              sx={
                phone
                  ? { flexBasis: "100%", minWidth: 0, overflowWrap: "anywhere" }
                  : undefined
              }
            >
              {plan.countText}
              {datasetName ? " · " : ""}
              {datasetName ? (
                <Link
                  component={RouterLink}
                  to={`/dashboard/develop/${dataset}`}
                  color="inherit"
                  underline="hover"
                  sx={
                    phone
                      ? {
                          display: "inline-flex",
                          alignItems: "center",
                          maxWidth: "100%",
                          minHeight: 44,
                          overflowWrap: "anywhere",
                        }
                      : undefined
                  }
                >
                  {datasetName}
                </Link>
              ) : null}
            </Typography>
          </>
        )}
        {runIds.length > 1 && !missingPlan && baseId ? (
          <Stack
            role="group"
            aria-label="Baseline and candidate runs"
            direction="row"
            alignItems="center"
            flexWrap="wrap"
            gap={phone ? 1 : 0.75}
            // At 390 px the pair takes its own line, full width, so neither
            // picker is cut off at the screen's edge.
            sx={{
              ml: { xs: 0, sm: 1 },
              minWidth: 0,
              maxWidth: "100%",
              order: { xs: 1, sm: 0 },
              flexBasis: phone ? "100%" : { xs: "100%", sm: "auto" },
              // L-56: keep each picker a full 44 px target on a phone.
              ...(phone && { "& .MuiButton-root": { minHeight: 44 } }),
            }}
          >
            <BaselinePicker
              datasetId={dataset}
              value={baselineId}
              pinnedRunId={pinned}
              runsInView={baselineChoices}
              restrictTo={runIds}
              unpairedRunIds={plan.unpairedIds}
              allowNone={onSummary}
              loading={held}
              onChange={(id) => patch({ baseline: id, cand: null })}
            />
            <CandidateSelect
              runs={runsInView}
              value={theCandidate}
              baselineId={baselineId}
              colors={colors}
              tags={tags}
              onChange={(id) => patch({ cand: id })}
            />
          </Stack>
        ) : null}
        <Box sx={{ flex: 1 }} />
        {isSurfaceShown("exp.results.iterateDock") && (
          <IterateButton
            datasetId={dataset}
            runIds={shownIds}
            baselineId={baseId}
          />
        )}
        <Button
          variant="outlined"
          size="medium"
          aria-label="Share (Copy link)"
          startIcon={
            wideHeader ? <Iconify icon="solar:link-minimalistic-2-linear" width={18} /> : null
          }
          sx={wideHeader ? undefined : { minWidth: 0, px: 1 }}
          onClick={async () => {
            // IT-R1 G2 P6: the link drops the personal back-path (`from`)
            // and keeps proto_stage; the toast says what it opens and
            // shows the URL.
            const link = shareLinkOf(window.location.href);
            const ok = await copyText(link);
            const sp = new URLSearchParams(search);
            const base = (runConfigs?.results ?? []).find(
              (r) => r.run_id === baselineId,
            );
            const summary = [
              shareLinkSummary({
                runCount: runIds.length,
                baselineLabel: base?.label,
                tab,
                show: sp.get("show") ?? null,
                sort: sp.get("sort") ?? null,
                search: sp.get("search") ?? null,
              }),
              sp.get("row") ? "the open row" : null,
            ]
              .filter(Boolean)
              .join(" · ");
            notify(
              ok ? (
                <Box sx={{ minWidth: 0, maxWidth: 340 }}>
                  <Box>{`Link copied · it opens ${summary}`}</Box>
                  {/* IT-R2 G2 P12: the full URL with its host (what the
                      clipboard holds), wrapped, never a relative path. */}
                  {/* IT-R5 G6 S3: one line with an ellipsis (the full
                      URL on hover). */}
                  <Box
                    component="span"
                    data-testid="share-link-url"
                    title={link}
                    sx={{
                      display: "block",
                      typography: "s3",
                      color: "text.secondary",
                      whiteSpace: "nowrap",
                      overflow: "hidden",
                      textOverflow: "ellipsis",
                      maxWidth: "100%",
                    }}
                  >
                    {link}
                  </Box>
                </Box>
              ) : (
                "Couldn't copy the link. Copy it from the address bar."
              ),
              { key: "compare-copy-link", variant: ok ? "success" : "error" },
            );
          }}
        >
          {wideHeader ? (
            "Share"
          ) : (
            <Iconify icon="solar:link-minimalistic-2-linear" width={18} />
          )}
        </Button>
      </Stack>
      <Stack
        direction="row"
        alignItems="center"
        data-testid="what-changed-line"
        sx={{
          minWidth: 0,
          flexWrap: "wrap",
          columnGap: 1,
          rowGap: 0.5,
          ...(phone && {
            px: 2,
            "& [data-testid='config-diff-strip']": {
              px: 0,
              height: "auto",
              flexWrap: "wrap",
              maxWidth: "100%",
              "& button": { minHeight: 44, minWidth: 44 },
            },
          }),
        }}
      >
        <ConfigDiffStrip
          baseline={baselineId === "none" ? null : baselineId}
          candidate={candidateId}
          runs={runConfigs?.results}
          candidates={shownIds}
          onCandidate={onSummary ? undefined : (id) => patch({ cand: id })}
          onBaseline={
            onSummary ? undefined : (id) => patch({ baseline: id, cand: null })
          }
          readOnly={readOnly}
        />
        <LineageRibbon
          compact
          datasetId={dataset}
          runIds={shownIds}
          baselineId={baselineId === "none" ? null : baselineId}
        />
      </Stack>
      <Box
        sx={
          phone
            ? {
                minWidth: 0,
                "& [data-testid='experiment-bar']": { px: 2 },
                "& .MuiTabs-flexContainer": {
                  display: "grid",
                  gridTemplateColumns: "repeat(4, minmax(0, 1fr))",
                },
                "& .MuiTabs-flexContainer .MuiTab-root": {
                  // MUI's icon+label variant also sets its own intrinsic tab size.
                  minWidth: "44px !important",
                  minHeight: "44px !important",
                  maxWidth: "none",
                  boxSizing: "border-box",
                  mx: 0,
                  px: "6px !important",
                },
                "& .MuiTabs-flexContainer .MuiTab-root:not(:last-of-type)": {
                  mr: 0,
                },
                "& .MuiTabs-flexContainer .MuiTab-iconWrapper": {
                  display: "none",
                },
                "& .MuiTabs-scroller": { width: "100%" },
                "& [data-testid='experiment-focused-run']": {
                  flexWrap: "wrap",
                  "& .rp-line": {
                    whiteSpace: "normal",
                    overflowWrap: "anywhere",
                  },
                  "& button": { minHeight: 44 },
                },
              }
            : { display: "contents" }
        }
      >
        <ExperimentBar
          basePath={`/dashboard/develop/${dataset}/compare`}
          focusRun={
            (runConfigs?.results ?? []).find((r) => r.run_id === candidateId) ??
            null
          }
        />
      </Box>
      {lineUp && (
        <Stack
          data-testid="compare-lineup-notice"
          sx={{
            mx: 1,
            p: 1,
            border: 1,
            borderColor: "divider",
            borderRadius: 1,
          }}
          spacing={0.75}
        >
          <Typography typography="s2" color="text.secondary">
            {lineUp.text}
          </Typography>
          <Stack direction="row" flexWrap="wrap" gap={0.75}>
            {leftIds.map((id) => {
              const name = byId.get(id)?.label ?? "run";
              return (
                <Button
                  key={id}
                  size="small"
                  variant="outlined"
                  aria-label={`Remove ${name} from comparison`}
                  onClick={() => removeRun(id)}
                >
                  Remove {name}
                </Button>
              );
            })}
            {lineUp.regroup && (
              <Button
                size="small"
                variant="outlined"
                onClick={() =>
                  patch({ baseline: lineUp.regroup.baselineId, cand: null })
                }
              >
                {`Compare ${new Intl.ListFormat("en").format(lineUp.regroup.labels)} instead`}
              </Button>
            )}
          </Stack>
        </Stack>
      )}
      <CompareSummaryContext.Provider
        value={landing || sharedEvaluations ? null : compareSummaryValue}
      >
        {runIds.length === 0 ? (
          <Stack alignItems="center" spacing={1} sx={{ py: 8 }}>
            <Typography typography="m3">Pick runs to compare</Typography>
            <Typography typography="s1" color="text.secondary">
              Select runs on the Experiments tab, then Compare runs.
            </Typography>
            <Button
              variant="contained"
              onClick={() =>
                navigate(`/dashboard/develop/${dataset}?tab=experiments`)
              }
            >
              Go to experiments
            </Button>
          </Stack>
        ) : (
          <>
            {isSurfaceShown("exp.results.iterateDock") && (
              <IterateResultBanner
                datasetId={dataset}
                runIds={shownIds}
                baselineId={baselineId === "none" ? null : baselineId}
              />
            )}
            {tab === "matrix" ? (
              <MatrixView
                mode="compare"
                datasetId={dataset}
                runIds={shownIds}
                linkedRunIds={runIds}
                baselineId={missingPlan ? null : baseId}
                held={held}
                missingPlan={missingPlan}
              />
            ) : tab === "paths" && !held ? ( // R4-F frozen line
              <PathsView
                datasetId={dataset}
                runIds={shownIds}
                baselineId={baselineId === "none" ? null : baselineId}
              />
            ) : tab === "summary" ? (
              <ExperimentAnalysisView
                datasetId={dataset}
                runIds={shownIds}
                runs={runsInView}
                baselineId={baselineId ?? undefined}
                candidateId={theCandidate ?? null}
                held={held || repairingLink}
                mode="compare"
                metricDefs={datasetRuns?.metric_defs}
                colors={colors}
                onNarrowRuns={(ids) =>
                  patch({
                    runs: ids.join(","),
                    baseline:
                      baselineId === "none" || ids.includes(baselineId)
                        ? baselineId
                        : ids[0],
                    cand: null,
                    narrowed_from: (narrowedFrom ?? runIds).join(","),
                  })
                }
                narrowed={narrowed}
                onShowAllRuns={() =>
                  patch({
                    runs: narrowedFrom.join(","),
                    baseline: baselineId,
                    cand: null,
                    narrowed_from: null,
                  })
                }
                onCompareFewer={() =>
                  navigate(
                    `${pathname.replace(/\/summary\/?$/, "/data")}${search}`,
                  )
                }
              />
            ) : tabHeld ? (
              <Typography role="status" sx={{ p: 2 }}>
                Loading the runs…
              </Typography>
            ) : (
              <RunResultsView
                datasetId={dataset}
                runIds={shownIds}
                baselineId={baselineId === "none" ? shownIds[0] : baselineId}
                mode="compare"
                boardRun={Boolean(landing)}
                onBaselineChange={(id) => patch({ baseline: id })}
                onRemoveRun={removeRun}
                onAddRuns={(ids) => setRuns([...runIds, ...ids])}
              />
            )}
          </>
        )}
      </CompareSummaryContext.Provider>
      {isSurfaceShown("exp.results.iterateDock") && (
        <IterateDock
          datasetId={dataset}
          runIds={shownIds}
          baselineId={baseId}
        />
      )}
      <RunActionConfirmHost />
    </Box>
  );
};

CompareWrapperView.propTypes = {
  tab: PropTypes.oneOf(["data", "matrix", "paths", "summary"]).isRequired, // R4-F frozen line
};
NativeCompareView.propTypes = CompareWrapperView.propTypes;

export default CompareWrapperView;
