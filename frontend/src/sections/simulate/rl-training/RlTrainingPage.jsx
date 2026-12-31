import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import { useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { Box, Button, Link, Stack, Typography } from "@mui/material";
import DataTablePagination from "src/components/data-table/DataTablePagination";
import ErrorState from "src/components/error-state/ErrorState";
import Iconify from "src/components/iconify";
import PageHeader from "src/components/page-header";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import {
  READY_RL_PREFIX,
  useTrainingRuns,
  useWorkspaceRuns,
} from "src/api/rl-training/trainingRuns";
import EmptyState from "src/sections/simulate/environments/components/EmptyState";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";
import { BUILD_DRAWER_TAB } from "src/sections/simulate/environments/environmentOptions";
import { WORKSPACE_COPY } from "src/sections/simulate/environments/workspace/workspace.constants";
import RlTrainingView from "src/sections/simulate/environments/workspace/rl/RlTrainingView";
import { workspaceRunsPollMs } from "src/sections/simulate/environments/workspace/rl/rlPolling";
import { oldestFirst } from "src/sections/simulate/environments/workspace/rl/rl.constants";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import RlDeleteRunDialog from "./RlDeleteRunDialog";
import RlReadySetupDrawer from "./RlReadySetupDrawer";
import RlRunFilters from "./RlRunFilters";
import RlSelectionBar from "./RlSelectionBar";
import RlTrainingTable, { RlTrainingTableSkeleton } from "./RlTrainingTable";
import {
  EMPTY_RL_FILTERS,
  RL_TRAINING_COPY,
  RL_TRAINING_PAGE_SIZE,
  comparePath,
  filtersFromQuery,
  groupPath,
  isFiltering,
  navigationOf,
  nextSort,
  orderingOf,
  sortFromQuery,
} from "./rlTraining.constants";
import {
  NO_PICKS,
  canDelete,
  compareBlock,
  deletePicksBlock,
  isPicked,
  pagePicksOf,
  setPicked,
} from "./runPicks";

// The skeleton's height, so an error or empty state lands in the same frame.
const FRAME_MIN_HEIGHT = 340;
// The pager's rows-per-page options; any other ?pageSize= falls back to the default.
const PAGE_SIZES = [10, 25, 50];
const PAGE_MIN_HEIGHT = 480;
// Ready RL endpoints route on `<uuid:suite_release_id>`; ignore malformed `?ready=` values
// (like `?ready=1`) so they don't fire a guaranteed 404.
const READY_UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function ReadyTrainingView({ readyId, stateName }) {
  const [rlActions, setRlActions] = useState(null);
  const envId = `${READY_RL_PREFIX}${readyId}`;
  const readyRuns = useTrainingRuns(envId, { enabled: !stateName });
  const envName =
    stateName ||
    readyRuns.data?.environmentName ||
    RL_TRAINING_COPY.readyEnvironment;
  return (
    <Box
      data-testid="rl-training-ready-page"
      sx={{ height: "100%", overflow: "auto", px: 3, pt: 2, pb: 3 }}
    >
      <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 1 }}>
        <Link
          component={RouterLink}
          href={paths.dashboard.simulate.rlTraining}
          underline="hover"
          color="text.secondary"
          sx={{ typography: "s2", flexShrink: 0 }}
        >
          {RL_TRAINING_COPY.title}
        </Link>
        <Box sx={{ typography: "s2", color: "text.tertiary" }}>/</Box>
        <Typography noWrap sx={{ typography: "m2", fontWeight: 600, flex: 1 }}>
          {envName}
        </Typography>
        <Box ref={setRlActions} sx={{ display: "flex" }} />
      </Stack>
      <RlTrainingView
        key={envId}
        env={{ id: envId, name: envName }}
        actionsSlot={rlActions}
      />
    </Box>
  );
}
ReadyTrainingView.propTypes = {
  readyId: PropTypes.string.isRequired,
  stateName: PropTypes.string,
};

