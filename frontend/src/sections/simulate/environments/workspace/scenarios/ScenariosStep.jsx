import { useEffect, useMemo, useState } from "react";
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
import { useSearchParams } from "react-router-dom";

import Iconify from "src/components/iconify";
import { filterKeyOf } from "src/components/filter-panel/filterKeys";
import CustomTooltip from "src/components/tooltip";
import { ConfirmDialog } from "src/components/custom-dialog";
import {
  resolveScenarioSelection,
  runnableScenarioKey,
} from "src/api/simulate-environments/scenarioSelection";
import { useAmendScenarios } from "src/api/simulate-environments/scenariosHooks";
import EmptyState from "../../components/EmptyState";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import ScenarioToolbar from "./ScenarioToolbar";
import SelectionBar from "./SelectionBar";
import CoverageMatrix from "./CoverageMatrix";
import AddScenariosDrawer from "./AddScenariosDrawer";
import ScenarioEditor from "./ScenarioEditor";
import ScenarioDrawer from "./ScenarioDrawer";
import EvidenceReviewDrawer from "../../evidence/EvidenceReviewDrawer";
import DraftImports from "../../evidence/DraftImports";
import { IMPORT_PARAM } from "../../evidence/evidence.constants";
import { ADD_PARAM, HANDOFF_PARAMS } from "../../evidence/sourcePanel";
import PropTypes from "prop-types";
import {
  publishScenarioSelection,
  clearScenarioSelection,
} from "../../buildEnvironment/console/scenarioSelectionBus";
import {
  ARCHIVED_LABEL,
  LIFECYCLE_COPY,
  SCENARIOS_COPY,
} from "./scenarios.constants";
import { countsLine, isBeingValidated } from "./lifecycleView";
import ValidateScenariosButton from "./ValidateScenariosButton";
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
import { useDebounce } from "src/hooks/use-debounce";
import usePlanSelectionSync, {
  pickFromRows,
  readTableRows,
} from "./usePlanSelectionSync";
import useSelection from "./useSelection";
import PagedScenarioViews from "./PagedScenarioViews";
import BulkTagMenu from "./BulkTagMenu";

// A seeded-from-template env is read-only until forked; every mutating control
// carries this on its tooltip while locked.
// The Filter panel's own field for a scenario's state; the server's fields never use this name.
const STATE_FIELD = "lifecycle_state";
const LOCK_TOOLTIP = "Fork this environment to edit.";

