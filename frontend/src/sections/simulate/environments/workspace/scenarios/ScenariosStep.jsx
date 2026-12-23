import { useEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  Box,
  Stack,
  Typography,
  Button,
  Collapse,
  ClickAwayListener,
  Tooltip,
  useMediaQuery,
} from "@mui/material";
import { useSnackbar } from "notistack";
import { useLocation, useSearchParams } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";

import Iconify from "src/components/iconify";
import { filterKeyOf } from "src/components/filter-panel/filterKeys";
import CustomTooltip from "src/components/tooltip";
import {
  ARCHIVE_KEYS_MAX,
  VALIDATE_KEYS_MAX,
  VALIDATION_RESPONSE_STATE,
} from "src/api/simulate-environments/scenarios";
import {
  resolveScenarioSelection,
  runnableScenarioKey,
} from "src/api/simulate-environments/scenarioSelection";
import {
  useAmendScenarios,
  useArchiveScenario,
  useBulkArchiveScenarios,
  useValidateScenarios,
} from "src/api/simulate-environments/scenariosHooks";
import {
  useCreateNamedSuite,
  useDeleteNamedSuite,
  useNamedSuites,
  useUpdateNamedSuite,
} from "src/api/simulate-environments/namedSuites";
import {
  useChangeScenarioTags,
  useEnvironmentTags,
} from "src/api/simulate-environments/scenarioTags";
import { useEnvironmentVersions } from "src/api/simulate-environments/versions";
import {
  evidenceImportsKey,
  useEvidenceImports,
} from "src/api/simulate-environments/evidenceImports";
import {
  QUALITY_REVIEW_STATUS,
  buildQualityReviewSummary,
  useSetScenarioQualityReview,
} from "src/api/simulate-environments/scenarioQualityReview";
import EmptyState from "../../components/EmptyState";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import ScenarioToolbar from "./ScenarioToolbar";
import SelectionBar from "./SelectionBar";
import CoverageMatrix from "./CoverageMatrix";
import AddScenariosDrawer from "./AddScenariosDrawer";
import ScenarioEditor from "./ScenarioEditor";
import ScenarioDrawer from "./ScenarioDrawer";
import EvidenceReviewDrawer from "../../evidence/EvidenceReviewDrawer";
import BlockedHandoffAlert from "../../evidence/BlockedHandoffAlert";
import DraftImports from "../../evidence/DraftImports";
import { IMPORT_PARAM } from "../../evidence/evidence.constants";
import {
  ADD_PARAM,
  HANDOFF_PARAMS,
  readHandoff,
} from "../../evidence/sourcePanel";
import { SCENARIO_PARAM } from "../helpers/useWorkspaceTab";
import PropTypes from "prop-types";
import {
  publishScenarioSelection,
  clearScenarioSelection,
} from "../../buildEnvironment/console/scenarioSelectionBus";
import { focusBuilderChat } from "../../buildEnvironment/console/builderChatFocusBus";
import {
  ARCHIVED_LABEL,
  LIFECYCLE_COPY,
  SCENARIOS_COPY,
} from "./scenarios.constants";
import {
  LIFECYCLE_STATE,
  countsLine,
  isBeingValidated,
  isRunnable,
} from "./lifecycleView";
import { DRAFTS_COPY, WORKSPACE_COPY } from "../workspace.constants";
import { withServedLabels } from "./scenarioEditor.constants";
import { ENV_SHAPE, ENV_STATE_SHAPE } from "./scenarios.shapes";
import useScenarioPage, { PAGE_SIZE } from "./useScenarioPage";
import {
  isScenarioSampleMode,
  SAMPLE_PAGE_SIZE,
} from "src/api/simulate-environments/scenariosSampleMode";
import {
  useHarnessScenarios,
  useRunningScenarioValidation,
} from "src/api/simulate-environments/scenariosHooks";
import usePlanSelectionSync, {
  pickFromRows,
  readTableRows,
} from "./usePlanSelectionSync";
import useSelection from "./useSelection";
import PagedScenarioViews from "./PagedScenarioViews";
import BulkTagMenu from "./BulkTagMenu";
import { refusalText } from "../evals/refusalText";
import BulkSuitePopover from "./BulkSuitePopover";
import BulkActionConfirmDialog from "./BulkActionConfirmDialog";
import GroupsBar from "./GroupsBar";
import TagsAndSuitesDrawer from "./TagsAndSuitesDrawer";
import MustPassProtectionBar from "./MustPassProtectionBar";
import ScenarioHistoryDrawer from "./ScenarioHistoryDrawer";
import NeedsReviewMenu from "./NeedsReviewMenu";
import QualityReviewDrawer from "./QualityReviewDrawer";
import { groupScenariosByBatch } from "./scenarioBatchUtils";
import {
  SCENARIO_TOOLBAR_COMPACT,
  isArchived,
  scenarioToolbarButtonSx,
} from "./scenarios.constants";

const STATE_FIELD = "lifecycle_state";
const SUITE_FIELD = "named_suite_id";
const QUALITY_REVIEW_FIELD = "quality_review";
const MUST_PASS_FIELD = "must_pass";
const TAGS_FIELD = "tags";
const LOCK_TOOLTIP = "Fork this environment to edit.";
const REGRESSION_SUITE_NAME = "Regression";
const NAMED_SUITE_KEYS_MAX = 500;

const MUST_PASS_FILTER_VALUE = Object.freeze({
  TRUE: "true",
  FALSE: "false",
});

const NOT_PROVED_FILTER_LABEL =
  LIFECYCLE_COPY.filters.find((one) => one.value === LIFECYCLE_STATE.DRAFT)
    ?.label ?? "Not proved";

const QUALITY_REVIEW_FILTER_CHOICES = [
  { value: QUALITY_REVIEW_STATUS.UNREVIEWED, label: "Unreviewed" },
  { value: QUALITY_REVIEW_STATUS.LOOKS_GOOD, label: "Looks good" },
  { value: QUALITY_REVIEW_STATUS.FLAGGED, label: "Flagged" },
  { value: QUALITY_REVIEW_STATUS.SET_ASIDE, label: "Set aside" },
];

const QUALITY_REVIEW_CHOICE_LABELS = Object.fromEntries(
  QUALITY_REVIEW_FILTER_CHOICES.map((choice) => [choice.value, choice.label]),
);

const MUST_PASS_FILTER_CHOICES = [
  { value: MUST_PASS_FILTER_VALUE.TRUE, label: "Must pass" },
  { value: MUST_PASS_FILTER_VALUE.FALSE, label: "Not must pass" },
];

const MUST_PASS_CHOICE_LABELS = Object.fromEntries(
  MUST_PASS_FILTER_CHOICES.map((choice) => [choice.value, choice.label]),
);

// The add CTA. Rendered in two places (the toolbar when the list is populated, and
// the empty placeholder), so it lives here as one node. It opens the Add
// scenarios panel. A locked template or a Viewer gets it disabled, with the
// reason on a tooltip; the span keeps the tooltip firing over the disabled
// button.
// `short` is the toolbar form: the list it sits on says what gets added, so the
// visible label drops the noun and the accessible name keeps it.
function AddButton({ onClick, contained = false, lockReason, short = false }) {
  const addLabelTail = SCENARIOS_COPY.addLabel.slice(
    SCENARIOS_COPY.addShortLabel.length,
  );
  return (
    <CustomTooltip show={!!lockReason} arrow size="small" title={lockReason}>
      <Box component="span" sx={{ display: "inline-flex", flexShrink: 0 }}>
        <Button
          variant={contained ? "contained" : "outlined"}
          color="primary"
          size="small"
          disabled={!!lockReason}
          onClick={onClick}
          aria-label={SCENARIOS_COPY.addLabel}
          startIcon={<Iconify icon="solar:add-circle-linear" width={14} />}
          sx={{
            ...scenarioToolbarButtonSx,
            [SCENARIO_TOOLBAR_COMPACT]: { px: 1 },
          }}
        >
          {short ? (
            SCENARIOS_COPY.addShortLabel
          ) : (
            <Box component="span">
              {SCENARIOS_COPY.addShortLabel}
              <Box
                component="span"
                sx={{ [SCENARIO_TOOLBAR_COMPACT]: { display: "none" } }}
              >
                {addLabelTail}
              </Box>
            </Box>
          )}
        </Button>
      </Box>
    </CustomTooltip>
  );
}
AddButton.propTypes = {
  onClick: PropTypes.func,
  contained: PropTypes.bool,
  // Why it can't be used, if it can't.
  lockReason: PropTypes.string,
  short: PropTypes.bool,
};

// Shown when the environment has no scenarios at all — rare, since they are
// normally derived when the environment is built.
function RoutePlaceholder({ onAdd, lockReason }) {
  return (
    <EmptyState
      icon="solar:widget-add-linear"
      title={SCENARIOS_COPY.emptyTitle}
      body={SCENARIOS_COPY.emptyBody}
      action={<AddButton onClick={onAdd} contained lockReason={lockReason} />}
    />
  );
}
RoutePlaceholder.propTypes = {
  onAdd: PropTypes.func,
  lockReason: PropTypes.string,
};