// Simulate › RL training: every training run, grouped by environment like Epochs. The
// page and its size live in the URL, so coming back from an environment returns to it.
// shortcut: workspace/runs/ pages by run, so one environment's runs can span pages and
// each page groups only its own rows; group by environment in the backend if that misleads.
export default function RlTrainingPage() {
  const [params, setParams] = useSearchParams();
  const location = useLocation();
  const rawReadyId = params.get("ready")?.trim() ?? "";
  const readyId = READY_UUID_RE.test(rawReadyId) ? rawReadyId : null;
  const page = Math.max(1, Number(params.get("page")) || 1);
  const sizeParam = Number(params.get("pageSize"));
  const pageSize = PAGE_SIZES.includes(sizeParam)
    ? sizeParam
    : RL_TRAINING_PAGE_SIZE;
  const filters = filtersFromQuery(params);
  const sort = sortFromQuery(params);
  const runs = useWorkspaceRuns({
    page,
    pageSize,
    sort: orderingOf(sort),
    filters,
    enabled: !readyId,
    refetchInterval: ({ state }) => workspaceRunsPollMs(state.data),
  });
  const { data } = runs;
  const navigate = useNavigate();
  const { canEdit } = useSimulationAccess();
  const [selection, setSelection] = useState(NO_PICKS);
  const [deleting, setDeleting] = useState({ open: false });
  const [settingUp, setSettingUp] = useState({ open: false });
  const searchRef = useRef(null);
  const rowsRef = useRef(null);
  const managed = Boolean(data?.statusCounts);
  const filtering = managed && isFiltering(filters);

  const setQuery = (changes) =>
    setParams(
      (previous) => {
        const next = new URLSearchParams(previous);
        Object.entries(changes).forEach(([name, value]) => {
          if (value) next.set(name, String(value));
          else next.delete(name);
        });
        return next;
      },
      { replace: true },
    );
  const setPage = (next, size = pageSize) =>
    setQuery({
      page: next > 1 && next,
      pageSize: size !== RL_TRAINING_PAGE_SIZE && size,
    });
  const setFilters = (next) => setQuery({ ...next, page: null });
  const sortBy = (sortKey) =>
    setQuery({ sort: orderingOf(nextSort(sort, sortKey)), page: null });

  const filterKey = Object.values(filters).join("\n");
  useEffect(
    () => setSelection((current) => (current.all ? NO_PICKS : current)),
    [filterKey],
  );
  useEffect(() => {
    if (rowsRef.current) rowsRef.current.scrollTop = 0;
  }, [page, pageSize, sort, filterKey]);

  const lastPage = Math.max(1, Math.ceil((data?.count ?? 0) / pageSize));
  const beyondLastPage = Boolean(data?.count) && page > lastPage;
  useEffect(() => {
    if (!beyondLastPage) return;
    setParams(
      (previous) => {
        const next = new URLSearchParams(previous);
        next.set("page", String(lastPage));
        return next;
      },
      { replace: true },
    );
  }, [beyondLastPage, lastPage, setParams]);
  const leavingNoMatch =
    managed && !data.count && !filtering && runs.isPlaceholderData;
  const loadingRows =
    !data || leavingNoMatch || (data.count > 0 && !data.groups.length);

  if (readyId) {
    return (
      <ReadyTrainingView
        readyId={readyId}
        stateName={location.state?.environmentName}
      />
    );
  }

  const onPage = pagePicksOf(data?.groups ?? []);
  const freshest = new Map(onPage.map((one) => [one.id, one]));
  const { all } = selection;
  const picks = selection.picks.map((one) => freshest.get(one.id) ?? one);
  const matchingDeletable = data?.deletableCount ?? 0;
  const deletablePicks = picks.filter(canDelete);
  const allLeft = Math.max(0, matchingDeletable - picks.length);
  const selectedCount = all ? allLeft : picks.length;
  const deletableCount = all ? allLeft : deletablePicks.length;
  const pageIsPicked =
    onPage.length > 0 && onPage.every((one) => isPicked(selection, one));
  const offersAll =
    managed &&
    canEdit &&
    !all &&
    pageIsPicked &&
    !runs.isPlaceholderData &&
    matchingDeletable > onPage.filter(canDelete).length;

  const pick = (chosen, wanted) =>
    setSelection((current) => {
      const next = setPicked(current, chosen, wanted);
      const noneLeft = next.all && next.picks.length >= matchingDeletable;
      return noneLeft ? NO_PICKS : next;
    });
  const comparePicked = () => {
    const [{ group, lockId }] = picks;
    const runIds = oldestFirst(picks).map((one) => one.id);
    navigate(
      comparePath(group, runIds, managed ? lockId : undefined),
      navigationOf(group),
    );
  };
  const askToDelete = () => {
    const [first] = deletablePicks;
    const staying = selectedCount - deletableCount;
    const offPage = all
      ? 0
      : deletablePicks.filter((one) => !freshest.has(one.id)).length;
    if (!all && deletablePicks.length === 1)
      setDeleting({
        open: true,
        run: first,
        group: first.group,
        staying,
        offPage,
      });
    else
      setDeleting({
        open: true,
        staying,
        offPage,
        many: {
          count: deletableCount,
          chosen: all
            ? {
                exceptRunIds: picks.map((one) => one.id),
                expectedCount: deletableCount,
                filters,
              }
            : { runIds: deletablePicks.map((one) => one.id) },
        },
      });
  };
  const forgetDeleted = (run) =>
    setSelection((current) =>
      run && !deleting.staying
        ? {
            ...current,
            picks: current.picks.filter((one) => one.id !== run.id),
          }
        : NO_PICKS,
    );

  const showFilters =
    !data || (managed && (data.count > 0 || filtering || leavingNoMatch));
  const tableOf = (groups, paged) => (
    <RlTrainingTable
      frameRef={rowsRef}
      groups={groups}
      paged={paged}
      selection={selection}
      onPick={pick}
      sort={sort}
      onSort={sortBy}
      onSetup={(group) => {
        if (!canEdit) return;
        if (group.isReady) setSettingUp({ open: true, group });
        else navigate(groupPath(group.environmentId, false));
      }}
      canEdit={canEdit}
      managed={managed}
      onDelete={(run, group) => setDeleting({ open: true, run, group })}
    />
  );
  let body;
  if (runs.isError && !data) {
    body = (
      <ErrorState
        title={RL_TRAINING_COPY.loadError}
        sx={{ height: FRAME_MIN_HEIGHT }}
        action={
          <Button
            variant="outlined"
            color="inherit"
            size="small"
            startIcon={<Iconify icon="solar:refresh-linear" width={14} />}
            onClick={() => runs.refetch()}
          >
            {RL_TRAINING_COPY.retry}
          </Button>
        }
      />
    );
  } else if (loadingRows) {
    body = <RlTrainingTableSkeleton sort={sort} />;
  } else if (!data.count && filtering) {
    body = (
      <>
        {tableOf([])}
        <Box sx={{ height: FRAME_MIN_HEIGHT, display: "grid" }}>
          <EmptyState
            icon="solar:magnifer-linear"
            title={RL_TRAINING_COPY.noMatch}
            action={
              <Button
                variant="outlined"
                color="inherit"
                size="small"
                onClick={() => {
                  setFilters(EMPTY_RL_FILTERS);
                  searchRef.current?.focus();
                }}
              >
                {RL_TRAINING_COPY.clearFilters}
              </Button>
            }
          />
        </Box>
      </>
    );
  } else if (!data.count) {
    body = (
      <Box sx={{ height: FRAME_MIN_HEIGHT, display: "grid" }}>
        <EmptyState
          icon="solar:tuning-2-linear"
          title={RL_TRAINING_COPY.empty}
          body={RL_TRAINING_COPY.emptyBody}
          action={
            <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.create}>
              <Button
                component={canEdit ? RouterLink : "button"}
                href={
                  canEdit
                    ? `${paths.dashboard.simulate.environments.root}?tab=${BUILD_DRAWER_TAB}`
                    : undefined
                }
                disabled={!canEdit}
                size="small"
                variant="contained"
                color="primary"
                startIcon={<Iconify icon="solar:add-circle-linear" width={14} />}
              >
                {RL_TRAINING_COPY.build}
              </Button>
            </ViewerLock>
          }
        />
      </Box>
    );
  } else {
    const paged = data.count > Math.min(...PAGE_SIZES);
    body = (
      <>
        {tableOf(data.groups, paged)}
        {paged && (
          <DataTablePagination
            page={page - 1}
            pageSize={pageSize}
            pageSizeOptions={PAGE_SIZES}
            total={data.count}
            disabled={runs.isPlaceholderData}
            onPageChange={(next) => setPage(next + 1)}
            onPageSizeChange={(size) => setPage(1, size)}
            sx={{ pr: 11 }}
          />
        )}
      </>
    );
  }

  return (
    <Box
      data-testid="rl-training-page"
      sx={{ height: "100%", overflow: "auto", px: 3, pt: 2, pb: 3 }}
    >
      <Stack sx={{ height: "100%", minHeight: PAGE_MIN_HEIGHT }}>
        <PageHeader
          sx={{ mb: showFilters ? 0 : 1.5 }}
          title={RL_TRAINING_COPY.title}
          description={RL_TRAINING_COPY.subtitle}
        />
        {showFilters && (
          <RlRunFilters
            value={filters}
            environments={data?.environments ?? []}
            statusCounts={data?.statusCounts}
            shown={data?.namedCount}
            onChange={setFilters}
            searchRef={searchRef}
          />
        )}
        <RlSelectionBar
          count={selectedCount}
          deletableCount={deletableCount}
          selectableCount={offersAll ? matchingDeletable : 0}
          canDelete={managed}
          whyNoCompare={compareBlock({ all, picks }, { anyLock: managed })}
          whyNoDelete={all ? "" : deletePicksBlock(picks, canEdit)}
          onCompare={comparePicked}
          onDelete={askToDelete}
          onSelectAll={() => setSelection({ all: true, picks: [] })}
          onClear={() => setSelection(NO_PICKS)}
        />
        {body}
      </Stack>
      <RlDeleteRunDialog
        {...deleting}
        onClose={() => setDeleting((current) => ({ ...current, open: false }))}
        onDeleted={forgetDeleted}
        onRunsChanged={() => setSelection(NO_PICKS)}
        onFocusLost={() => searchRef.current?.focus()}
      />
      <RlReadySetupDrawer
        {...settingUp}
        open={Boolean(settingUp.open && canEdit)}
        onClose={() => setSettingUp((current) => ({ ...current, open: false }))}
      />
    </Box>
  );
}