// The add CTA. Rendered in two places (the toolbar when the list is populated, and
// the empty placeholder), so it lives here as one node. It opens the Add
// scenarios panel. A locked template or a Viewer gets it disabled, with the
// reason on a tooltip; the span keeps the tooltip firing over the disabled
// button.
// `short` is the toolbar form: the list it sits on says what gets added, so the
// visible label drops the noun and the accessible name keeps it.
function AddButton({ onClick, contained = false, lockReason, short = false }) {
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
          startIcon={<Iconify icon="solar:add-circle-linear" width={16} />}
        >
          {short ? SCENARIOS_COPY.addShortLabel : SCENARIOS_COPY.addLabel}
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
}) {
  // An evidence import opened from Observe or a dataset, or a transcript added
  // here, lands as `?import=`.
  const [searchParams, setSearchParams] = useSearchParams();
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
  const { enqueueSnackbar } = useSnackbar();
  const amend = useAmendScenarios(env?.id);
  const { canEdit } = useSimulationAccess();
  // A composition's suite is a sealed release; the amend route cannot change it, its chat can.
  const editHint = env?.composition ? SCENARIOS_COPY.compositionEditHint : null;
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
  const [query, setQuery] = useState("");
  const [filters, setFilters] = useState({});
  // State is picked by its label and sent as the list's `lifecycle` param, which only the list takes.
  const { listFilters, fieldFilters } = useMemo(() => {
    const { [STATE_FIELD]: picked, ...rest } = filters;
    const state = LIFECYCLE_COPY.filters.find(
      (one) => one.label === picked?.[0],
    );
    return {
      fieldFilters: rest,
      listFilters: state ? { ...rest, lifecycle: state.value } : rest,
    };
  }, [filters]);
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
    const next = new URLSearchParams(searchParams);
    HANDOFF_PARAMS.forEach((key) => next.delete(key));
    if (reviewId) next.set(IMPORT_PARAM, reviewId);
    if (next.toString() !== searchParams.toString())
      setSearchParams(next, { replace: !reviewId });
  };
  // A hand-off this person can't act on would sit in the URL: drop it.
  const staleHandoff = editLocked && searchParams.has(ADD_PARAM);
  useEffect(() => {
    if (staleHandoff) closeAdding();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [staleHandoff]);
  const [editing, setEditing] = useState(null);
  // The row opened in full from the table (the scenario drawer).
  const [openRow, setOpenRow] = useState(null);
  // A pending delete awaiting confirmation. Server deletes have no undo (there is
  // no create route to restore from), so a drop is confirmed first, then run.
  // { count, resolve: () => Promise<string[]> } — resolve yields the names to drop.
  const [pendingDelete, setPendingDelete] = useState(null);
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
  // Debounce the term that drives the fetch so typing doesn't fire a request
  // per keystroke; the input itself stays on the immediate `query` state.
  const debouncedQuery = useDebounce(query, 300);
  // Sample mode (?scnSample) pages the 20-row captured suite in smaller pages so
  // the pager is exercisable; the live default is PAGE_SIZE (25).
  const pageSize = isScenarioSampleMode() ? SAMPLE_PAGE_SIZE : PAGE_SIZE;
  const pageData = useScenarioPage({
    jobId: env?.id,
    search: debouncedQuery,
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
  // The list polls every 15s. A failed first load takes the whole tab; a failed
  // background refetch keeps the rows already on screen and says so inline.
  const loadFailed = pageData.isError || suiteQuery.isError;
  // The open drawer reads the row from the current list, so a Validate or archive shows there too; a row the list
  // no longer shows keeps the copy it was opened with.
  const drawerRow = openRow
    ? pageData.rows.find((one) => one.id === openRow.id) ?? openRow
    : null;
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
  const filterFields = useMemo(
    () => [
      // The list takes one state at a time and has no "is not".
      ...(hasStates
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
      ...withServedLabels(pageData.fields || [], pageData.levelLabels),
    ],
    [hasStates, pageData.fields, pageData.levelLabels],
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
  const countsText = countsLine(pageData.proofCounts);
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  // The rows a running validation is proving read Validating.
  const { data: runningValidation } = useRunningScenarioValidation(
    pageData.proofCounts ? env?.id : null,
  );
  // Every scenario not archived, which is what Re-prove all proves again.
  const reproveCount = pageData.proofCounts
    ? (pageData.proofCounts.proved ?? 0) +
      (pageData.proofCounts.kept_as_written ?? 0) +
      (pageData.proofCounts.not_proved ?? 0)
    : 0;
  const hiddenCount = hiddenGroupIds.length;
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
      search: debouncedQuery,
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
    onStartRun?.(pick.keys, k || trials, { exclude: pick.exclude });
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
        node.matches?.("[data-builder-chat], [data-scenario-run-dialog]"),
      );
    if (!keepSelection) clearSelection();
  };

  // The scenario names a bulk delete targets. Names — not ids — because the
  // amend route resolves drops by name.
  const resolveSelectionNames = () => resolveSelection((r) => r.name);

  // Bulk delete → confirm, then one drop naming the whole selection.
  const bulkDelete = () => {
    if (sel.count === 0) return;
    setPendingDelete({ count: sel.count, resolve: resolveSelectionNames });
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
        onError: () =>
          enqueueSnackbar("Couldn't delete. Try again", { variant: "error" }),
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
    } catch {
      enqueueSnackbar("Couldn't save. Try again", { variant: "error" });
      return { refused: [], failed: true };
    }
  };

  return (
    // The tab's height: the toolbar keeps its size and the table's box fills the
    // rest, scrolling on its own. It never drops below a few rows; on a short
    // panel the panel scrolls instead.
    <Box
      sx={{ p: 2, height: "100%", display: "flex", flexDirection: "column" }}
    >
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
                  <Button color="inherit" size="small" onClick={retryLoad}>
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
                      <CoverageMatrix
                        jobId={env?.id}
                        search={debouncedQuery}
                        filters={fieldFilters}
                        versioned={Boolean(env?.versioning?.enabled)}
                      />
                      <AddButton
                        onClick={() => setAdding(true)}
                        contained
                        lockReason={addLockReason}
                        short
                      />
                    </>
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
                      onTag={held || !env?.id ? undefined : setTagAnchor}
                      onRun={
                        canRun && onStartRun ? handleRunSelected : undefined
                      }
                      runBlockedReason={
                        onStartRun && !canRun ? runBlockedReason : undefined
                      }
                      trials={trials}
                      onTrialsChange={trialsInPlan ? undefined : setTrials}
                      composition={env?.composition}
                      matching={{
                        mode: sel.mode,
                        total: pageData.total,
                        pageCount: pageData.pageIds.length,
                        onSelectAll: sel.selectAllMatching,
                      }}
                    />
                    {env?.id && (
                      <BulkTagMenu
                        envId={env.id}
                        anchorEl={tagAnchor}
                        onClose={() => setTagAnchor(null)}
                        count={sel.count}
                        resolveKeys={() =>
                          resolveSelection(runnableScenarioKey)
                        }
                        onDone={() => {
                          setTagAnchor(null);
                          sel.reset();
                        }}
                      />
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
                  width={16}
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
            {countsText && (
              <Stack
                direction="row"
                alignItems="center"
                justifyContent="flex-end"
                flexWrap="wrap"
                columnGap={1}
                rowGap={0.5}
                sx={{ pb: 1, flexShrink: 0 }}
              >
                <Typography
                  data-testid="lifecycle-counts"
                  sx={{
                    typography: "s3",
                    color: "text.secondary",
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  {countsText}
                </Typography>
                {archivedCount > 0 && (
                  <Tooltip
                    arrow
                    describeChild
                    title={LIFECYCLE_COPY.countsArchivedHint(showingArchived)}
                  >
                    <Button
                      size="small"
                      color="inherit"
                      aria-pressed={showingArchived}
                      onClick={toggleArchived}
                      sx={{
                        typography: "s3",
                        minWidth: 0,
                        px: 0.75,
                        color: showingArchived
                          ? "text.primary"
                          : "text.secondary",
                        fontVariantNumeric: "tabular-nums",
                      }}
                    >
                      {LIFECYCLE_COPY.countsArchived(archivedCount)}
                    </Button>
                  </Tooltip>
                )}
                {!rowsLocked && env?.id && (
                  <Stack direction="row" alignItems="center" spacing={0.5}>
                    <ValidateScenariosButton envId={env.id} />
                    <ValidateScenariosButton
                      envId={env.id}
                      reproveAll
                      quiet
                      label={LIFECYCLE_COPY.validate.reproveAll}
                      confirmCount={reproveCount}
                    />
                  </Stack>
                )}
              </Stack>
            )}

            {suiteTotal > 0 && (
              <Stack
                direction="row"
                alignItems="center"
                spacing={0.75}
                data-testid="scenarios-must-pass-banner"
                sx={{
                  mb: 1,
                  px: 1.5,
                  py: 0.75,
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: 1,
                  bgcolor: "background.paper",
                  flexShrink: 0,
                }}
              >
                <Iconify
                  icon="solar:shield-check-linear"
                  width={15}
                  sx={{ color: "text.secondary", flexShrink: 0 }}
                />
                <Typography
                  sx={{
                    typography: "s1",
                    color: "text.secondary",
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  {`Must-pass ${mustPassCount} · of ${suiteTotal} scenarios`}
                </Typography>
              </Stack>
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
                page={page}
                onPageChange={setPage}
                query={query}
                filters={listFilters}
                isValidating={(row) => isBeingValidated(row, runningValidation)}
                groupBy={activeGroupBy}
                locked={rowsLocked}
                editLocked={editLocked}
                lockTooltip={rowsLockTooltip}
                rowHeight={rowHeight}
                readout={
                  hasSearchOrFilters || hiddenCount > 0
                    ? {
                        shown: pageData.total,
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
        locked={editLocked}
        testConditions={
          !!pageData.scenarioEditing?.editable_fields?.includes("faults")
        }
      />
      <ScenarioEditor
        open={!!editing}
        onClose={() => setEditing(null)}
        row={editing}
        onSave={saveScenario}
        scenarioEditing={pageData.scenarioEditing}
        noiseOptions={noiseOptions}
        levelLabels={pageData.levelLabels}
        env={env}
        privateFields={pageData.privateFields}
      />
      <ConfirmDialog
        open={!!pendingDelete}
        onClose={() => setPendingDelete(null)}
        title="Delete scenarios?"
        content={
          <Typography component="span" sx={{ typography: "m3" }}>
            {pendingDelete?.count === 1
              ? "This scenario will be permanently removed. This can't be undone."
              : `${pendingDelete?.count ?? 0} scenarios will be permanently removed. This can't be undone.`}
          </Typography>
        }
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            onClick={confirmDelete}
          >
            Delete
          </Button>
        }
      />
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
};
