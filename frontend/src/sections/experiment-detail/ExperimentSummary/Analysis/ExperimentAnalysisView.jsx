import React, { useId, useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Link,
  useLocation,
  useParams,
  useSearchParams,
} from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  Link as MuiLink,
  MenuItem,
  Skeleton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TextField,
  Typography,
  useMediaQuery,
} from "@mui/material";
import CustomTooltip from "src/components/tooltip";
import Iconify from "src/components/iconify";
import DeltaBadge from "src/sections/common/Metrics/DeltaBadge";
import { useRunAnalysis } from "src/api/develop/analysis";
import { isIncompleteEvidenceCode } from "src/api/develop/analysisEvidence";
import { useExperimentStats } from "src/api/develop/experiment-stats";
import ChooseWinnerDrawer from "src/sections/experiment-detail/ExperimentSummary/ChooseWinnerDrawer";
import RunInCIPanel from "../RunInCIPanel";
import { OpsCard } from "./OpsAgentCards";
import {
  HIDE_EMPTY_LABEL,
  hidesEmpty,
  withHideEmpty,
} from "src/sections/common/filters/hideEmpty";
import { useHideFab } from "src/sections/common/ux/useFabGutter";
import { SKELETON_FILL_SX } from "src/sections/common/ux/skeletonFill";
import DsErrorState from "src/components/error-state";
import EmptyContent from "src/components/empty-content";
import { readSummaryRefusal } from "./summaryRefusal";
import { LINK_SX, LOW_SAMPLE_SX, METRIC_COLS, TABLE_SX } from "./summaryStyles";
import { useRunColors } from "src/sections/common/Runs/runColors";
import { resultsGridHref } from "src/sections/common/Analysis/analysisLinks";
import {
  resolveSavedRanking,
  summaryEvaluationName,
  summaryRunName,
} from "./summaryNames";
import {
  metricUnit,
  summaryFormatter,
  withDeclaredType,
} from "./summaryFormat";
import { LOW_SAMPLE_N } from "src/sections/common/Metrics/metricFormat";
import {
  pairSignificanceText,
  useCompareSummary,
} from "src/sections/experiment-detail/compareSummary";

const LOADING_EVALS = "Loading the evaluations to rank…";
const HIDE_EMPTY_NOTE = `The ${HIDE_EMPTY_LABEL} switch applies only to the Data tab. It is not applied here.`;
const isOff = (availability) => availability?.state !== "available";
const fmtPercent = (value) =>
  value == null ? "—" : `${(value * 100).toFixed(1)}%`;

// Cards use the product's 16 px padding, 24 px gaps, 6 px radius and 40 px rows.
const CARD_SX = {
  border: 1,
  borderColor: "divider",
  borderRadius: "6px",
  p: 2,
  bgcolor: "background.paper",
};
const SKELETON_SX = SKELETON_FILL_SX;
const NUMBER_SX = { fontVariantNumeric: "tabular-nums" };

const WRAP_RUN_NAME = {
  minWidth: 0,
  whiteSpace: "normal",
  overflowWrap: "anywhere",
};
const SELECT_OPTION = { ...WRAP_RUN_NAME, minHeight: 44 };
const WRAPPING_SELECT_DISPLAY = {
  ...WRAP_RUN_NAME,
  boxSizing: "border-box",
  minHeight: "44px",
  height: "auto",
  display: "flex",
  alignItems: "center",
  paddingRight: "32px",
  overflow: "visible",
  textOverflow: "clip",
};