// Scenarios tab body. The scenarios are already here — derived when the
// environment is built — so the page leads with them: one toolbar (search,
// filter, display, coverage, add) over the list, per-row editing behind the
// pencil. Two views of the same rows share the toolbar so filters survive a
// view switch, and coverage reads the same search and filters as the list.
export default function ScenariosStep({
  env,
  envState,
  locked = false,
  lockReason = null,
  onStartRun,
  runDialogOpen = false,
  runPlan = null,
  trialsInPlan = false,
  onRunPlanKeysChange,
  canRun = false,
  runBlockedReason,
  onOpenOverview,
}) {
  // An evidence import opened from Observe or a dataset, or a transcript added
  // here, lands as `?import=`.
  const location = useLocation();
  const [searchParams, setSearchParams] = useSearchParams();
  const queryClient = useQueryClient();
  const [blockedHandoff, setBlockedHandoff] = useState(null);
  const evidenceEnvId =
    env?.supportsEvidenceImports === false ||
    env?.designBuild ||
    env?.composition
      ? null
      : env?.id;
  const importId = evidenceEnvId ? searchParams.get(IMPORT_PARAM) : null;
  const closeImport = () => {
    const next = new URLSearchParams(searchParams);
    next.delete(IMPORT_PARAM);
    setSearchParams(next, { replace: true });
  };
  const openImport = (id) => {
    const next = new URLSearchParams(searchParams);
    next.set(IMPORT_PARAM, id);
    setSearchParams(next);
  };
  const { enqueueSnackbar, closeSnackbar } = useSnackbar();
  const amend = useAmendScenarios(env?.id);
  const validateMutation = useValidateScenarios(env?.id);
  const archiveMutation = useArchiveScenario(env?.id);
  const bulkArchiveMutation = useBulkArchiveScenarios(env?.id);
  const [tagsAndSuitesOpen, setTagsAndSuitesOpen] = useState(false);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [qualityReviewOpen, setQualityReviewOpen] = useState(false);
  const [suiteAnchor, setSuiteAnchor] = useState(null);
  const [savingQualityKey, setSavingQualityKey] = useState(null);
  const [qualityError, setQualityError] = useState(null);
  const versioningEnabled = Boolean(env?.versioning?.enabled);
  const envVersionsQuery = useEnvironmentVersions(env?.id, {
    enabled: Boolean(env?.id && versioningEnabled),
  });
  const envVersionLabel =
    envVersionsQuery.data?.environment?.find((version) => version.isDefault)
      ?.label ?? null;
  const namedSuitesQuery = useNamedSuites(env?.id ?? null, {
    enabled: Boolean(env?.id && versioningEnabled),
  });
  const namedSuites = useMemo(
    () => namedSuitesQuery.data ?? [],
    [namedSuitesQuery.data],
  );
  const createNamedSuite = useCreateNamedSuite(env?.id ?? null);
  const updateNamedSuite = useUpdateNamedSuite(env?.id ?? null);
  const deleteNamedSuite = useDeleteNamedSuite(env?.id ?? null);
  const environmentTagsQuery = useEnvironmentTags(env?.id, {
    enabled: Boolean(env?.id && tagsAndSuitesOpen),
  });
  const changeScenarioTags = useChangeScenarioTags(env?.id);
  const evidenceImportsQuery = useEvidenceImports(evidenceEnvId);
  const draftImports = useMemo(
    () =>
      Array.isArray(evidenceImportsQuery.data) ? evidenceImportsQuery.data : [],
    [evidenceImportsQuery.data],
  );
  const setQualityReview = useSetScenarioQualityReview(env?.id ?? null);
  const { canEdit } = useSimulationAccess();
  const isBenchmark = Boolean(env?.benchmarkRelease);
  const benchmarkLocked = Boolean(env?.benchmarkRelease?.isLocked);
  const lockedRepeats =
    benchmarkLocked && env?.benchmarkRelease?.repeats > 0
      ? env.benchmarkRelease.repeats
      : null;
  // A locked public benchmark freezes its tasks completely; a composition's suite
  // is a sealed release where the amend route cannot change it, only its chat can.
  const editHint = benchmarkLocked
    ? "Locked public benchmark release — tasks cannot be added, edited, or archived."
    : env?.composition
      ? SCENARIOS_COPY.compositionEditHint
      : null;
  const held = locked || Boolean(lockReason);
  // Its rows can still be selected, to run some of them.
  const rowsLocked = held || !canEdit;
  const editLocked = rowsLocked || Boolean(editHint);
  const rowsLockTooltip = held
    ? lockReason || LOCK_TOOLTIP
    : !canEdit
      ? WORKSPACE_COPY.viewer.scenarios
      : editHint;
  const addLockReason = editLocked
    ? rowsLockTooltip
    : evidenceEnvId
      ? undefined
      : "Evidence imports are unavailable for this environment.";
  const [view, setView] = useState("table");
  const [rowHeight, setRowHeight] = useState("Short");
  // Repeats (k) for a selection run — how many times each selected scenario is
  // re-run. Lives here (the selection bar is presentational) and rides the run
  // URL as ?trials=k. Default single-shot.
  const [trials, setTrials] = useState(1);
  // The searched text; the search box holds what is still being typed.
  const [query, setQuery] = useState("");
  const [filters, setFilters] = useState({});
  const { listFilters, fieldFilters, activeSuiteId, mustPassFilterActive } =
    useMemo(() => {
      const {
        [STATE_FIELD]: pickedState,
        [SUITE_FIELD]: pickedSuite,
        [QUALITY_REVIEW_FIELD]: pickedQuality,
        [MUST_PASS_FIELD]: pickedMustPass,
        ...rest
      } = filters;
      const state = LIFECYCLE_COPY.filters.find(
        (one) => one.label === pickedState?.[0],
      );
      const pickedSuiteId = pickedSuite?.[0] ?? null;
      const matchedSuite = pickedSuiteId
        ? namedSuites.find((suite) => suite.id === pickedSuiteId)
        : null;
      const resolvedSuiteId = matchedSuite?.id ?? null;
      const qualityChoice = QUALITY_REVIEW_FILTER_CHOICES.find(
        (choice) => choice.value === pickedQuality?.[0],
      );
      const mustPassChoice = MUST_PASS_FILTER_CHOICES.find(
        (choice) => choice.value === pickedMustPass?.[0],
      );
      const nextListFilters = {
        ...rest,
        ...(state ? { lifecycle: state.value } : {}),
        ...(resolvedSuiteId ? { named_suite_id: resolvedSuiteId } : {}),
        ...(qualityChoice ? { quality_review: qualityChoice.value } : {}),
        ...(mustPassChoice ? { must_pass: mustPassChoice.value } : {}),
      };
      return {
        fieldFilters: rest,
        listFilters: nextListFilters,
        activeSuiteId: resolvedSuiteId,
        mustPassFilterActive:
          mustPassChoice?.value === MUST_PASS_FILTER_VALUE.TRUE,
      };
    }, [filters, namedSuites]);
  const [adding, setAdding] = useState(false);
  // The Observe and Datasets shortcuts land with `?add=`: the drawer opens on
  // it for anyone who may add scenarios here, as the button would.
  const addOpen = (adding || searchParams.has(ADD_PARAM)) && !addLockReason;
  // Resume on an import still drafting opens its progress in the drawer.
  const [resumeId, setResumeId] = useState(null);
  const resumeImport = (id, state) => {
    if (!state?.drafting) return openImport(id);
    setResumeId(id);
    setAdding(true);
  };
  // Closing the drawer ends the hand-off; one URL write, so a review opened
  // in the same moment keeps its `?import=`.
  const closeAdding = (reviewId) => {
    setAdding(false);
    setResumeId(null);
    if (evidenceEnvId) {
      queryClient.invalidateQueries({
        queryKey: evidenceImportsKey(evidenceEnvId),
      });
    }
    const next = new URLSearchParams(searchParams);
    HANDOFF_PARAMS.forEach((key) => next.delete(key));
    if (reviewId) next.set(IMPORT_PARAM, reviewId);
    if (next.toString() !== searchParams.toString())
      setSearchParams(next, { replace: !reviewId });
  };
  // A hand-off this environment can't accept yet: capture it into a visible
  // warning before clearing the URL params so selected traces are never
  // silently dropped.
  const staleHandoff = Boolean(addLockReason) && searchParams.has(ADD_PARAM);
  useEffect(() => {
    if (!staleHandoff || !env?.id) return;
    const handoff = readHandoff(searchParams, location.state);
    if (handoff) setBlockedHandoff({ envId: env.id, handoff });
    closeAdding();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [staleHandoff, env?.id]);
  const activeBlockedHandoff =
    blockedHandoff && env?.id && blockedHandoff.envId === env.id
      ? blockedHandoff.handoff
      : null;
  const [editing, setEditing] = useState(null);
  // The row opened in full from the table (the scenario drawer).
  const [openRow, setOpenRow] = useState(null);
  // A pending delete awaiting confirmation. Server deletes have no undo (there is
  // no create route to restore from), so a drop is confirmed first, then run.
  // { count, resolve: () => Promise<string[]> } — resolve yields the names to drop.
  const [pendingDelete, setPendingDelete] = useState(null);
  const [pendingBulkAction, setPendingBulkAction] = useState(null);
  const [tagAnchor, setTagAnchor] = useState(null);
  // Grouping axis. Users read the scenarios differently depending on what
  // they're after: by goal for coverage, by persona to spot a caller type the
  // agent handles badly, by sub-goal to see which step everyone lands on. Left
  // undefined until the user picks one, so the server's default (goal) drives
  // the initial view without writing that choice into local state (which would
  // trip the query-reset effect below on first load).
  const [groupBy, setGroupByRaw] = useState(undefined);
  // Hidden groups — click-to-hide directly on the group header. IDs are
  // dimension-specific, so switching the axis clears the hidden set.
  const [hiddenGroupIds, setHiddenGroupIds] = useState([]);
  const groupTotals = useRef({ key: null, totals: {} });
  const setGroupBy = (next) => {
    setGroupByRaw(next);
    setHiddenGroupIds([]);
    // Grouping changes no match, so the pick stays.
    setPage(0);
  };
  const handleQueryChange = (next) => {
    setQuery(next);
    resetView();
  };
  const toggleGroupHidden = (id) =>
    setHiddenGroupIds((prev) =>
      prev.includes(id) ? prev.filter((v) => v !== id) : [...prev, id],
    );

  const selected = useMemo(
    () => envState?.scenarios || [],
    [envState?.scenarios],
  );

  // ── Server-side pagination + predicate selection ─────────────────────────
  // The list is read one page at a time from the harness scenarios endpoint
  // through useScenarioPage — search, filters, grouping and page are all query
  // params the server answers — and selection is a predicate (useSelection) so
  // "select all N matching" never needs every id loaded.
  const [page, setPage] = useState(0);
  // Sample mode (?scnSample) pages the 20-row captured suite in smaller pages so
  // the pager is exercisable; the live default is PAGE_SIZE (25).
  const pageSize = isScenarioSampleMode() ? SAMPLE_PAGE_SIZE : PAGE_SIZE;
  const pageData = useScenarioPage({
    jobId: env?.id,
    search: query,
    filters: listFilters,
    groupBy,
    page,
    pageSize,
  });
  // The grouping the server actually applied (its default until the user picks).
  const activeGroupBy = groupBy ?? pageData.groupBy;
  const sel = useSelection(pageData.total);
  // The unfiltered suite size. The heading, the empty-state gate and the
  // toolbar's "N of M" want the whole suite — the filtered list `total` shrinks
  // under a search/filter, and the bootstrap `envState.scenarios` goes stale
  // after an amend. A tiny page-0/limit-1 query with no search/filters returns
  // just the count and refetches with the list after an amend (shared key
  // prefix). Falls back to the bootstrap length until it resolves.
  const suiteQuery = useHarnessScenarios({
    jobId: env?.id,
    page: 0,
    pageSize: 1,
  });
  const suiteTotal = suiteQuery.data?.total ?? selected.length;
  // A failed first load takes the whole tab. Later failures keep the rows
  // on screen and show an inline retry.
  const loadFailed = pageData.isError || suiteQuery.isError;
  // The open drawer reads the row from the current list, so a Validate or archive shows there too; a row the list
  // no longer shows keeps the copy it was opened with.
  const drawerRow = openRow
    ? pageData.rows.find((one) => one.id === openRow.id) ?? openRow
    : null;
  // `?scenario=<key>` (Review changes' Open) opens that scenario, wherever the list's page is.
  // A review change names the scenario's folder, which is its name, else its key.
  const openKey = searchParams.get(SCENARIO_PARAM);
  const openLookup = useHarnessScenarios({
    jobId: openKey ? env?.id : null,
    search: openKey ?? "",
    pageSize: 10,
  });
  useEffect(() => {
    if (!openKey || !openLookup.isFetched || openLookup.isPlaceholderData)
      return;
    const row = openLookup.data?.rows?.find(
      (one) => one.name === openKey || one.scenarioKey === openKey,
    );
    if (row) setOpenRow(row);
    const next = new URLSearchParams(searchParams);
    next.delete(SCENARIO_PARAM);
    setSearchParams(next, { replace: true });
    // eslint-disable-next-line react-hooks/exhaustive-deps -- runs once the lookup for this key answers
  }, [openKey, openLookup.isFetched, openLookup.isPlaceholderData]);
  const retryLoad = () => {
    if (pageData.isError) pageData.refetch();
    if (suiteQuery.isError) suiteQuery.refetch();
  };
  // With every scenario archived the list is empty, but they can still be restored from it.
  const archivedCount = pageData.proofCounts?.archived ?? 0;
  const hasScenarios = suiteTotal > 0 || archivedCount > 0;
  const mustPassCount =
    typeof pageData.proofCounts?.must_pass === "number"
      ? pageData.proofCounts.must_pass
      : pageData.rows.filter((row) => row.lifecycle?.must_pass === true).length;

  // A change to the search or the filters moves the matching set, so each change handler below (resetView) goes back
  // to the first page and drops an all-matching pick; ticked rows stay. Not in an effect, which reset a tick late.
  const resetView = () => {
    setPage(0);
    sel.resetRef.current({ keepPicked: true });
  };

  // Deleting the last rows of the last page shrinks the suite, so the current
  // page can fall past the new last page — the server then 404s that page and
  // the pager loops. Clamp back onto the last real page once the refetched
  // count is in.
  useEffect(() => {
    if (!pageData.loading && page > 0 && page >= pageData.pageCount) {
      setPage(Math.max(0, pageData.pageCount - 1));
    }
  }, [page, pageData.pageCount, pageData.loading]);

  // The filter catalogue comes straight from the server (`fields`), counted
  // over the searched suite so an OR stays buildable; it drops into the shared
  // FilterPanel unchanged.
  const hasStates = Boolean(pageData.proofCounts);
  // Benchmark tasks are graded by the benchmark, so they get no proof State
  // filter, no not-proved count and no validation poll.
  const showProofStates = hasStates && !isBenchmark;
  const filterFields = useMemo(
    () => [
      ...(showProofStates
        ? [
            {
              value: STATE_FIELD,
              label: LIFECYCLE_COPY.filterLabel,
              type: "enum",
              single: true,
              operators: ["is"],
              choices: LIFECYCLE_COPY.filters.map((one) => one.label),
            },
          ]
        : []),
      ...(namedSuites.length > 0
        ? [
            {
              value: SUITE_FIELD,
              label: "Suite",
              type: "enum",
              single: true,
              operators: ["is"],
              choices: namedSuites.map((suite) => suite.id),
              choiceLabels: Object.fromEntries(
                namedSuites.map((suite) => [suite.id, suite.name]),
              ),
            },
          ]
        : []),
      ...(versioningEnabled
        ? [
            {
              value: QUALITY_REVIEW_FIELD,
              label: "Quality review",
              type: "enum",
              single: true,
              operators: ["is"],
              choices: QUALITY_REVIEW_FILTER_CHOICES.map(
                (choice) => choice.value,
              ),
              choiceLabels: QUALITY_REVIEW_CHOICE_LABELS,
            },
            {
              value: MUST_PASS_FIELD,
              label: "Must pass",
              type: "enum",
              single: true,
              operators: ["is"],
              choices: MUST_PASS_FILTER_CHOICES.map((choice) => choice.value),
              choiceLabels: MUST_PASS_CHOICE_LABELS,
            },
          ]
        : []),
      ...withServedLabels(pageData.fields || [], pageData.levelLabels),
    ],
    [
      showProofStates,
      namedSuites,
      versioningEnabled,
      pageData.fields,
      pageData.levelLabels,
    ],
  );
  // The editor offers every noise bed the backend serves, not only the ones the suite already uses.
  const noiseOptions = useMemo(
    () => pageData.scenarioEditing?.noise_choices ?? [],
    [pageData.scenarioEditing],
  );

  const fieldTypes = useMemo(
    () => Object.fromEntries(filterFields.map((f) => [f.value, f.type])),
    [filterFields],
  );

  const filterCount = Object.values(filters).reduce(
    (sum, arr) => sum + (Array.isArray(arr) ? arr.length : 0),
    0,
  );

  // Filter output arrives from the shared FilterPanel as { field: [values] }
  // (Basic tab, with a `<field>_not` key for an "Is not" row) or as
  // [{ field, operator, value }] (Query tab). Flatten both to the
  // { field: [values] } shape the predicate below reads.
  const applyFilters = (result) => {
    resetView();
    if (!result) {
      setFilters({});
      return;
    }
    if (Array.isArray(result)) {
      const flat = {};
      result.forEach((r) => {
        const values = Array.isArray(r.value)
          ? r.value
          : r.value != null
            ? [r.value]
            : [];
        if (!values.length) return;
        const key = filterKeyOf(r, fieldTypes[r.field], true);
        flat[key] = [...(flat[key] || []), ...values];
      });
      // The Query tab can add State twice; the last pick counts.
      if (flat[STATE_FIELD]) flat[STATE_FIELD] = flat[STATE_FIELD].slice(-1);
      setFilters(flat);
    } else {
      setFilters(result);
    }
  };

  // Only versioned environments carry lifecycle counts; unversioned ones show no line and no State filter.
  const countsText = isBenchmark
    ? "Graded by the benchmark"
    : countsLine(pageData.proofCounts);
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  // The rows a running validation is proving read Validating.
  const { data: runningValidation } = useRunningScenarioValidation(
    versioningEnabled && showProofStates ? env?.id : null,
  );
  // Every scenario not archived, which is what Re-prove all proves again.
  const reproveCount = pageData.proofCounts
    ? (pageData.proofCounts.proved ?? 0) +
      (pageData.proofCounts.kept_as_written ?? 0) +
      (pageData.proofCounts.not_proved ?? 0)
    : 0;
  const hiddenCount = hiddenGroupIds.length;
  // Each group's total from every page seen for this list, so a hidden group
  // still counts on a page where none of its rows land.
  const totalsKey = JSON.stringify([query, listFilters, groupBy]);
  if (groupTotals.current.key !== totalsKey)
    groupTotals.current = { key: totalsKey, totals: {} };
  if (!pageData.loading && !pageData.switching)
    (pageData.pageGroups || []).forEach((group) => {
      groupTotals.current.totals[group.id] = group.totalInGroup ?? 0;
    });
  // shortcut: a row in several hidden list-field groups (sub-goals, tags) is subtracted once per group; exact needs a server count.
  const shownAfterHiding = Math.max(
    0,
    (pageData.total ?? 0) -
      hiddenGroupIds.reduce(
        (sum, id) => sum + (groupTotals.current.totals[id] ?? 0),
        0,
      ),
  );
  const hasSearchOrFilters = query.length > 0 || filterCount > 0;
  const showingArchived = filters[STATE_FIELD]?.[0] === ARCHIVED_LABEL;
  const toggleArchived = () => {
    setFilters(
      showingArchived
        ? fieldFilters
        : { ...fieldFilters, [STATE_FIELD]: [ARCHIVED_LABEL] },
    );
    resetView();
  };
  const clearFilters = () => {
    setQuery("");
    setFilters({});
    setHiddenGroupIds([]);
    resetView();
  };

  // Surface an amend's receipts: a refusal (a field that is proved, not
  // described) wins the message with its `why`; otherwise the success label.
  const surfaceReceipts = (data, successLabel) => {
    const refused = (data?.receipts || []).filter(
      (r) => r.outcome === "refused",
    );
    if (refused.length) {
      enqueueSnackbar(refused[0].why || `${refused.length} change(s) refused`, {
        variant: "warning",
        autoHideDuration: 8000,
      });
      return;
    }
    // With versioning on the edit waits in the unsaved changes; a null draft
    // means the edit undid them.
    const label = data?.draft ? DRAFTS_COPY.addedToDraft : successLabel;
    enqueueSnackbar(label, { variant: "success", autoHideDuration: 4000 });
  };

  // Row trash → confirm, then drop that one scenario by name.
  const removeScenario = (id) => {
    const name = pageData.rows.find((r) => r.id === id)?.name;
    if (!name) return;
    setPendingDelete({ count: 1, resolve: async () => [name] });
  };

  // Resolve the selection against the current filter, server-side. The
  // selection holds row ids; `pick` projects each taken row.
  const resolveSelection = (pick) =>
    resolveScenarioSelection(env?.id, {
      search: query,
      filters: listFilters,
      mode: sel.mode,
      marked: sel.idList,
      pick,
    });

  // The selection as the run reads it, by scenario key: every scenario but the unticked ones when the whole
  // unfiltered list is picked (so any number runs), else the picked keys. Rows only the unsaved changes add have
  // nothing saved to run.
  const resolvePick = async () => {
    if (sel.mode === "all" && !hasSearchOrFilters)
      return pickFromRows(await readTableRows(env?.id), sel);
    return {
      keys: (await resolveSelection(runnableScenarioKey)).filter(Boolean),
    };
  };

  // Run → start a run scoped to the selection × k. The run route reads
  // scenario keys, not row ids, so the selection is resolved to keys first.
  const handleRunSelected = async (k) => {
    let pick;
    try {
      pick = await resolvePick();
    } catch {
      enqueueSnackbar("Couldn't start the run. Try again", {
        variant: "error",
      });
      return;
    }
    if (pick.keys && !pick.keys.length) {
      enqueueSnackbar(DRAFTS_COPY.saveToRunSelected, { variant: "info" });
      return;
    }
    onStartRun?.(pick.keys, lockedRepeats ?? (k || trials), {
      exclude: pick.exclude,
    });
  };

  usePlanSelectionSync({
    envId: env?.id,
    selection: sel,
    selectionSig: `${sel.mode}:${sel.count}:${sel.idList.join(",")}`,
    filtered: hasSearchOrFilters,
    resolveFiltered: () => resolveSelection(runnableScenarioKey),
    planOpen: Boolean(runPlan),
    planKeys: runPlan?.keys,
    planExclude: runPlan?.exclude,
    onPlanKeysChange: onRunPlanKeysChange,
  });

  // Mirror the predicate selection into the workspace builder chat. include-mode
  // names the picked rows; all-mode can't enumerate the match cheaply, so it
  // publishes just the count and the chip reads "all N matching". Keyed on a
  // signature so it only fires on a real change.
  const selSig = `${sel.mode}:${sel.count}:${sel.idList.join(",")}`;
  useEffect(() => {
    if (sel.count === 0) {
      clearScenarioSelection();
      return;
    }
    if (sel.mode === "all") {
      publishScenarioSelection({
        ids: [],
        rows: [],
        count: sel.count,
        all: true,
      });
    } else {
      const rows = selected.filter((s) => sel.idList.includes(s.id));
      publishScenarioSelection({ ids: sel.idList, rows, count: sel.count });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selSig]);
  // Clear the bus on unmount so navigating off the tab doesn't leave a stale
  // "N selected" chip hanging in the chat.
  useEffect(() => () => clearScenarioSelection(), []);

  // Escape clears the selection, unless it is closing something on top
  // (drawer, editor, confirm) or the user is typing in a field.
  const overlayOpen =
    runDialogOpen ||
    !!openRow ||
    !!editing ||
    !!pendingDelete ||
    !!pendingBulkAction ||
    !!tagAnchor ||
    !!suiteAnchor ||
    tagsAndSuitesOpen ||
    historyOpen ||
    qualityReviewOpen ||
    addOpen ||
    !!importId;
  const clearSelection = sel.clear;
  const hasSelection = sel.count > 0;
  useEffect(() => {
    if (!hasSelection || overlayOpen) return undefined;
    const onKey = (e) => {
      if (e.key !== "Escape") return;
      const el = e.target;
      // Typing fields keep Escape; a just-ticked checkbox (which holds focus)
      // or radio does not.
      const typing =
        el?.isContentEditable ||
        ["TEXTAREA", "SELECT"].includes(el?.tagName) ||
        (el?.tagName === "INPUT" && !["checkbox", "radio"].includes(el.type));
      if (typing) return;
      clearSelection();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [hasSelection, overlayOpen, clearSelection]);

  const handleClickAway = (event) => {
    if (!hasSelection || overlayOpen) return;
    // The chat uses the checked rows. Cancel can unmount the run dialog before
    // this document listener fires, but the click's original path still includes it.
    const keepSelection = event
      .composedPath()
      .some((node) =>
        node.matches?.(
          "[data-builder-chat], [data-scenario-run-dialog], .MuiPopover-root, .MuiModal-root",
        ),
      );
    if (!keepSelection) clearSelection();
  };

  const canEditMustPass = Boolean(
    pageData.scenarioEditing?.editable_fields?.includes("must_pass"),
  );

  const selectedVisibleRows = useMemo(
    () => pageData.rows.filter((row) => sel.isSelected(row.id)),
    [pageData.rows, sel],
  );
  const allSelectedMustPass =
    selectedVisibleRows.length > 0 &&
    selectedVisibleRows.every((row) => Boolean(row.critical));

  const toggleRowMustPass = (row) => {
    if (!row?.name || editLocked || isArchived(row)) return;
    const nextMustPass = !row.critical;
    amend.mutate(
      {
        rework: false,
        changes: [
          {
            op: "set_field",
            scenario: row.name,
            field: "must_pass",
            value: nextMustPass,
          },
        ],
      },
      {
        onSuccess: (data) => {
          surfaceReceipts(
            data,
            nextMustPass ? "Marked as must-pass" : "Removed must-pass",
          );
          const refused = (data?.receipts || []).some(
            (receipt) => receipt.outcome === "refused",
          );
          if (!refused) {
            setOpenRow((prev) =>
              prev && prev.id === row.id
                ? {
                    ...prev,
                    critical: nextMustPass,
                    lifecycle: prev.lifecycle
                      ? { ...prev.lifecycle, must_pass: nextMustPass }
                      : prev.lifecycle,
                  }
                : prev,
            );
          }
        },
        onError: () =>
          enqueueSnackbar("Couldn't update must-pass. Try again", {
            variant: "error",
          }),
      },
    );
  };

  const surfaceValidationOutcome = (response, count) => {
    if (response?.state === VALIDATION_RESPONSE_STATE.READY) {
      enqueueSnackbar(LIFECYCLE_COPY.validate.nothing, { variant: "info" });
      return;
    }
    if (response?.state === VALIDATION_RESPONSE_STATE.UNAVAILABLE) {
      enqueueSnackbar(LIFECYCLE_COPY.validate.unavailable, {
        variant: "warning",
      });
      return;
    }
    enqueueSnackbar(LIFECYCLE_COPY.validate.progress(count), {
      variant: "success",
    });
  };

  const validateSingleRow = async (row) => {
    if (!env?.id || !row?.scenarioKey) return;
    try {
      const response = await validateMutation.mutateAsync({
        keys: [row.scenarioKey],
      });
      surfaceValidationOutcome(response, 1);
    } catch {
      enqueueSnackbar(LIFECYCLE_COPY.validate.startFailed, {
        variant: "error",
      });
    }
  };

  const validatableNotProvedCount =
    runningValidation?.to_prove ?? pageData.proofCounts?.not_proved ?? 0;

  const handleValidateNotProved = async () => {
    if (!env?.id || editLocked) return;
    try {
      const response = await validateMutation.mutateAsync({});
      surfaceValidationOutcome(response, validatableNotProvedCount);
    } catch {
      enqueueSnackbar(LIFECYCLE_COPY.validate.startFailed, {
        variant: "error",
      });
    }
  };

  const runSingleArchive = async (row, restore) => {
    if (!env?.id || !row?.scenarioKey) return;
    try {
      const result = await archiveMutation.mutateAsync({
        key: row.scenarioKey,
        restore,
      });
      setOpenRow((prev) =>
        prev && prev.id === row.id && result?.lifecycle
          ? { ...prev, lifecycle: result.lifecycle }
          : prev,
      );
      const held = restore && result?.live && !isRunnable(result.lifecycle);
      let message = LIFECYCLE_COPY.archive.archived;
      if (restore) {
        message = result?.live
          ? LIFECYCLE_COPY.archive.restoredLive
          : LIFECYCLE_COPY.archive.restoredDraft;
      }
      if (held) message = LIFECYCLE_COPY.archive.restoredHeld;
      enqueueSnackbar(message, { variant: held ? "warning" : "success" });
    } catch {
      enqueueSnackbar(
        restore
          ? LIFECYCLE_COPY.archive.restoreFailed
          : LIFECYCLE_COPY.archive.archiveFailed,
        { variant: "error" },
      );
    }
  };

  const archiveRowAction = (row) => {
    if (!env?.id || !row?.scenarioKey) return;
    if (isArchived(row)) {
      void runSingleArchive(row, true);
      return;
    }
    setPendingBulkAction({
      title: LIFECYCLE_COPY.archive.title,
      description: LIFECYCLE_COPY.archive.body,
      confirmLabel: LIFECYCLE_COPY.archive.action,
      confirmColor: "error",
      command: `archive scenario ${row.scenarioKey}`,
      run: () => runSingleArchive(row, false),
    });
  };

  // The scenario names a bulk delete targets. Names — not ids — because the
  // amend route resolves drops by name.
  const resolveSelectionNames = () => resolveSelection((r) => r.name);

  // Bulk delete → confirm, then one drop naming the whole selection.
  const bulkDelete = () => {
    if (sel.count === 0) return;
    setPendingDelete({ count: sel.count, resolve: resolveSelectionNames });
  };

  const openBulkMustPass = (nextValue) => {
    if (sel.count === 0) return;
    const count = sel.count;
    setPendingBulkAction({
      title: nextValue
        ? `Mark ${count} ${count === 1 ? "scenario" : "scenarios"} as must-pass?`
        : `Remove must-pass from ${count} ${count === 1 ? "scenario" : "scenarios"}?`,
      description: nextValue
        ? "Failures on must-pass scenarios block a release. Does not require re-proof."
        : "These scenarios will no longer block a release.",
      confirmLabel: nextValue
        ? `Mark must-pass · ${count}`
        : `Remove must-pass · ${count}`,
      command: `set must_pass=${String(nextValue)} on ${count} selected scenarios`,
      run: async () => {
        const names = await resolveSelectionNames();
        if (!names.length) return;
        const data = await amend.mutateAsync({
          rework: false,
          changes: names.map((scenario) => ({
            op: "set_field",
            scenario,
            field: "must_pass",
            value: nextValue,
          })),
        });
        sel.clear();
        surfaceReceipts(
          data,
          nextValue
            ? `${names.length} ${names.length === 1 ? "scenario" : "scenarios"} marked must-pass`
            : `Removed must-pass from ${names.length} ${names.length === 1 ? "scenario" : "scenarios"}`,
        );
      },
    });
  };

  const validateBlockedReason =
    sel.count > VALIDATE_KEYS_MAX
      ? `Select ${VALIDATE_KEYS_MAX} or fewer scenarios to validate at once.`
      : runningValidation?.job_id
        ? LIFECYCLE_COPY.validate.heldHint
        : undefined;

  const openBulkValidate = () => {
    if (sel.count === 0 || validateBlockedReason || !env?.id) return;
    const count = sel.count;
    setPendingBulkAction({
      title: `Validate ${count} ${count === 1 ? "scenario" : "scenarios"}?`,
      description:
        "Runs each proof in a test sandbox, no paid run. Save waits until it finishes.",
      confirmLabel: `Validate · ${count}`,
      command: `validate ${count} selected scenarios`,
      run: async () => {
        const keys = (await resolveSelection(runnableScenarioKey)).filter(
          Boolean,
        );
        if (!keys.length) {
          enqueueSnackbar(LIFECYCLE_COPY.validate.nothing, { variant: "info" });
          return;
        }
        const response = await validateMutation.mutateAsync({ keys });
        sel.clear();
        surfaceValidationOutcome(response, keys.length);
      },
    });
  };

  const openBulkArchive = () => {
    if (sel.count === 0 || !env?.id) return;
    if (sel.count > ARCHIVE_KEYS_MAX) {
      enqueueSnackbar(
        `Select ${ARCHIVE_KEYS_MAX} or fewer scenarios to archive at once.`,
        { variant: "warning" },
      );
      return;
    }
    const count = sel.count;
    setPendingBulkAction({
      title: `Archive ${count} ${count === 1 ? "scenario" : "scenarios"}?`,
      description:
        "Out of new runs · kept in history. Find archived scenarios with State: Archived.",
      confirmLabel: `Archive · ${count}`,
      confirmColor: "error",
      command: `archive ${count} selected ${count === 1 ? "scenario" : "scenarios"}`,
      run: async () => {
        const keys = (await resolveSelection(runnableScenarioKey)).filter(
          Boolean,
        );
        if (!keys.length) return;
        const result = await bulkArchiveMutation.mutateAsync({
          scenarioKeys: keys,
        });
        sel.clear();
        const archivedCountResult = result.archived.length;
        const skippedCount = result.skipped.length;
        const baseText = `Archived ${archivedCountResult} ${archivedCountResult === 1 ? "scenario" : "scenarios"}`;
        enqueueSnackbar(
          skippedCount > 0 ? `${baseText} (${skippedCount} skipped)` : baseText,
          { variant: skippedCount > 0 ? "warning" : "success" },
        );
      },
    });
  };

  const openBulkPromote = () => {
    if (sel.count === 0 || !env?.id) return;
    const count = sel.count;
    setPendingBulkAction({
      title: `Promote ${count} ${count === 1 ? "scenario" : "scenarios"} to regression?`,
      description:
        "Marks each scenario as must-pass and adds it to the Regression suite.",
      confirmLabel: `Promote · ${count}`,
      command: `promote ${count} selected ${count === 1 ? "scenario" : "scenarios"} to regression`,
      run: async () => {
        const selectedRows = await resolveSelection((row) => ({
          name: row.name,
          key: runnableScenarioKey(row),
          dropped: row?.draft_change === "dropped",
          archived: isArchived(row),
        }));
        const promotable = selectedRows.filter(
          (item) =>
            Boolean(item.name) &&
            Boolean(item.key) &&
            !item.dropped &&
            !item.archived,
        );
        if (!promotable.length) {
          enqueueSnackbar(
            "Save unsaved scenarios before promoting them to regression.",
            { variant: "info" },
          );
          return;
        }
        const regressionSuite = versioningEnabled
          ? namedSuites.find(
              (suite) =>
                suite.name.toLowerCase() ===
                REGRESSION_SUITE_NAME.toLowerCase(),
            )
          : null;
        const projectedKeys = new Set([
          ...(regressionSuite?.scenario_keys || []),
          ...promotable.map((item) => item.key),
        ]);
        if (
          promotable.length > NAMED_SUITE_KEYS_MAX ||
          (versioningEnabled && projectedKeys.size > NAMED_SUITE_KEYS_MAX)
        ) {
          enqueueSnackbar(
            `Regression suite can hold at most ${NAMED_SUITE_KEYS_MAX} scenarios. Select fewer scenarios and try again.`,
            { variant: "error" },
          );
          return;
        }
        const data = await amend.mutateAsync({
          rework: false,
          changes: promotable.map((item) => ({
            op: "set_field",
            scenario: item.name,
            field: "must_pass",
            value: true,
          })),
        });
        const receipts = data?.receipts || [];
        const refused = receipts.filter(
          (receipt) => receipt.outcome === "refused",
        );
        const refusedNames = new Set(
          refused.map((receipt) => receipt.scenario).filter(Boolean),
        );
        const accepted =
          refused.length > 0 && refusedNames.size === 0
            ? []
            : promotable.filter((item) => !refusedNames.has(item.name));
        const acceptedKeys = accepted.map((item) => item.key);
        if (acceptedKeys.length && versioningEnabled) {
          if (regressionSuite) {
            await updateNamedSuite.mutateAsync({
              suiteId: regressionSuite.id,
              add_keys: acceptedKeys,
            });
          } else {
            await createNamedSuite.mutateAsync({
              name: REGRESSION_SUITE_NAME,
              scenario_keys: acceptedKeys,
            });
          }
        }
        if (acceptedKeys.length > 0) {
          sel.clear();
        }
        surfaceReceipts(
          data,
          `Promoted ${accepted.length} ${accepted.length === 1 ? "scenario" : "scenarios"} to regression`,
        );
      },
    });
  };

  const handleSelectSuite = (suiteId) => {
    resetView();
    setFilters((prev) => {
      const next = { ...prev };
      if (!suiteId) {
        delete next[SUITE_FIELD];
      } else {
        next[SUITE_FIELD] = [suiteId];
      }
      return next;
    });
  };

  const pickLiveSuiteScenarioKey = (row) => {
    const key = runnableScenarioKey(row);
    if (!key || row?.draft_change === "dropped" || isArchived(row)) {
      return null;
    }
    return key;
  };

  const handleCreateSuiteFromBar = async (suiteName) => {
    if (!env?.id) return;
    let scenarioKeys = [];
    const fromSelectionOrFilter = sel.count > 0 || hasSearchOrFilters;
    if (sel.count > 0) {
      try {
        scenarioKeys = (
          await resolveSelection(pickLiveSuiteScenarioKey)
        ).filter(Boolean);
      } catch {
        enqueueSnackbar("Couldn't read selected scenarios. Try again", {
          variant: "error",
        });
        return;
      }
    } else if (hasSearchOrFilters) {
      try {
        scenarioKeys = (
          await resolveScenarioSelection(env.id, {
            search: query,
            filters: listFilters,
            mode: "all",
            pick: pickLiveSuiteScenarioKey,
          })
        ).filter(Boolean);
      } catch {
        enqueueSnackbar("Couldn't read matching scenarios. Try again", {
          variant: "error",
        });
        return;
      }
    }
    if (fromSelectionOrFilter && scenarioKeys.length === 0) {
      enqueueSnackbar(
        "Only saved, non-archived scenarios can be added to a suite.",
        { variant: "info" },
      );
      return;
    }
    createNamedSuite.mutate(
      { name: suiteName, scenario_keys: scenarioKeys },
      {
        onSuccess: (created) => {
          sel.clear();
          const addedCount = created.scenario_keys.length;
          enqueueSnackbar(
            `${addedCount} ${addedCount === 1 ? "scenario" : "scenarios"} added to ${created.name}.`,
            {
              variant: "success",
              action: (snackbarKey) => (
                <Button
                  size="small"
                  variant="outlined"
                  color="inherit"
                  onClick={() => {
                    closeSnackbar(snackbarKey);
                    handleSelectSuite(created.id);
                  }}
                >
                  View suite
                </Button>
              ),
            },
          );
        },
        onError: () =>
          enqueueSnackbar("Couldn't create suite. Try again", {
            variant: "error",
          }),
      },
    );
  };

  const handlePinLatestSuite = (suite, behindKeys) => {
    if (!behindKeys.length) return;
    updateNamedSuite.mutate(
      { suiteId: suite.id, pin_latest_keys: behindKeys },
      {
        onSuccess: () =>
          enqueueSnackbar(`Updated ${suite.name} to latest revisions`, {
            variant: "success",
          }),
        onError: () =>
          enqueueSnackbar("Couldn't update suite. Try again", {
            variant: "error",
          }),
      },
    );
  };

  const handleRunSuite = async (suite) => {
    if (!suite.scenario_keys.length || !onStartRun || !env?.id) return;
    let runnableKeys;
    try {
      runnableKeys = (
        await resolveScenarioSelection(env.id, {
          search: "",
          filters: { named_suite_id: suite.id },
          mode: "all",
          pick: (row) => {
            const key = runnableScenarioKey(row);
            if (!key || row?.draft_change === "dropped" || isArchived(row)) {
              return null;
            }
            return key;
          },
        })
      ).filter(Boolean);
    } catch {
      enqueueSnackbar("Couldn't start the run. Try again", {
        variant: "error",
      });
      return;
    }
    const suiteKeySet = new Set(suite.scenario_keys);
    const keysToRun = Array.from(
      new Set(runnableKeys.filter((key) => suiteKeySet.has(key))),
    );
    if (!keysToRun.length) {
      enqueueSnackbar(
        `No runnable scenarios in ${suite.name}. Restore archived scenarios or save unsaved drafts first.`,
        { variant: "info" },
      );
      return;
    }
    onStartRun(keysToRun, trials);
  };

  const handleFilterNotProved = () => {
    resetView();
    setFilters((prev) => ({
      ...prev,
      [STATE_FIELD]: [NOT_PROVED_FILTER_LABEL],
    }));
  };

  const handleToggleMustPassFilter = () => {
    resetView();
    setFilters((prev) => {
      const next = { ...prev };
      if (mustPassFilterActive) {
        delete next[MUST_PASS_FIELD];
      } else {
        next[MUST_PASS_FIELD] = [MUST_PASS_FILTER_VALUE.TRUE];
      }
      return next;
    });
  };

  const qualityReviewItems = useMemo(
    () =>
      pageData.rows
        .filter((row) => Boolean(row.scenarioKey))
        .map((row) => ({
          scenarioKey: row.scenarioKey,
          name: row.name || row.title || row.scenarioKey,
          useCase: row.useCase ?? null,
          instruction: row.situation ?? null,
          tests: row.expected ?? null,
          qualityReview: row.qualityReview ?? null,
        })),
    [pageData.rows],
  );

  const suiteQualityReviewCounts = suiteQuery.data?.qualityReviewCounts ?? null;

  const qualityReviewSummary = useMemo(() => {
    if (!versioningEnabled) return null;
    return buildQualityReviewSummary({
      counts: suiteQualityReviewCounts,
      items: qualityReviewItems,
      totalScenarioCount: suiteTotal || pageData.total,
    });
  }, [
    versioningEnabled,
    suiteQualityReviewCounts,
    qualityReviewItems,
    suiteTotal,
    pageData.total,
  ]);

  const suiteTagCounts = useMemo(() => {
    const tagField = (suiteQuery.data?.fields ?? []).find(
      (field) => field.value === TAGS_FIELD,
    );
    return tagField?.counts ?? {};
  }, [suiteQuery.data?.fields]);

  const managedTags = useMemo(
    () =>
      (environmentTagsQuery.data ?? []).map((tagName) => ({
        id: tagName,
        name: tagName,
        count: suiteTagCounts[tagName] ?? 0,
      })),
    [environmentTagsQuery.data, suiteTagCounts],
  );

  const handleDeleteTagAcrossEnvironment = async (tagId) => {
    if (!env?.id) return;
    let taggedKeys;
    try {
      const activeKeys = await resolveScenarioSelection(env.id, {
        filters: { [TAGS_FIELD]: [tagId] },
        mode: "all",
        pick: runnableScenarioKey,
      });
      const archivedKeys = hasStates
        ? await resolveScenarioSelection(env.id, {
            filters: {
              [TAGS_FIELD]: [tagId],
              lifecycle: LIFECYCLE_STATE.ARCHIVED,
            },
            mode: "all",
            pick: runnableScenarioKey,
          })
        : [];
      taggedKeys = [
        ...new Set([...activeKeys, ...archivedKeys].filter(Boolean)),
      ];
    } catch {
      enqueueSnackbar("Couldn't remove tag. Try again", { variant: "error" });
      return;
    }
    if (!taggedKeys.length) return;
    changeScenarioTags.mutate(
      {
        scenarioKeys: taggedKeys,
        add: [],
        remove: [tagId],
      },
      {
        onSuccess: () =>
          enqueueSnackbar(`Removed tag ${tagId}`, { variant: "success" }),
        onError: () =>
          enqueueSnackbar("Couldn't remove tag. Try again", {
            variant: "error",
          }),
      },
    );
  };

  const closeQualityReview = () => {
    setQualityReviewOpen(false);
    setQualityError(null);
  };

  // Rows save side by side and a mutation only follows its latest call, so a failure is kept here.
  const handleUpdateQualityReview = async ({ scenarioKey, status, note }) => {
    setSavingQualityKey(scenarioKey);
    setQualityError(null);
    try {
      await setQualityReview.mutateAsync({ scenarioKey, status, note });
    } catch {
      setQualityError("Couldn't save quality review. Try again.");
    } finally {
      setSavingQualityKey(null);
    }
  };

  const confirmBulkAction = async () => {
    const action = pendingBulkAction;
    setPendingBulkAction(null);
    if (!action) return;
    try {
      await action.run();
    } catch {
      enqueueSnackbar("Couldn't complete the action. Try again", {
        variant: "error",
      });
    }
  };

  // Run the confirmed delete: resolve the names, then a single amend `drop`.
  const confirmDelete = async () => {
    const pending = pendingDelete;
    setPendingDelete(null);
    if (!pending) return;
    let names;
    try {
      names = await pending.resolve();
    } catch {
      enqueueSnackbar("Couldn't delete. Try again", { variant: "error" });
      return;
    }
    if (!names.length) return;
    amend.mutate(
      { rework: true, changes: [{ op: "drop", scenarios: names }] },
      {
        onSuccess: (data) => {
          sel.reset();
          surfaceReceipts(
            data,
            names.length === 1
              ? "Deleted 1 scenario"
              : `Deleted ${names.length} scenarios`,
          );
        },
        onError: (error) =>
          enqueueSnackbar(refusalText(error, "Couldn't delete. Try again"), {
            variant: "error",
          }),
      },
    );
  };

  // Edits route through the amend route as set_field / set_persona ops (the
  // editor emits only the changed writable fields). A refused receipt surfaces
  // its `why`; a success invalidates the list + coverage so the row updates.
  // Resolves to { refused, failed } so the editor can stay open on a refusal.
  const saveScenario = async ({ changes, rework }) => {
    try {
      const data = await amend.mutateAsync({ rework, changes });
      surfaceReceipts(data, "Saved");
      const refused = (data?.receipts || []).filter(
        (one) => one.outcome === "refused",
      );
      return { refused, failed: false };
    } catch (error) {
      const message = refusalText(error, "Couldn't save. Try again");
      enqueueSnackbar(message, { variant: "error" });
      return { refused: [], failed: true, error: message };
    }
  };

  return (
    // The tab's height: the toolbar keeps its size and the table's box fills the
    // rest, scrolling on its own. It never drops below a few rows; on a short
    // panel the panel scrolls instead.
    <Box
      sx={{ p: 2, height: "100%", display: "flex", flexDirection: "column" }}
    >
      {activeBlockedHandoff ? (
        <BlockedHandoffAlert
          handoff={activeBlockedHandoff}
          buildStatus={env?.buildStatus}
          lockReason={addLockReason}
          onOpenOverview={
            onOpenOverview
              ? () => {
                  setBlockedHandoff(null);
                  onOpenOverview();
                }
              : undefined
          }
          onDismiss={() => setBlockedHandoff(null)}
        />
      ) : null}
      {loadFailed && !pageData.rows.length ? (
        <EmptyState
          icon="solar:danger-triangle-linear"
          title="Couldn't load scenarios"
          body="Something went wrong loading this environment's scenarios. Try again."
        />
      ) : !hasScenarios ? (
        <RoutePlaceholder
          onAdd={() => setAdding(true)}
          lockReason={addLockReason}
        />
      ) : (
        <ClickAwayListener onClickAway={handleClickAway}>
          <Box
            role="presentation"
            sx={{
              flex: 1,
              minHeight: 320,
              minWidth: 0,
              display: "flex",
              flexDirection: "column",
            }}
          >
            {loadFailed && (
              <Alert
                severity="error"
                sx={{ mb: 2, flexShrink: 0 }}
                action={
                  <Button variant="outlined" color="inherit" size="small" onClick={retryLoad}>
                    Retry
                  </Button>
                }
              >
                Couldn&apos;t refresh the scenarios. Showing the last loaded
                list.
              </Alert>
            )}
            {editHint && (
              <Alert
                severity="info"
                sx={{ mb: 2, typography: "s3", flexShrink: 0 }}
              >
                {editHint}
              </Alert>
            )}
            {/* The bulk-action bar covers the toolbar's row while a selection is
                active. Both sit in one grid cell, the toolbar staying mounted
                underneath, so the row keeps the toolbar's height (no shift when
                selecting) and only grows when the bar needs more, never
                clipping its buttons. Clearing the selection reveals the toolbar. */}
            <Box
              sx={{
                display: "grid",
                flexShrink: 0,
                "& > *": { gridArea: "1 / 1", minWidth: 0 },
              }}
            >
              <Box
                aria-hidden={!rowsLocked && sel.count > 0 ? true : undefined}
              >
                <ScenarioToolbar
                  query={query}
                  onQueryChange={handleQueryChange}
                  view={view}
                  onViewChange={setView}
                  rowHeight={rowHeight}
                  onRowHeightChange={setRowHeight}
                  groupBy={activeGroupBy}
                  onGroupByChange={setGroupBy}
                  groupings={pageData.groupings}
                  filterFields={filterFields}
                  filters={filters}
                  onApplyFilters={applyFilters}
                  filterCount={filterCount}
                  actions={
                    <>
                      {env?.id &&
                        (versioningEnabled || namedSuites.length > 0) && (
                          <Button
                            size="small"
                            variant="outlined"
                            color="inherit"
                            onClick={() => setTagsAndSuitesOpen(true)}
                            startIcon={
                              <Iconify icon="solar:folder-linear" width={13} />
                            }
                            sx={{
                              ...scenarioToolbarButtonSx,
                              [SCENARIO_TOOLBAR_COMPACT]: { px: 0.75 },
                            }}
                          >
                            Suites
                          </Button>
                        )}
                      <CoverageMatrix
                        jobId={env?.id}
                        search={query}
                        filters={fieldFilters}
                        versioned={versioningEnabled}
                      />
                      {env?.id && versioningEnabled && (
                        <Tooltip arrow title="Scenario history">
                          <Button
                            size="small"
                            variant="outlined"
                            color="inherit"
                            aria-label="History"
                            onClick={() => setHistoryOpen((was) => !was)}
                            sx={{
                              ...scenarioToolbarButtonSx,
                              minWidth: 28,
                              px: 0,
                              ...(historyOpen
                                ? {
                                    borderColor: "text.primary",
                                    bgcolor: "action.selected",
                                    color: "text.primary",
                                  }
                                : { color: "text.secondary" }),
                            }}
                          >
                            <Iconify icon="solar:history-linear" width={14} />
                          </Button>
                        </Tooltip>
                      )}
                      {env?.id &&
                        (versioningEnabled || draftImports.length > 0) && (
                          <NeedsReviewMenu
                            notProvedCount={
                              showProofStates
                                ? pageData.proofCounts?.not_proved ?? 0
                                : 0
                            }
                            validatableCount={validatableNotProvedCount}
                            validating={Boolean(runningValidation?.job_id)}
                            onReviewNotProved={handleFilterNotProved}
                            onValidateNotProved={
                              versioningEnabled && !editLocked && !isBenchmark
                                ? () => void handleValidateNotProved()
                                : undefined
                            }
                            draftImports={draftImports}
                            onResumeDraftImport={resumeImport}
                            qualityReviewSummary={qualityReviewSummary}
                            envVersionLabel={envVersionLabel}
                            onOpenQualityReview={() =>
                              setQualityReviewOpen(true)
                            }
                          />
                        )}
                    </>
                  }
                  rightAction={
                    <AddButton
                      onClick={() => setAdding(true)}
                      contained
                      lockReason={addLockReason}
                    />
                  }
                />
              </Box>
              {!rowsLocked && sel.count > 0 && (
                <Box
                  sx={{
                    // No padding here: SelectionBar carries the toolbar's own
                    // insets, so its controls land on the toolbar's edges.
                    zIndex: 2,
                    display: "flex",
                    alignItems: "flex-start",
                    bgcolor: "background.paper",
                  }}
                >
                  <Box sx={{ flex: 1, minWidth: 0 }}>
                    <SelectionBar
                      count={sel.count}
                      onDelete={editHint ? undefined : bulkDelete}
                      deleteBlockedReason={
                        showingArchived
                          ? SCENARIOS_COPY.deleteArchived
                          : undefined
                      }
                      onClear={sel.clear}
                      onTag={
                        held || benchmarkLocked || !env?.id
                          ? undefined
                          : setTagAnchor
                      }
                      onBulkMustPass={
                        editLocked || !canEditMustPass || showingArchived
                          ? undefined
                          : openBulkMustPass
                      }
                      allMustPass={allSelectedMustPass}
                      onBulkValidate={
                        editLocked ||
                        isBenchmark ||
                        !pageData.proofCounts ||
                        showingArchived
                          ? undefined
                          : openBulkValidate
                      }
                      validateBlockedReason={validateBlockedReason}
                      onSuite={
                        editLocked || !versioningEnabled || !env?.id
                          ? undefined
                          : setSuiteAnchor
                      }
                      onArchive={
                        editLocked || !pageData.proofCounts || showingArchived
                          ? undefined
                          : openBulkArchive
                      }
                      onPromote={
                        editLocked || !canEditMustPass || showingArchived
                          ? undefined
                          : openBulkPromote
                      }
                      onEditInChat={
                        editLocked ? undefined : () => focusBuilderChat()
                      }
                      onRun={
                        canRun && onStartRun ? handleRunSelected : undefined
                      }
                      runBlockedReason={
                        onStartRun && !canRun ? runBlockedReason : undefined
                      }
                      trials={lockedRepeats ?? trials}
                      lockedRepeats={lockedRepeats}
                      onTrialsChange={
                        lockedRepeats || trialsInPlan ? undefined : setTrials
                      }
                      composition={env?.composition}
                      matching={{
                        mode: sel.mode,
                        total: pageData.total,
                        pageCount: pageData.pageIds.length,
                        onSelectAll: sel.selectAllMatching,
                      }}
                    />
                    {env?.id && (
                      <>
                        <BulkTagMenu
                          envId={env.id}
                          anchorEl={tagAnchor}
                          onClose={() => setTagAnchor(null)}
                          count={sel.count}
                          resolveRows={() =>
                            resolveSelection((row) => ({
                              key: runnableScenarioKey(row),
                              tags: Array.isArray(row.tags) ? row.tags : [],
                            }))
                          }
                          onDone={() => {
                            setTagAnchor(null);
                            sel.reset();
                          }}
                        />
                        <BulkSuitePopover
                          envId={env.id}
                          anchorEl={suiteAnchor}
                          suites={namedSuites}
                          loading={namedSuitesQuery.isLoading}
                          count={sel.count}
                          resolveKeys={() =>
                            resolveSelection(runnableScenarioKey)
                          }
                          onSelectSuite={handleSelectSuite}
                          onClose={() => setSuiteAnchor(null)}
                          onDone={() => {
                            setSuiteAnchor(null);
                            sel.reset();
                          }}
                        />
                      </>
                    )}
                  </Box>
                </Box>
              )}
            </Box>

            <Collapse
              in={Boolean(runningValidation?.job_id)}
              timeout={reduceMotion ? 0 : undefined}
              unmountOnExit
              sx={{ flexShrink: 0 }}
            >
              <Stack
                role="status"
                direction="row"
                alignItems="center"
                spacing={1}
                data-testid="validating-line"
                sx={{ pb: 1 }}
              >
                <Iconify
                  icon="solar:hourglass-line-linear"
                  width={14}
                  sx={{ color: "text.secondary", flexShrink: 0 }}
                />
                <Typography sx={{ typography: "s1", color: "text.secondary" }}>
                  {LIFECYCLE_COPY.validate.runningLine(
                    runningValidation?.scenario_keys?.length ||
                      runningValidation?.to_prove,
                  )}
                </Typography>
              </Stack>
            </Collapse>
            {env?.id && (versioningEnabled || namedSuites.length > 0) && (
              <GroupsBar
                suites={namedSuites}
                totalCount={suiteTotal || pageData.total}
                activeSuiteId={activeSuiteId}
                onSelect={handleSelectSuite}
                onCreate={(name) => void handleCreateSuiteFromBar(name)}
                onPinLatest={handlePinLatestSuite}
                onRunSuite={canRun && onStartRun ? handleRunSuite : undefined}
                selectedCount={sel.count}
                filteredCount={hasSearchOrFilters ? pageData.total : 0}
                readOnly={editLocked}
                creating={createNamedSuite.isPending}
              />
            )}
            <MustPassProtectionBar
              envId={env?.id}
              suiteTotal={suiteTotal || pageData.total}
              mustPassSummary={
                pageData.mustPassSummary ??
                (mustPassCount > 0
                  ? { total: mustPassCount, not_protected: 0, failing_now: 0 }
                  : null)
              }
              countsText={countsText}
              archivedCount={archivedCount}
              showingArchived={showingArchived}
              onToggleArchived={toggleArchived}
              mustPassFilterActive={mustPassFilterActive}
              onToggleMustPassFilter={handleToggleMustPassFilter}
              onFilterNotProved={
                showProofStates ? handleFilterNotProved : undefined
              }
              showValidateControls={Boolean(
                !isBenchmark &&
                  versioningEnabled &&
                  !rowsLocked &&
                  env?.id &&
                  pageData.proofCounts,
              )}
              reproveCount={reproveCount}
            />
            {!isBenchmark && !rowsLocked && env?.id && !versioningEnabled && (
              <Typography
                sx={{ typography: "s3", color: "text.secondary", pb: 1 }}
              >
                Validating scenarios requires environment versioning.
              </Typography>
            )}

            {/* The table's own bordered box, its edges on the toolbar's. */}
            <Box
              sx={{
                flex: 1,
                minHeight: 0,
                display: "flex",
                flexDirection: "column",
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "8px",
                overflow: "hidden",
              }}
            >
              {!editLocked && evidenceEnvId ? (
                <DraftImports envId={evidenceEnvId} onResume={resumeImport} />
              ) : null}
              <PagedScenarioViews
                pageData={pageData}
                selection={sel}
                env={env}
                view={view}
                hiddenGroupIds={hiddenGroupIds}
                onHideGroup={toggleGroupHidden}
                onEdit={setEditing}
                onRemove={removeScenario}
                onOpen={setOpenRow}
                onToggleMustPass={
                  canEditMustPass ? toggleRowMustPass : undefined
                }
                onValidateRow={
                  !isBenchmark && pageData.proofCounts
                    ? validateSingleRow
                    : undefined
                }
                onArchiveRow={
                  pageData.proofCounts ? archiveRowAction : undefined
                }
                onFilterNotProved={
                  showProofStates ? handleFilterNotProved : undefined
                }
                mustPassDisabled={amend.isPending}
                page={pageData.displayedPage}
                onPageChange={setPage}
                query={query}
                filters={listFilters}
                suiteHasBatches={Boolean(
                  suiteQuery.data?.rows?.some((row) => Boolean(row.batch)),
                )}
                isValidating={(row) => isBeingValidated(row, runningValidation)}
                groupBy={activeGroupBy}
                locked={rowsLocked}
                editLocked={editLocked}
                lockTooltip={rowsLockTooltip}
                rowHeight={rowHeight}
                readout={
                  hasSearchOrFilters || hiddenCount > 0
                    ? {
                        shown: shownAfterHiding,
                        total: suiteTotal,
                        hiddenCount,
                        onShowAll: () => setHiddenGroupIds([]),
                        onClear: hasSearchOrFilters ? clearFilters : undefined,
                      }
                    : undefined
                }
              />
            </Box>
          </Box>
        </ClickAwayListener>
      )}

      {importId && evidenceEnvId ? (
        <EvidenceReviewDrawer
          envId={evidenceEnvId}
          importId={importId}
          open
          onClose={closeImport}
        />
      ) : null}
      <AddScenariosDrawer
        open={addOpen}
        onClose={() => closeAdding()}
        env={env}
        onImported={closeAdding}
        resumeImportId={resumeId}
      />
      <ScenarioDrawer
        envId={env?.id}
        worldSurface={env?.worldSurface || null}
        isBenchmark={isBenchmark}
        onLifecycleChange={(lifecycle) =>
          setOpenRow((prev) =>
            prev && lifecycle ? { ...prev, lifecycle } : prev,
          )
        }
        row={drawerRow}
        onClose={() => setOpenRow(null)}
        onEdit={(row) => {
          setOpenRow(null);
          setEditing(row);
        }}
        onRemove={
          !editLocked
            ? (id) => {
                setOpenRow(null);
                removeScenario(id);
              }
            : undefined
        }
        onToggleMustPass={canEditMustPass ? toggleRowMustPass : undefined}
        mustPassDisabled={amend.isPending}
        locked={editLocked}
        versioned={versioningEnabled}
        testConditions={
          !!pageData.scenarioEditing?.editable_fields?.includes("faults")
        }
      />
      <ScenarioEditor
        open={!!editing}
        onClose={() => setEditing(null)}
        row={editing}
        onSave={saveScenario}
        saveBlocked={amend.isPending}
        scenarioEditing={pageData.scenarioEditing}
        noiseOptions={noiseOptions}
        levelLabels={pageData.levelLabels}
        env={env}
        privateFields={pageData.privateFields}
      />
      <BulkActionConfirmDialog
        open={!!pendingDelete}
        onClose={() => setPendingDelete(null)}
        title="Delete scenarios?"
        description={
          pendingDelete?.count === 1
            ? "This scenario will be permanently removed. This can't be undone."
            : `${pendingDelete?.count ?? 0} scenarios will be permanently removed. This can't be undone.`
        }
        confirmLabel={
          pendingDelete?.count && pendingDelete.count > 1
            ? `Delete · ${pendingDelete.count}`
            : "Delete"
        }
        confirmColor="error"
        command={
          pendingDelete?.count
            ? `delete ${pendingDelete.count} selected ${pendingDelete.count === 1 ? "scenario" : "scenarios"}`
            : undefined
        }
        onConfirm={confirmDelete}
      />
      <BulkActionConfirmDialog
        open={!!pendingBulkAction}
        onClose={() => setPendingBulkAction(null)}
        title={pendingBulkAction?.title || ""}
        description={pendingBulkAction?.description || ""}
        confirmLabel={pendingBulkAction?.confirmLabel || "Confirm"}
        confirmColor={pendingBulkAction?.confirmColor || "primary"}
        command={pendingBulkAction?.command}
        onConfirm={confirmBulkAction}
      />
      {env?.id && (
        <>
          <TagsAndSuitesDrawer
            open={tagsAndSuitesOpen}
            onClose={() => setTagsAndSuitesOpen(false)}
            suites={namedSuites}
            tags={managedTags}
            readOnly={editLocked}
            busy={
              createNamedSuite.isPending ||
              updateNamedSuite.isPending ||
              deleteNamedSuite.isPending ||
              changeScenarioTags.isPending
            }
            onCreateSuite={({ name, description }) =>
              createNamedSuite
                .mutateAsync({ name, description, scenario_keys: [] })
                .then(
                  () => true,
                  () => {
                    enqueueSnackbar("Couldn't create suite. Try again", {
                      variant: "error",
                    });
                    return false;
                  },
                )
            }
            onRenameSuite={(suiteId, name) =>
              updateNamedSuite.mutate(
                { suiteId, name },
                {
                  onError: () =>
                    enqueueSnackbar("Couldn't rename suite. Try again", {
                      variant: "error",
                    }),
                },
              )
            }
            onDeleteSuite={(suiteId) =>
              deleteNamedSuite.mutate(
                { suiteId },
                {
                  onError: () =>
                    enqueueSnackbar("Couldn't delete suite. Try again", {
                      variant: "error",
                    }),
                },
              )
            }
            onPinLatestSuite={(suiteId, behindKeys) =>
              updateNamedSuite.mutate(
                {
                  suiteId,
                  pin_latest_keys: behindKeys,
                },
                {
                  onError: () =>
                    enqueueSnackbar("Couldn't update suite. Try again", {
                      variant: "error",
                    }),
                },
              )
            }
            onShowSuite={handleSelectSuite}
            onDeleteTag={(tagId) =>
              void handleDeleteTagAcrossEnvironment(tagId)
            }
          />
          <ScenarioHistoryDrawer
            envId={env.id}
            open={historyOpen}
            onClose={() => setHistoryOpen(false)}
            scenarioCount={suiteTotal || pageData.total}
            batchCount={
              activeGroupBy === "batch" &&
              Object.keys(pageData.groupCountsByKey || {}).length > 0
                ? Object.keys(pageData.groupCountsByKey).length
                : pageData.rows.some((row) => Boolean(row.batch))
                  ? groupScenariosByBatch(pageData.rows).length
                  : undefined
            }
          />
          <QualityReviewDrawer
            open={qualityReviewOpen}
            onClose={closeQualityReview}
            items={qualityReviewItems}
            totalScenarioCount={suiteTotal || pageData.total}
            qualityReviewCounts={suiteQualityReviewCounts}
            locked={editLocked}
            savingScenarioKey={savingQualityKey}
            errorMessage={qualityError}
            onUpdateReview={(payload) =>
              void handleUpdateQualityReview(payload)
            }
            onOpenScenario={(scenarioKey) => {
              const target = pageData.rows.find(
                (row) => row.scenarioKey === scenarioKey,
              );
              if (target) {
                closeQualityReview();
                setOpenRow(target);
              }
            }}
          />
        </>
      )}
    </Box>
  );
}

ScenariosStep.propTypes = {
  lockReason: PropTypes.string,
  env: ENV_SHAPE.isRequired,
  envState: ENV_STATE_SHAPE.isRequired,
  locked: PropTypes.bool,
  // Starts a run scoped to the selected scenarios × trials — (ids, trials).
  onStartRun: PropTypes.func,
  runDialogOpen: PropTypes.bool,
  // The open run plan, null while it is closed; its keys are undefined while it runs every scenario.
  // The open run plan's pick: only keys, or every scenario but exclude.
  runPlan: PropTypes.shape({
    keys: PropTypes.arrayOf(PropTypes.string),
    exclude: PropTypes.arrayOf(PropTypes.string),
  }),
  // Runs open the run plan, which sets trials; the selection bar has no picker of its own.
  trialsInPlan: PropTypes.bool,
  // (keys) when the table's pick changes while the run plan is open.
  onRunPlanKeysChange: PropTypes.func,
  // Whether the env is runnable; gates the selection bar's Run button.
  canRun: PropTypes.bool,
  // Why it can't run yet; Run shows disabled with this instead of hiding.
  runBlockedReason: PropTypes.string,
  // Navigates to the environment's Overview tab (e.g. from a blocked hand-off alert).
  onOpenOverview: PropTypes.func,
};