function WrappedRunName({ name }) {
  const suffix = /\s+(\(#[^)]+\))$/.exec(name);
  return (
    <Box component="span" sx={WRAP_RUN_NAME}>
      {suffix ? (
        <>
          {name.slice(0, suffix.index)}{" "}
          <Box component="span" sx={{ whiteSpace: "nowrap" }}>
            {suffix[1]}
          </Box>
        </>
      ) : (
        name
      )}
    </Box>
  );
}
WrappedRunName.propTypes = { name: PropTypes.string.isRequired };

// Keep the native 32px control except on phone Compare, where the selected
// value and options need to wrap rather than clip at the arrow.
function SummarySelect({
  id,
  label,
  ariaLabel,
  value,
  onChange,
  fullWidth = false,
  wrapping = false,
  adornment = null,
  children,
}) {
  const options = wrapping ? React.Children.toArray(children) : null;
  return (
    <Stack
      spacing={0.5}
      sx={wrapping ? { width: "100%", minWidth: 0 } : undefined}
    >
      <Typography
        component="label"
        htmlFor={id}
        variant="caption"
        color="text.secondary"
      >
        {label}
      </Typography>
      <Stack
        direction="row"
        spacing={1}
        alignItems="center"
        sx={wrapping ? { minWidth: 0 } : undefined}
      >
        {adornment}
        <TextField
          select
          id={id}
          size="small"
          fullWidth={fullWidth}
          value={value}
          onChange={(event) => onChange(event.target.value)}
          SelectProps={
            wrapping
              ? {
                  displayEmpty: true,
                  SelectDisplayProps: { style: WRAPPING_SELECT_DISPLAY },
                  renderValue: (picked) => {
                    const option = options.find(
                      (child) => child.props.value === picked,
                    );
                    return option ? (
                      <WrappedRunName name={option.props.children} />
                    ) : (
                      "\u00a0"
                    );
                  },
                  MenuProps: {
                    marginThreshold: 16,
                    PaperProps: {
                      sx: {
                        maxWidth: "calc(100vw - 32px)",
                        maxHeight: "calc(100dvh - 32px)",
                      },
                    },
                  },
                }
              : { native: true }
          }
          inputProps={{ "aria-label": ariaLabel }}
          sx={
            wrapping
              ? {
                  minWidth: 0,
                  "& .MuiSelect-select": { py: 1 },
                }
              : {
                  minWidth: fullWidth ? 0 : 240,
                  "& .MuiInputBase-root": { height: 32 },
                }
          }
        >
          {wrapping
            ? options.map((child) => (
                <MenuItem
                  key={child.props.value}
                  value={child.props.value}
                  sx={SELECT_OPTION}
                >
                  <WrappedRunName name={child.props.children} />
                </MenuItem>
              ))
            : children}
        </TextField>
      </Stack>
    </Stack>
  );
}
SummarySelect.propTypes = {
  id: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  ariaLabel: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
  fullWidth: PropTypes.bool,
  wrapping: PropTypes.bool,
  adornment: PropTypes.node,
  children: PropTypes.node,
};

// The run's colour dot: the same colour the page header chips give the run.
function RunDot({ runId, colors }) {
  return (
    <Box
      component="span"
      aria-hidden
      data-testid={`run-dot-${runId}`}
      style={{ backgroundColor: colors?.[runId]?.solid }}
      sx={{
        width: 8,
        height: 8,
        borderRadius: "50%",
        flexShrink: 0,
        display: "inline-block",
      }}
    />
  );
}
RunDot.propTypes = {
  runId: PropTypes.string.isRequired,
  colors: PropTypes.object,
};

// After "Show only runs with every evaluator" the mixed-evaluator banner is
// gone, so this line stays: how many runs are in view, which ones are left out
// (listed when there are three or fewer, else on hover) and the way back.
const LISTED_DROPPED_MAX = 3;
function NarrowedLine({ shown, total, dropped, onShowAll }) {
  const listed = dropped.length > 0 && dropped.length <= LISTED_DROPPED_MAX;
  return (
    <Stack
      data-testid="narrowed-line"
      direction="row"
      alignItems="center"
      flexWrap="wrap"
      useFlexGap
      columnGap={1}
      rowGap={0.5}
    >
      <Typography variant="body2" color="text.secondary">
        {`Showing ${shown} of ${total} runs, the ones with every evaluator.`}
        {listed && ` Left out: ${dropped.join(", ")}.`}
        {dropped.length > LISTED_DROPPED_MAX && (
          <Box
            component="span"
            title={dropped.join(", ")}
            sx={{ ml: 0.5, textDecoration: "underline dotted", cursor: "help" }}
          >
            {`${dropped.length} runs left out.`}
          </Box>
        )}
      </Typography>
      {onShowAll && (
        <Button size="small" variant="outlined" onClick={onShowAll}>
          Show all runs
        </Button>
      )}
    </Stack>
  );
}
NarrowedLine.propTypes = {
  shown: PropTypes.number.isRequired,
  total: PropTypes.number.isRequired,
  dropped: PropTypes.arrayOf(PropTypes.string),
  onShowAll: PropTypes.func,
};

// The page's one line of notes: how many examples are in view and how the
// averages are taken, the page's other notes (runs in progress, evaluations
// not every run scored, a low sample) with their action, the rest behind a
// button, and the narrowed state (when there is one) inside the same line.
// Light and dark draw it from the same theme tokens.
function SummaryInfoLine({
  analysis,
  narrowed,
  onShowAllRuns,
  notes = [],
  action = null,
}) {
  const [open, setOpen] = useState(false);
  const detailsId = useId();
  const versionNote = pageVersionNote(analysis);
  return (
    <Box
      data-testid="summary-info-line"
      sx={{
        display: "flex",
        gap: 1,
        alignItems: "flex-start",
        px: 1.5,
        py: 1,
        border: 1,
        borderColor: "divider",
        borderRadius: "6px",
        bgcolor: "action.hover",
        color: "text.secondary",
      }}
    >
      <Iconify
        icon="solar:info-circle-linear"
        width={16}
        sx={{ mt: "2px", flexShrink: 0 }}
      />
      <Stack spacing={0.5} sx={{ minWidth: 0, flex: 1 }}>
        <Typography variant="body2" color="text.secondary">
          {`Showing ${analysis.examples_in_view} of ${analysis.examples_total} examples. Averages use scored trials only. `}
          {notes.map((note) => (
            <React.Fragment key={note.key}>
              <Box component="span" data-testid={note.testId} sx={note.sx}>
                {note.text}
              </Box>{" "}
            </React.Fragment>
          ))}
          {action ? (
            <>
              {action}
              {" · "}
            </>
          ) : null}
          <MuiLink
            component="button"
            type="button"
            variant="body2"
            underline="hover"
            aria-expanded={open}
            aria-controls={detailsId}
            onClick={() => setOpen((value) => !value)}
            sx={{ ...LINK_SX, verticalAlign: "baseline" }}
          >
            More about these numbers
          </MuiLink>
        </Typography>
        {open && (
          <Typography
            id={detailsId}
            variant="body2"
            color="text.secondary"
            data-testid="summary-info-details"
          >
            {`Missing, errored and unscored trials are left out, not counted as zero.${versionNote ? ` ${versionNote}` : ""}`}
          </Typography>
        )}
        {narrowed && narrowed.total > analysis.runs.length && (
          <NarrowedLine
            shown={analysis.runs.length}
            total={narrowed.total}
            dropped={narrowed.dropped ?? []}
            onShowAll={onShowAllRuns}
          />
        )}
      </Stack>
    </Box>
  );
}
SummaryInfoLine.propTypes = {
  analysis: PropTypes.object.isRequired,
  narrowed: PropTypes.shape({
    total: PropTypes.number.isRequired,
    dropped: PropTypes.arrayOf(PropTypes.string),
  }),
  onShowAllRuns: PropTypes.func,
  notes: PropTypes.arrayOf(
    PropTypes.shape({
      key: PropTypes.string.isRequired,
      text: PropTypes.string.isRequired,
      testId: PropTypes.string,
      sx: PropTypes.object,
    }),
  ),
  action: PropTypes.node,
};

function readFilters(raw) {
  if (!raw) return { filters: [], error: null };
  try {
    const filters = JSON.parse(raw);
    if (!Array.isArray(filters)) throw new Error("Expected an array");
    return { filters, error: null };
  } catch {
    return {
      filters: [],
      error:
        "The filters in this link could not be read, so no results are shown. Fix or remove the filters in the link.",
    };
  }
}

// The shared API client rejects with the HTTP status as `statusCode` and,
// when no response arrived, the network failure as `transportCode`; it does
// not keep `response`. A malformed answer is a plain Error with neither.
// A 503 is either "this comparison is too large to read" (the server says the
// work bound was exceeded) or an outage the person can simply retry.
const TOO_LARGE = /work bound|exceed|oversized|too large|narrow the run set/i;
function failureView(error, expectedColumnId) {
  const status = error?.statusCode ?? error?.response?.status;
  if (status === 404)
    return {
      title: "Runs unavailable",
      body: "This dataset or one of the selected runs is unavailable in this workspace.",
    };
  if (status === 403)
    return {
      title: "No access",
      body: "You do not have access to this analysis.",
    };
  if (status === 409)
    return {
      title: "These runs can't be compared",
      body: "The recorded results for these runs are incomplete or cannot be compared.",
    };
  if (status === 503) {
    const text = `${error?.message ?? ""} ${error?.detail ?? ""}`;
    if (TOO_LARGE.test(text))
      return {
        title: "Too large to compare",
        body: "These runs have more results than the Summary can read at once. Compare fewer runs, or narrow the examples.",
        tooLarge: true,
      };
    return {
      title: "Temporarily unavailable",
      body: "The analysis could not be read just now. Retry in a moment.",
    };
  }
  if (status === 400 && expectedColumnId)
    return {
      title: "Selection not supported",
      body: "The expected column or analysis selection is not supported for these runs. Choose another column or None, or check the link.",
    };
  if (status === 400)
    return {
      title: "Link not supported",
      body: "The baseline, candidate, metric or filters in this link are not supported. Check the link.",
    };
  if (status == null && error?.transportCode)
    return {
      title: "Can't reach the analysis",
      body: "The analysis could not be reached. Check your connection, then retry.",
    };
  return {
    title: "Couldn't load the summary",
    body: "The analysis could not be loaded.",
  };
}

// The analysis read words a missing paired difference in its own internal
// terms. Show the same fact in plain words, relative to the baseline; an
// unknown reason falls back by its state.
const PAIR_REASONS = new Map([
  [
    "Runs use different immutable dataset versions.",
    "Uses a different dataset version than the baseline.",
  ],
  [
    "Runs do not share the exact example/trial plan.",
    "Uses a different set of examples or trials than the baseline.",
  ],
  [
    "The evaluator is not pinned in both runs.",
    "This evaluator did not score both this run and the baseline.",
  ],
  [
    "Evaluator version or configuration snapshots differ.",
    "Uses a different evaluator version or settings than the baseline.",
  ],
]);
function pairReason(availability) {
  if (!isOff(availability)) return null;
  return (
    PAIR_REASONS.get(availability.reason) ??
    (availability.state === "incompatible"
      ? "Cannot be compared with the baseline on this evaluator."
      : "No trial was scored in both this run and the baseline.")
  );
}

// Runs may score different evaluations. The analysis compares only the ones
// every selected run scores and names the rest with the runs that lack them.
// `short` (a phone): run numbers instead of full names and no lead-in, so the
// note and its action fit two lines.
function sharedEvalsNote(analysis, short = false) {
  const left = analysis.unshared_evaluators ?? [];
  if (left.length === 0) return null;
  const count = analysis.metrics.length;
  const missing = left.map(({ name, missing_run_ids: ids }) => {
    const names = ids.map((id) => {
      const found = analysis.runs.find((item) => item.run_id === id);
      if (!found) return "an unlisted run";
      return short ? found.label : summaryRunName(found);
    });
    return `${summaryEvaluationName({ name })} is missing on ${names.join(", ")}`;
  });
  const shared = `${count} shared ${count === 1 ? "evaluation" : "evaluations"}`;
  return `${short ? "" : "Compared on "}${shared}; ${missing.join("; ")}.`;
}

// The runs that scored every evaluation, in the order they are compared.
function runsWithEveryEvaluator(analysis) {
  const lacking = new Set(
    (analysis.unshared_evaluators ?? []).flatMap(
      (item) => item.missing_run_ids,
    ),
  );
  return analysis.runs
    .map((item) => item.run_id)
    .filter((id) => !lacking.has(id));
}

// Whether a metric's runs were scored with the same evaluator version, in
// words instead of version ids. "same" and "single" need no card note: the
// page says it once.
function versionState(metric) {
  const versions = metric.per_run.map((item) => item.evaluator_version_id);
  const recorded = versions.filter(Boolean);
  if (recorded.length === 0) return "none";
  if (new Set(recorded).size > 1) return "different";
  if (recorded.length < versions.length) return "partial";
  return versions.length > 1 ? "same" : "single";
}
const VERSION_NOTES = {
  none: "The evaluator version was not recorded.",
  different:
    "Runs were scored with different evaluator versions, so part of a difference can come from the evaluator.",
  partial: "Some runs have no recorded evaluator version.",
};

// The page's one line about evaluator versions, or null when the cards
// carry their own notes.
function pageVersionNote(analysis) {
  const states = analysis.metrics.map(versionState);
  if (states.length === 0) return null;
  if (states.every((state) => state === "none")) return VERSION_NOTES.none;
  if (
    states.every((state) => state === "same" || state === "single") &&
    states.includes("same")
  )
    return "All runs were scored with the same evaluator version.";
  return null;
}

// What a card says about its evaluator versions: only what differs from the
// page's line.
function metricCaption(metric, analysis) {
  if (pageVersionNote(analysis)) return null;
  return VERSION_NOTES[versionState(metric)] ?? null;
}

// A run's status is said only when it is not the ordinary one.
const showStatus = (run) => Boolean(run.status) && run.status !== "completed";

// One caption per card, in place of a line under every difference.
function comparedCaption(metric, analysis) {
  const sizes = [
    ...new Set(
      metric.vs_baseline.filter((pair) => pair.delta !== null).map((p) => p.n),
    ),
  ];
  if (sizes.length !== 1) return null;
  const trials = sizes[0];
  return {
    text: `n = ${analysis.examples_in_view} · ${trials} ${trials === 1 ? "trial" : "trials"} compared`,
    low: trials < LOW_SAMPLE_N,
  };
}

// Say it once only when every reported comparison has a small sample.
function pageIsLowSample(analysis) {
  const sizes = analysis.metrics.flatMap((metric) =>
    metric.vs_baseline
      .filter((pair) => pair.delta !== null)
      .map((pair) => pair.n),
  );
  return (
    sizes.length > 0 &&
    sizes.every((n) => Number.isFinite(n) && n < LOW_SAMPLE_N)
  );
}

// The cells of one run in one evaluation card: mean, trials and the difference
// from the baseline. The table and the phone cards show the same content.
export function runCells(metric, run, analysis, pageBaselineId = null) {
  const value = metric.per_run.find((item) => item.run_id === run.run_id);
  const pair = metric.vs_baseline.find((item) => item.run_id === run.run_id);
  const format = summaryFormatter(metric);
  const baseline = metric.per_run.find(
    (item) => item.run_id === analysis.baseline_run_id,
  );
  const mean =
    value.value === null ? (
      <>
        Unavailable
        <Typography variant="caption" display="block">
          No scored trials.
        </Typography>
      </>
    ) : (
      format.value(value.value)
    );
  const trials = (
    <>
      <span style={{ whiteSpace: "nowrap" }}>
        {value.n} / {value.expected_n}
      </span>
      {value.missing_n > 0 && (
        <Typography variant="caption" color="text.secondary" display="block">
          {value.missing_n} not recorded
        </Typography>
      )}
    </>
  );
  let delta;
  if (!pair) {
    // Step 24: the anchor row always says `Baseline` (also when no other
    // run lines up with it); any other row with no pair shows `—` and says
    // why on hover.
    const anchor =
      analysis.baseline_run_id ??
      (pageBaselineId && pageBaselineId !== "none" ? pageBaselineId : null);
    delta =
      anchor === run.run_id ? (
        "Baseline"
      ) : (
        <CustomTooltip
          show
          size="small"
          title={
            anchor
              ? "Not compared: this run has no result to line up with the baseline here."
              : "Not compared: no baseline is picked, so differences are not shown."
          }
        >
          <span tabIndex={0} data-testid="summary-delta-none">
            —
          </span>
        </CustomTooltip>
      );
  } else if (pair.delta === null) {
    delta = (
      <>
        Unavailable
        <Typography variant="caption" display="block">
          {pairReason(pair.availability)}
        </Typography>
      </>
    );
  } else {
    delta = (
      <DeltaBadge
        def={format.def}
        delta={pair.delta}
        text={format.delta(pair.delta, baseline?.value)}
        ci95={pair.ci95 ?? undefined}
        significant={pair.significant ?? undefined}
        n={pair.n}
        showN={false}
        vsLabel={analysis.baseline_label}
        typography="s1"
      />
    );
  }
  return { mean, trials, delta };
}

/** Summary read surface. Unsupported components are not imported or mounted. */
export default function ExperimentAnalysisView({
  datasetId,
  runIds = [],
  runs = [],
  experimentRuns,
  snapshotDatasetId = null,
  baselineId,
  mode = "compare",
  expectedColumnId = "",
  experimentRunCount,
  onCompareFewer,
  onNarrowRuns,
  narrowed,
  onShowAllRuns,
  metricDefs,
  candidateId: pageCandidateId,
  colors: pageColors,
  held = false,
  hostPicksRuns = false,
  children,
}) {
  const location = useLocation();
  // Step 24: the compare page's one summary (null on other pages).
  const pageCompare = useCompareSummary();
  const phone = useMediaQuery("(max-width:767.95px)");
  const tabletCompare =
    useMediaQuery("(max-width:900px)") && mode === "compare";
  const phoneCompare = useMediaQuery("(max-width:420px)") && mode === "compare";
  // The round button would sit over the evaluation cards on a phone.
  useHideFab(phone);
  const { experimentId } = useParams();
  const [params, setParams] = useSearchParams();
  const parsed = readFilters(params.get("filters"));
  // The Data tab's Hide rows switch is applied on the page, and the analysis
  // endpoint refuses its expression, so the Summary reads without it.
  const hidingEmpty = hidesEmpty(parsed.filters);
  // A host can resolve the pair without owning the controls: Compare's
  // Summary selectors write the URL, and the page aligns the selected runs.
  const hostResolvesPair = hostPicksRuns || pageCandidateId !== undefined;
  const selectedBaselineId =
    mode === "experiment" || hostResolvesPair
      ? baselineId
      : params.get("baseline") ?? baselineId;
  const effectiveBaselineId = runIds.length < 2 ? "none" : selectedBaselineId;
  // The experiment host validates the baseline against its history group.
  // Do not reintroduce a URL baseline/candidate from a different immutable plan.
  const requestedCandidate = params.get("cand");
  const candidateId =
    effectiveBaselineId === "none"
      ? undefined
      : hostResolvesPair
        ? pageCandidateId ?? undefined
        : mode === "experiment" && !runIds.includes(requestedCandidate)
          ? undefined
          : requestedCandidate || undefined;
  const query = useRunAnalysis(datasetId, {
    runIds,
    baselineId: effectiveBaselineId,
    expectedColumnId,
    filters: withHideEmpty(parsed.filters, false),
    groupBy: params.get("group_by") || undefined,
    bmetric: params.get("bmetric") || undefined,
    cand: candidateId,
    wmetric: params.get("wmetric") || undefined,
    include: "root_causes",
    enabled: !held && !parsed.error,
    errorHandled: true,
  });
  const read = held || query.isError ? null : query.data;
  const ownColors = useRunColors(
    read ? read.runs.map((r) => r.run_id) : runIds,
    read?.baseline_run_id ?? null,
  );
  const colors = pageColors ?? ownColors;
  const catalogRuns = useMemo(
    () => (experimentRuns?.length ? experimentRuns : runs) ?? [],
    [experimentRuns, runs],
  );
  const catalogById = useMemo(
    () =>
      Object.fromEntries(
        catalogRuns.filter((r) => r?.run_id).map((r) => [r.run_id, r]),
      ),
    [catalogRuns],
  );
  // Keep the header, evaluation rows, and Ops cards in the same run order,
  // enriching analysis runs with recorded_target and native_variant_id from
  // the catalog so prompt names and Choose winner ID matching agree.
  const analysis = useMemo(() => {
    if (!read) return read;
    const enriched = read.runs.map((run) => {
      const cat = catalogById[run.run_id];
      if (!cat) return run;
      return {
        ...run,
        ...(run.recorded_target == null && cat.recorded_target != null
          ? { recorded_target: cat.recorded_target }
          : null),
        ...(run.target == null && cat.target != null
          ? { target: cat.target }
          : null),
        ...(run.target_type == null && cat.target_type != null
          ? { target_type: cat.target_type }
          : null),
        ...(run.config == null && cat.config != null
          ? { config: cat.config }
          : null),
        ...(run.native_variant_id == null && cat.native_variant_id != null
          ? { native_variant_id: cat.native_variant_id }
          : null),
      };
    });
    const ordered = pageColors
      ? [...enriched].sort(
          (a, b) =>
            (pageColors[a.run_id]?.index ?? Infinity) -
            (pageColors[b.run_id]?.index ?? Infinity),
        )
      : enriched;
    return { ...read, runs: ordered };
  }, [read, catalogById, pageColors]);
  const compareConfidence =
    mode === "compare" && pageCompare
      ? pairSignificanceText({
          summary: pageCompare?.summary,
          runCount: runIds.length,
          baselineId: pageCompare.baselineId,
        })
      : null;
  // This is the page pair's overall success, not an interval for each
  // evaluation or for the Summary's filtered trials.
  const confidenceNote =
    compareConfidence &&
    pageCompare?.summary?.range &&
    !pageCompare.summary.compare?.partial
      ? `Overall success · ${compareConfidence}`
      : compareConfidence;
  const setSelection = (key, value) =>
    setParams((previous) => {
      const next = new URLSearchParams(previous);
      next.set(key, value);
      if (key === "baseline") next.delete("cand");
      return next;
    });
  // Both accepted hosts use .../summary and .../data. Never use classic /data
  // for new Results example IDs or filtered drilldowns.
  // The Data tab, filtered to the rows one failure group counts.
  const failingRowsHref = (group) =>
    resultsGridHref({
      mode,
      datasetId,
      experimentId,
      runIds,
      baselineId: analysis?.baseline_run_id,
      pills: [{ type: "fails", metric: group.metric, run: group.run_id }],
    });
  const gridHref = `${location.pathname.replace(/\/summary\/?$/, "/data")}${location.search}`;
  // Experiment pages rank their own runs with the existing Choose winner
  // drawer; Compare keeps its disabled action. No control links to this page.
  const [winnerOpen, setWinnerOpen] = useState(false);
  const selectId = useId();
  const winnerReasonId = useId();
  const winnerErrorId = useId();
  const winnerDoor = mode === "experiment" && Boolean(experimentId);
  const canRank = winnerDoor && runIds.length >= 2;
  const stats = useExperimentStats(experimentId, { enabled: canRank });
  const statsData = canRank ? stats.data : undefined;
  const evalsList = statsData?.column_config || statsData?.columnConfig || [];
  // A disabled Choose winner always says why: too few runs, the evaluations
  // still loading, or (below) the load error with its Retry.
  let winnerReason = null;
  if (winnerDoor && !canRank) {
    // The Summary ranks one Run history group; the experiment can hold more
    // runs in other groups (the header counts them all).
    winnerReason =
      runIds.length === 1
        ? experimentRunCount > 1
          ? "Choose winner ranks two or more runs with the same examples, trials and evaluators. This Run history group has one run."
          : "Choose winner ranks two or more runs. This experiment has one run."
        : "Choose winner ranks two or more runs.";
  } else if (canRank && !statsData && !stats.isError) {
    winnerReason = stats.isPending
      ? LOADING_EVALS
      : "The evaluations for Choose winner are unavailable.";
  }
  const winnerErrorShown = canRank && stats.isError;
  const winnerDescribedBy = winnerReason
    ? winnerReasonId
    : winnerErrorShown
      ? winnerErrorId
      : undefined;
  const ranking = resolveSavedRanking(statsData, analysis?.runs, catalogRuns, {
    snapshotDatasetId,
  });
  const winners = ranking
    .filter((row) => row.rank === 1)
    .map((row) => row.displayName);
  // Runs (summaryRunName) and evaluations go by the names the Data tab
  // shows, never by an id.
  const metricName = (key) =>
    summaryEvaluationName(
      analysis?.metrics.find((metric) => metric.key === key),
    );
  // A group with no failed trial is not a failure: it is not listed.
  const failedGroups = (analysis?.observed_failures?.groups ?? []).filter(
    (group) => group.failed_trials > 0,
  );

  return (
    <Stack
      spacing={3}
      sx={{ p: { xs: 2, md: 3 }, pb: { xs: 12, md: 3 }, minWidth: 0 }}
    >
      <Typography variant="h5" component="h1">
        Summary
      </Typography>
      {children}
      {hidingEmpty && (
        <Typography
          variant="body2"
          color="text.secondary"
          data-testid="summary-hide-empty-note"
        >
          {HIDE_EMPTY_NOTE}
        </Typography>
      )}
      {winnerDoor && (
        <Stack
          direction="row"
          spacing={1}
          flexWrap="wrap"
          alignItems="center"
          useFlexGap
        >
          {winnerDoor && analysis && !parsed.error && (
            <RunInCIPanel
              key={`${experimentId}:${runIds.join(",")}`}
              experimentId={experimentId}
              runs={analysis.runs}
              baselineId={analysis.baseline_run_id}
            />
          )}
          {winnerDoor && (
            <Button
              variant="contained"
              disabled={!statsData}
              aria-describedby={winnerDescribedBy}
              onClick={() => setWinnerOpen(true)}
            >
              Choose winner
            </Button>
          )}
          {winnerReason && (
            <Typography
              id={winnerReasonId}
              variant="body2"
              color="text.secondary"
            >
              {winnerReason}
            </Typography>
          )}
        </Stack>
      )}
      {winnerErrorShown && (
        <Alert
          id={winnerErrorId}
          severity="error"
          action={
            <Button color="inherit" onClick={() => stats.refetch()}>
              Retry
            </Button>
          }
        >
          The evaluations for Choose winner could not be loaded. Retry to rank
          the runs.
        </Alert>
      )}
      {ranking.length > 0 && (
        <Box component="section" aria-label="Saved ranking">
          <Typography variant="h6" component="h2">
            Saved ranking
          </Typography>
          {winners.length > 0 && (
            <Typography>{`${winners.length > 1 ? "Winners" : "Winner"}: ${winners.join(", ")}`}</Typography>
          )}
          <Typography variant="body2">
            Ranked by the weights last saved in Choose winner.
          </Typography>
          <TableContainer>
            <Table size="small" aria-label="Ranks by saved weights">
              <TableHead>
                <TableRow>
                  <TableCell>Rank</TableCell>
                  <TableCell>Run</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {ranking.map((row) => (
                  <TableRow key={row.key}>
                    <TableCell>{row.rank}</TableCell>
                    <TableCell>{row.displayName}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
        </Box>
      )}
      {winnerOpen && (
        <ChooseWinnerDrawer
          open
          experimentId={experimentId}
          evalsList={evalsList}
          onClose={() => setWinnerOpen(false)}
        />
      )}
      {parsed.error && <Alert severity="error">{parsed.error}</Alert>}
      {!parsed.error && runIds.length === 0 && (
        <Alert severity="info">This experiment has no runs to summarize.</Alert>
      )}
      {!parsed.error && runIds.length > 0 && (held || query.isLoading) && (
        <Stack
          spacing={3}
          role="status"
          aria-label="Loading the summary"
          aria-busy="true"
        >
          <Typography variant="body2" color="text.secondary">
            Loading the summary…
          </Typography>
          {!hostPicksRuns && (
            <Stack
              data-testid="pickers-skeleton"
              direction={{ xs: "column", sm: "row" }}
              spacing={2}
            >
              {["Baseline", "Candidate"].map((label) => (
                <Stack key={label} spacing={0.5}>
                  <Typography variant="caption" color="text.secondary">
                    {label}
                  </Typography>
                  <Skeleton
                    variant="rounded"
                    width={240}
                    height={32}
                    sx={SKELETON_SX}
                  />
                </Stack>
              ))}
            </Stack>
          )}
          <Box
            data-testid="runs-skeleton"
            sx={{
              ...CARD_SX,
              display: "flex",
              flexWrap: "wrap",
              gap: 1.5,
              alignItems: "center",
            }}
          >
            {runIds.map((id) => (
              <Skeleton
                key={id}
                variant="rounded"
                width={148}
                height={24}
                sx={SKELETON_SX}
              />
            ))}
          </Box>
          {[0, 1].map((index) => (
            <Box key={index} data-testid="metric-skeleton" sx={CARD_SX}>
              <Skeleton
                data-testid="metric-skeleton-header"
                variant="text"
                width={160}
                height={24}
                sx={SKELETON_SX}
              />
              <Skeleton
                variant="text"
                width="45%"
                height={16}
                sx={SKELETON_SX}
              />
              <Stack sx={{ mt: 2 }}>
                {runIds.map((id) => (
                  <Stack
                    key={id}
                    data-testid="metric-skeleton-row"
                    direction="row"
                    alignItems="center"
                    spacing={2}
                    sx={{ height: 40, borderTop: 1, borderColor: "divider" }}
                  >
                    <Skeleton
                      variant="circular"
                      width={8}
                      height={8}
                      sx={SKELETON_SX}
                    />
                    <Skeleton
                      variant="text"
                      height={16}
                      sx={{ ...SKELETON_SX, width: 220, maxWidth: "50%" }}
                    />
                    <Box sx={{ flex: 1 }} />
                    <Skeleton
                      variant="text"
                      width={48}
                      height={16}
                      sx={SKELETON_SX}
                    />
                    <Skeleton
                      variant="text"
                      width={48}
                      height={16}
                      sx={{
                        ...SKELETON_SX,
                        display: { xs: "none", md: "block" },
                      }}
                    />
                  </Stack>
                ))}
              </Stack>
            </Box>
          ))}
        </Stack>
      )}
      {!held &&
        query.isError &&
        (() => {
          const failure = failureView(query.error, expectedColumnId);
          const status =
            query.error?.statusCode ?? query.error?.response?.status;
          const requestId =
            query.error?.requestId ??
            query.error?.request_id ??
            query.error?.response?.headers?.["x-request-id"];
          // OME-146 R3 / OME-984: on Compare runs a 409 is a refusal, not a
          // failure; incomplete_run_evidence 409 is likewise a refusal on
          // Experiment Summary. Lead with the reason, keep the status and
          // request ID below for support, and offer Retry only when the
          // response says a retry can succeed.
          if (
            (mode === "compare" && status === 409) ||
            isIncompleteEvidenceCode(query.error)
          ) {
            const refusal = readSummaryRefusal(query.error, { runs });
            const supportId =
              requestId ?? query.error?.responseHeaders?.["x-request-id"];
            const incompleteSet = new Set(refusal.incompleteRunIds ?? []);
            const completeRunIds =
              onNarrowRuns && incompleteSet.size > 0
                ? runIds.filter((id) => !incompleteSet.has(id))
                : [];
            const narrowAction =
              completeRunIds.length >= 2 ? (
                <Button
                  variant="outlined"
                  color="inherit"
                  size="small"
                  onClick={() => onNarrowRuns(completeRunIds)}
                >
                  Compare runs with complete evidence
                </Button>
              ) : undefined;
            return (
              <EmptyContent
                role="status"
                data-testid="summary-refusal"
                icon="solar:info-circle-linear"
                title={refusal.reason}
                description={
                  <>
                    {refusal.next && (
                      <Box component="span" sx={{ display: "block" }}>
                        {refusal.next}
                      </Box>
                    )}
                    <Box
                      component="span"
                      sx={{
                        display: "block",
                        mt: refusal.next ? 0.5 : 0,
                        ...NUMBER_SX,
                        wordBreak: "break-all",
                      }}
                    >
                      {[
                        `Error ${status}`,
                        supportId ? `Request ID ${supportId}` : null,
                      ]
                        .filter(Boolean)
                        .join(" · ")}
                    </Box>
                  </>
                }
                action={
                  refusal.retryable ? (
                    <Button
                      variant="outlined"
                      color="inherit"
                      size="small"
                      startIcon={
                        <Iconify icon="solar:refresh-linear" width={14} />
                      }
                      // One flight per panel: taps while it is in flight
                      // join it instead of restarting it.
                      onClick={() => query.refetch({ cancelRefetch: false })}
                    >
                      Retry
                    </Button>
                  ) : (
                    narrowAction
                  )
                }
                sx={{
                  ...CARD_SX,
                  height: "auto",
                  py: 3,
                  "& > .MuiTypography-root": { maxWidth: 480 },
                  "@media (max-width: 599.95px)": {
                    "& .MuiButton-root": { minHeight: 44, minWidth: 44 },
                  },
                }}
              />
            );
          }
          return (
            <DsErrorState
              role="alert"
              data-testid="summary-error"
              title={failure.title}
              icon={
                <Box data-testid="summary-error-icon" sx={{ display: "flex" }}>
                  <Iconify icon="solar:danger-triangle-linear" width={18} />
                </Box>
              }
              detail={
                <>
                  {failure.body}
                  {((status != null && !failure.tooLarge) || requestId) && (
                    <Box
                      component="span"
                      sx={{
                        display: "block",
                        mt: 0.5,
                        ...NUMBER_SX,
                        wordBreak: "break-all",
                      }}
                    >
                      {[
                        status != null && !failure.tooLarge
                          ? `Error ${status}`
                          : null,
                        requestId ? `Request ID ${requestId}` : null,
                      ]
                        .filter(Boolean)
                        .join(" · ")}
                    </Box>
                  )}
                </>
              }
              onRetry={failure.tooLarge ? undefined : () => query.refetch()}
              {...(failure.tooLarge && {
                action: (
                  <Stack
                    direction="row"
                    spacing={1}
                    useFlexGap
                    flexWrap="wrap"
                    justifyContent="center"
                  >
                    {onCompareFewer && (
                      <Button
                        variant="contained"
                        size="small"
                        onClick={onCompareFewer}
                      >
                        Compare fewer runs
                      </Button>
                    )}
                    <Button
                      variant="outlined"
                      size="small"
                      component={Link}
                      to={gridHref}
                    >
                      Narrow examples
                    </Button>
                    <Button
                      variant="text"
                      size="small"
                      onClick={() => query.refetch()}
                    >
                      Retry
                    </Button>
                  </Stack>
                ),
              })}
              sx={{
                ...CARD_SX,
                height: "auto",
                py: 3,
                "& > .MuiTypography-root": { maxWidth: 480 },
                // OME-146 A3: on Compare runs, a phone's Retry is a full
                // 44 px target.
                ...(mode === "compare" && {
                  "@media (max-width: 599.95px)": {
                    "& .MuiButton-root": { minHeight: 44, minWidth: 44 },
                  },
                }),
              }}
            />
          );
        })()}
      {analysis && !parsed.error && (
        <>
          {query.isFetching && (
            <Typography role="status">Refreshing analysis…</Typography>
          )}
          <SummaryInfoLine
            analysis={analysis}
            narrowed={narrowed}
            onShowAllRuns={onShowAllRuns}
            notes={[
              analysis.running && {
                key: "running",
                testId: "summary-running-note",
                text: "Runs are still in progress. Counts include only the results recorded so far.",
              },
              sharedEvalsNote(analysis) && {
                key: "shared",
                testId: "summary-shared-note",
                text: sharedEvalsNote(analysis, phone),
              },
              confidenceNote && {
                key: "confidence",
                text: confidenceNote,
              },
              !pageCompare?.summary?.range &&
                pageIsLowSample(analysis) && {
                  key: "low-sample",
                  testId: "low-sample-note",
                  sx: LOW_SAMPLE_SX,
                  text: `All reported comparisons use fewer than ${LOW_SAMPLE_N} trials.`,
                },
            ].filter(Boolean)}
            action={
              sharedEvalsNote(analysis) &&
              onNarrowRuns &&
              runsWithEveryEvaluator(analysis).length >= 2 ? (
                <MuiLink
                  component="button"
                  type="button"
                  variant="body2"
                  underline="hover"
                  onClick={() => onNarrowRuns(runsWithEveryEvaluator(analysis))}
                  sx={{ ...LINK_SX, verticalAlign: "baseline" }}
                >
                  Show only runs with every evaluator
                </MuiLink>
              ) : null
            }
          />
          {!hostPicksRuns && (
            <Stack
              component="section"
              aria-label="Runs compared"
              direction={{ xs: "column", sm: "row" }}
              spacing={2}
              flexWrap="wrap"
              useFlexGap
              sx={
                phoneCompare
                  ? { minWidth: 0, width: "100%", boxSizing: "border-box" }
                  : undefined
              }
            >
              <SummarySelect
                id={`${selectId}-baseline`}
                adornment={
                  analysis.baseline_run_id ? (
                    <RunDot runId={analysis.baseline_run_id} colors={colors} />
                  ) : null
                }
                wrapping={phoneCompare}
                fullWidth={phone}
                label="Baseline"
                ariaLabel="Analysis baseline"
                value={analysis.baseline_run_id ?? "none"}
                onChange={(value) => setSelection("baseline", value)}
              >
                <option value="none">None — absolute values</option>
                {analysis.runs.map((run) => (
                  <option key={run.run_id} value={run.run_id}>
                    {summaryRunName(run)}
                  </option>
                ))}
              </SummarySelect>
              {analysis.baseline_run_id && (
                <SummarySelect
                  id={`${selectId}-candidate`}
                  adornment={
                    analysis.candidate_run_id ? (
                      <RunDot
                        runId={analysis.candidate_run_id}
                        colors={colors}
                      />
                    ) : null
                  }
                  wrapping={phoneCompare}
                  fullWidth={phone}
                  label="Candidate"
                  ariaLabel="Analysis candidate"
                  value={analysis.candidate_run_id ?? ""}
                  onChange={(value) => setSelection("cand", value)}
                >
                  {analysis.runs
                    .filter((run) => run.run_id !== analysis.baseline_run_id)
                    .map((run) => (
                      <option key={run.run_id} value={run.run_id}>
                        {summaryRunName(run)}
                      </option>
                    ))}
                </SummarySelect>
              )}
            </Stack>
          )}
          {analysis.examples_in_view === 0 && (
            <Alert severity="info">
              No examples match this selection. An empty selection is not a
              passing result.
            </Alert>
          )}
          {analysis.metrics.length === 0 && (
            <Alert severity="info">
              No evaluations were recorded for these runs.
            </Alert>
          )}
          {analysis.metrics.map((analysisMetric) => {
            // The runs list's declared type, so a pass rate reads as the
            // leaderboard shows it (90.0%), not as a 0-1 score.
            const metric = withDeclaredType(analysisMetric, metricDefs);
            const compared = comparedCaption(metric, analysis);
            const isTime =
              Boolean(metricUnit(metric)) || metric.output_type === "ms";
            const meanLabel = isTime ? "Mean time" : "Mean";
            const differenceLabel = isTime
              ? "Difference of means vs baseline"
              : "Difference";
            return (
              <Box
                component="section"
                key={metric.key}
                aria-label={`Metric ${summaryEvaluationName(metric)}`}
                sx={CARD_SX}
              >
                <Typography variant="h6" component="h2">
                  {summaryEvaluationName(metric)}
                </Typography>
                {metricCaption(metric, analysis) && (
                  <Typography
                    variant="body2"
                    color="text.secondary"
                    sx={{ mb: 1 }}
                  >
                    {metricCaption(metric, analysis)}
                  </Typography>
                )}
                {compared && (
                  <Typography
                    variant="caption"
                    color="text.secondary"
                    display="block"
                    sx={{ mb: 1 }}
                  >
                    <span>{compared.text}</span>
                    {compared.low && !pageIsLowSample(analysis) && (
                      <>
                        {" · "}
                        <CustomTooltip
                          show
                          title={`Fewer than ${LOW_SAMPLE_N} trials were compared for this evaluation.`}
                        >
                          <Box component="span" tabIndex={0} sx={LOW_SAMPLE_SX}>
                            {`low sample (under ${LOW_SAMPLE_N} trials)`}
                          </Box>
                        </CustomTooltip>
                      </>
                    )}
                  </Typography>
                )}
                {phone ? (
                  <Stack
                    component="ul"
                    spacing={1.5}
                    aria-label={`Values for ${summaryEvaluationName(metric)}`}
                    sx={{ listStyle: "none", m: 0, p: 0 }}
                  >
                    {analysis.runs.map((run) => {
                      const cells = runCells(
                        metric,
                        run,
                        analysis,
                        selectedBaselineId,
                      );
                      return (
                        <Box
                          component="li"
                          key={run.run_id}
                          sx={{
                            border: 1,
                            borderColor: "divider",
                            borderRadius: "6px",
                            p: 1.5,
                            bgcolor:
                              run.run_id === analysis.candidate_run_id
                                ? "action.hover"
                                : "transparent",
                          }}
                        >
                          <Stack
                            direction="row"
                            spacing={1}
                            alignItems="center"
                          >
                            <RunDot runId={run.run_id} colors={colors} />
                            <Typography
                              variant="subtitle2"
                              sx={
                                phoneCompare ? WRAP_RUN_NAME : { minWidth: 0 }
                              }
                            >
                              {phoneCompare ? (
                                <WrappedRunName name={summaryRunName(run)} />
                              ) : (
                                summaryRunName(run)
                              )}
                            </Typography>
                          </Stack>
                          {showStatus(run) && (
                            <Typography
                              variant="caption"
                              color="text.secondary"
                            >
                              {run.status}
                            </Typography>
                          )}
                          <Stack spacing={0.75} sx={{ mt: 1 }}>
                            {[
                              [meanLabel, cells.mean],
                              ["Trials", cells.trials],
                              [differenceLabel, cells.delta],
                            ].map(([label, content]) => (
                              <Stack
                                key={label}
                                direction="row"
                                justifyContent="space-between"
                                alignItems="flex-start"
                                spacing={2}
                              >
                                <Typography
                                  variant="body2"
                                  color="text.secondary"
                                >
                                  {label}
                                </Typography>
                                <Box sx={{ textAlign: "right", ...NUMBER_SX }}>
                                  {content}
                                </Box>
                              </Stack>
                            ))}
                          </Stack>
                        </Box>
                      );
                    })}
                  </Stack>
                ) : (
                  <TableContainer>
                    <Table
                      size="small"
                      sx={TABLE_SX}
                      aria-label={`Values for ${summaryEvaluationName(metric)}`}
                    >
                      <colgroup>
                        {METRIC_COLS.map((width, i) => (
                          // eslint-disable-next-line react/no-array-index-key
                          <col
                            key={i}
                            style={{
                              width: tabletCompare && i === 0 ? "41%" : width,
                            }}
                          />
                        ))}
                      </colgroup>
                      <TableHead>
                        <TableRow>
                          <TableCell>Run</TableCell>
                          <TableCell align="right">{meanLabel}</TableCell>
                          <TableCell align="right">Trials</TableCell>
                          <TableCell align="right">
                            {isTime
                              ? differenceLabel
                              : "Difference vs baseline"}
                          </TableCell>
                        </TableRow>
                      </TableHead>
                      <TableBody>
                        {analysis.runs.map((run) => {
                          const cells = runCells(
                            metric,
                            run,
                            analysis,
                            selectedBaselineId,
                          );
                          return (
                            <TableRow
                              key={run.run_id}
                              selected={
                                run.run_id === analysis.candidate_run_id
                              }
                            >
                              <TableCell>
                                <Stack
                                  direction="row"
                                  spacing={1}
                                  alignItems="center"
                                >
                                  <RunDot runId={run.run_id} colors={colors} />
                                  {/* Wrap, never cut: runs whose names
                                      share a long prefix stay distinct. */}
                                  <Box
                                    component="span"
                                    title={summaryRunName(run)}
                                    sx={WRAP_RUN_NAME}
                                  >
                                    {tabletCompare ? (
                                      <WrappedRunName
                                        name={summaryRunName(run)}
                                      />
                                    ) : (
                                      summaryRunName(run)
                                    )}
                                  </Box>
                                </Stack>
                                {showStatus(run) && (
                                  <Typography variant="caption" display="block">
                                    {run.status}
                                  </Typography>
                                )}
                              </TableCell>
                              <TableCell align="right" sx={NUMBER_SX}>
                                {cells.mean}
                              </TableCell>
                              <TableCell
                                align="right"
                                sx={{ ...NUMBER_SX, whiteSpace: "nowrap" }}
                              >
                                {cells.trials}
                              </TableCell>
                              <TableCell align="right" sx={NUMBER_SX}>
                                {cells.delta}
                              </TableCell>
                            </TableRow>
                          );
                        })}
                      </TableBody>
                    </Table>
                  </TableContainer>
                )}
                {expectedColumnId &&
                  metric.per_run.map((item) => {
                    const summary = item.classification_summary;
                    const run = analysis.runs.find(
                      (entry) => entry.run_id === item.run_id,
                    );
                    return summary ? (
                      <Box
                        key={item.run_id}
                        role="group"
                        aria-label={`Classification for ${summaryRunName(run)}`}
                        sx={{ mt: 1 }}
                      >
                        <Typography variant="subtitle2">
                          {summaryRunName(run)}
                        </Typography>
                        <Typography variant="body2">
                          {["Precision", "Recall", "F1", "Accuracy"]
                            .map(
                              (label) =>
                                `${label} ${fmtPercent(summary[label.toLowerCase()])}`,
                            )
                            .join(" · ")}
                        </Typography>
                        <Typography variant="body2">{`TP ${summary.tp} · FP ${summary.fp} · TN ${summary.tn} · FN ${summary.fn}`}</Typography>
                        <Typography variant="body2">{`${summary.n_used} used / ${summary.n_skipped} skipped`}</Typography>
                      </Box>
                    ) : null;
                  })}
              </Box>
            );
          })}
          <Alert severity="info">
            {confidenceNote ??
              `${isOff(analysis.availability.uncertainty) ? "Confidence intervals and significance are not computed here. " : ""}A difference describes these results; it does not pick a winner.${canRank ? " Choose winner ranks the runs by the weights you set." : ""}`}
          </Alert>
          <Box component="section">
            <Typography variant="h6" component="h2">
              Observed failures
            </Typography>
            {isOff(analysis.availability.root_causes) &&
              failedGroups.length > 0 && (
                <Typography>
                  These are failed evaluations as recorded. They show what
                  failed, not why.
                </Typography>
              )}
            {analysis.observed_failures &&
              isOff(analysis.observed_failures.availability) && (
                <Typography>
                  No failures to show. Only pass/fail evaluators and evaluators
                  with a pass threshold report failures.
                </Typography>
              )}
            {failedGroups.length > 0 && (
              <Stack
                component="ul"
                role="list"
                aria-label="Observed failures"
                spacing={0.5}
                sx={{ listStyle: "none", m: 0, p: 0, mt: 1 }}
              >
                {failedGroups.map((group) => {
                  const failing = analysis.runs.find(
                    (run) => run.run_id === group.run_id,
                  );
                  const label = failing ? summaryRunName(failing) : null;
                  return (
                    <Stack
                      key={`${group.run_id}:${group.metric}`}
                      component="li"
                      direction="row"
                      alignItems="baseline"
                      flexWrap="wrap"
                      useFlexGap
                      columnGap={1.5}
                      sx={{ ...NUMBER_SX }}
                    >
                      <Typography component="span">
                        {`${label ? `${label}: ` : ""}${group.failed_trials} of ${group.assessed_trials} scored trials failed ${metricName(group.metric)}.`}
                      </Typography>
                      <MuiLink
                        component={Link}
                        to={failingRowsHref(group)}
                        underline="hover"
                        sx={{ ...LINK_SX, whiteSpace: "nowrap" }}
                      >
                        Show failing rows
                      </MuiLink>
                    </Stack>
                  );
                })}
              </Stack>
            )}
            {analysis.observed_failures?.has_more && (
              <Typography>
                {/* The server caps groups before this view drops the ones
                    with no failed trial, so count what is shown. */}
                {failedGroups.length > 0
                  ? `Showing the failed groups among the first 50 of ${analysis.observed_failures.total} evaluation groups.`
                  : `No failures in the first 50 of ${analysis.observed_failures.total} evaluation groups.`}
              </Typography>
            )}
          </Box>
          {analysis.ops?.length > 0 && (
            <OpsCard
              analysis={{ ...analysis, metrics: analysis.ops }}
              colors={colors}
              baselineId={analysis.baseline_run_id}
              baselineLabel={analysis.baseline_label}
            />
          )}
          {/* Cost, latency, Re-score and Download are on the Data tab: say where. */}
          <Alert severity="info">
            {`${isOff(analysis.availability.ops) ? "Cost and latency are not compared here. " : ""}${winnerDoor ? "Re-score and Download are not available on this page." : "Choose winner, Re-score and Download are not available on this page."} Open the `}
            <MuiLink component={Link} to={gridHref}>
              Data tab
            </MuiLink>
            {isOff(analysis.availability.ops)
              ? " to see cost and latency, re-score or download."
              : " to re-score or download."}
          </Alert>
        </>
      )}
    </Stack>
  );
}

ExperimentAnalysisView.propTypes = {
  datasetId: PropTypes.string,
  runIds: PropTypes.arrayOf(PropTypes.string),
  runs: PropTypes.arrayOf(PropTypes.object),
  experimentRuns: PropTypes.arrayOf(PropTypes.object),
  snapshotDatasetId: PropTypes.string,
  baselineId: PropTypes.string,
  expectedColumnId: PropTypes.string,
  experimentRunCount: PropTypes.number,
  onCompareFewer: PropTypes.func,
  onNarrowRuns: PropTypes.func,
  narrowed: PropTypes.shape({
    total: PropTypes.number.isRequired,
    dropped: PropTypes.arrayOf(PropTypes.string),
  }),
  onShowAllRuns: PropTypes.func,
  metricDefs: PropTypes.arrayOf(PropTypes.object),
  candidateId: PropTypes.string,
  colors: PropTypes.object,
  held: PropTypes.bool,
  hostPicksRuns: PropTypes.bool,
  children: PropTypes.node,
  mode: PropTypes.oneOf(["experiment", "compare"]),
};
