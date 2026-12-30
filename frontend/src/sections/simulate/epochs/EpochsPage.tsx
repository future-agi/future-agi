import { useEffect, useRef, useState } from "react";
import { useLocation, useSearchParams } from "react-router-dom";
import {
  Box,
  Button,
  InputAdornment,
  MenuItem,
  TextField,
} from "@mui/material";

import Iconify from "src/components/iconify";
import ErrorState from "src/components/error-state";
import ListToolbar from "src/components/list-toolbar";
import PageHeader from "src/components/page-header";
import DataTablePagination from "src/components/data-table/DataTablePagination";
import { useDebounce } from "src/hooks/use-debounce";
import {
  FIX_RUNS_PAGE_SIZE,
  isNotFound,
  useWorkspaceFixRuns,
} from "src/api/simulate-environments/fixRuns";
import {
  ALL_STATUSES,
  STATUS_OPTIONS,
} from "src/sections/simulate/environments/workspace/improvements/fixRunView";

import VerifyChangeDrawer from "src/sections/simulate/environments/workspace/improvements/VerifyChangeDrawer";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import { useAuthContext } from "src/auth/hooks";

import EpochsTable from "./EpochsTable";
import NewEpochDrawer from "./NewEpochDrawer";
import { type EpochGroup, groupByEnvironment } from "./epochGroups";

const EPOCHS_COPY = {
  title: "Epochs",
  subtitle: "Every epoch across your environments.",
  search: "Search by environment or agent",
  allEnvironments: "All environments",
  verifyChange: "Verify a change",
  newEpoch: "New epoch",
  viewerVerifyChange: "You don't have permission to verify changes.",
  viewerNewEpoch: "You don't have permission to start epochs.",
  empty: "No epochs yet. Start one with New epoch.",
  emptyFiltered: "Nothing matches.",
  failed: "We couldn't load the epochs. Try again in a moment.",
};

const SEARCH_DEBOUNCE_MS = 300;
const GROUP_OPTIONS = [
  { value: "environment", label: "Group by environment" },
  { value: "none", label: "No grouping" },
];

const compactSx = {
  "& .MuiInputBase-root": { typography: "s2", height: 32 },
  "& .MuiOutlinedInput-input": { py: 0 },
  "& .MuiSelect-select": { typography: "s2", py: 0 },
};

interface EnvironmentRow {
  id: string;
  name: string;
  agent_type?: string;
}

// The environments the list says have epochs, for the Environment menu and each
// row's agent type (voice or chat). The list drops its data when a filter
// changes: the menu keeps the last environments meanwhile.
function useLastEnvironments(environments: EnvironmentRow[]) {
  const [kept, setKept] = useState<EnvironmentRow[]>([]);
  useEffect(() => {
    if (environments.length) setKept(environments);
  }, [environments]);
  return environments.length ? environments : kept;
}

// The navbar's Epochs page: every epoch of the workspace's environments, newest
// first, grouped by environment. A row opens the epoch's page in its environment.
export default function EpochsPage() {
  const { role } = useAuthContext() as { role?: string };
  const { canEdit, canRun } = useSimulationAccess();
  // Off for a role known to read only; a role not known yet holds nothing back.
  const cannotRun = Boolean(role) && !(canEdit && canRun);
  // The filters, the grouping and the page live in the URL, so an epoch opened
  // from here can come back to the page as it was left.
  const [params, setParams] = useSearchParams();
  const location = useLocation();
  const change = (changes: Record<string, string | null>) =>
    setParams(
      (previous) => {
        const next = new URLSearchParams(previous);
        Object.entries(changes).forEach(([key, value]) =>
          value ? next.set(key, value) : next.delete(key),
        );
        return next;
      },
      { replace: true },
    );
  const page = Math.max(0, (Number(params.get("page")) || 1) - 1);
  const pageSize = Math.min(
    100,
    Number(params.get("size")) || FIX_RUNS_PAGE_SIZE,
  );
  const status =
    STATUS_OPTIONS.find((o) => o.value === params.get("status"))?.value ??
    ALL_STATUSES;
  const envId = params.get("environment") ?? "";
  const groupBy = params.get("group") === "none" ? "none" : "environment";
  const urlSearch = params.get("search") ?? "";
  const [typed, setTyped] = useState(urlSearch);
  // The search this page last wrote to the URL: a different one is a change from
  // outside (the navbar's Epochs link clears it), and the box follows it.
  const written = useRef(urlSearch);
  useEffect(() => {
    if (urlSearch === written.current) return;
    written.current = urlSearch;
    setTyped(urlSearch);
  }, [urlSearch]);
  const [creating, setCreating] = useState(false);
  const [verifying, setVerifying] = useState(false);
  const search = useDebounce(typed, SEARCH_DEBOUNCE_MS).trim();
  const option =
    STATUS_OPTIONS.find((o) => o.value === status) ?? STATUS_OPTIONS[0];
  const setPage = (next: number) =>
    change({ page: next > 0 ? String(next + 1) : null });
  // What an epoch opened from here returns to: this page as it is, filters and all.
  const backTo = `${location.pathname}${location.search}`;

  const {
    fixes,
    count,
    environmentCounts,
    environments: listed,
    isLoading,
    error,
    refetch,
  } = useWorkspaceFixRuns({
    envId,
    page,
    pageSize,
    states: option.states,
    search,
  });
  const environments = useLastEnvironments(listed);

  // A search, once typed and settled, joins the URL and starts the list again from
  // its first page; the other filters do the same when chosen.
  useEffect(() => {
    // Not while the box and the settled search differ, or the URL has just changed
    // from outside: a stale search would be written back over it.
    if (urlSearch !== written.current || typed.trim() !== search) return;
    if (search !== urlSearch) {
      written.current = search;
      change({ search: search || null, page: null });
    }
  }, [search, urlSearch, typed]); // eslint-disable-line react-hooks/exhaustive-deps
  // Epochs leave a status as they run, so a page can end up past the end: the
  // server refuses it, and the list steps back.
  useEffect(() => {
    if (page > 0 && isNotFound(error)) setPage(page - 1);
  }, [error, page]); // eslint-disable-line react-hooks/exhaustive-deps

  const filtering = !!(envId || search || status !== ALL_STATUSES);
  const grouped = groupBy === "environment";
  const groups: EpochGroup[] = grouped
    ? groupByEnvironment(fixes, environmentCounts)
    : fixes.length
      ? [{ envId: "all", name: "", count: count, fixes }]
      : [];
  const agentTypes = Object.fromEntries(
    environments.map((env) => [env.id, env.agent_type ?? ""]),
  );
  const environmentOptions =
    environments.some((env) => env.id === envId) || !envId
      ? environments
      : [...environments, { id: envId, name: "Selected environment" }];

  return (
    <Box
      sx={{
        height: "100%",
        display: "flex",
        flexDirection: "column",
        minHeight: 0,
        overflow: "hidden",
      }}
    >
      <PageHeader
        sx={{ px: 3, pt: 2, mb: 0.5, flexShrink: 0 }}
        title={EPOCHS_COPY.title}
        description={EPOCHS_COPY.subtitle}
      />
      <Box
        sx={{
          px: 3,
          display: "flex",
          flexDirection: "column",
          flex: 1,
          minHeight: 0,
        }}
      >
        <ListToolbar flexWrap="wrap" rowGap={1}>
          <TextField
            size="small"
            value={typed}
            onChange={(e) => setTyped(e.target.value)}
            placeholder={EPOCHS_COPY.search}
            inputProps={{ "aria-label": EPOCHS_COPY.search }}
            InputProps={{
              startAdornment: (
                <InputAdornment position="start">
                  <Iconify
                    icon="solar:magnifer-linear"
                    width={14}
                    sx={{ color: "text.subtitle" }}
                  />
                </InputAdornment>
              ),
            }}
            sx={{ width: 280, ...compactSx }}
          />
          <TextField
            select
            size="small"
            value={envId}
            onChange={(e) =>
              change({ environment: e.target.value || null, page: null })
            }
            SelectProps={{
              displayEmpty: true,
              SelectDisplayProps: { "aria-label": "Environment" },
              MenuProps: { PaperProps: { sx: { maxHeight: 320 } } },
            }}
            sx={{ minWidth: 190, ...compactSx }}
          >
            <MenuItem value="" sx={{ typography: "s2" }}>
              {EPOCHS_COPY.allEnvironments}
            </MenuItem>
            {environmentOptions.map((env) => (
              <MenuItem key={env.id} value={env.id} sx={{ typography: "s2" }}>
                {env.name}
              </MenuItem>
            ))}
          </TextField>
          <TextField
            select
            size="small"
            value={status}
            onChange={(e) =>
              change({
                status: e.target.value === ALL_STATUSES ? null : e.target.value,
                page: null,
              })
            }
            SelectProps={{ SelectDisplayProps: { "aria-label": "Status" } }}
            sx={{ minWidth: 170, ...compactSx }}
          >
            {STATUS_OPTIONS.map((o) => (
              <MenuItem key={o.value} value={o.value} sx={{ typography: "s2" }}>
                {o.label}
              </MenuItem>
            ))}
          </TextField>
          <TextField
            select
            size="small"
            value={groupBy}
            onChange={(e) =>
              change({ group: e.target.value === "none" ? "none" : null })
            }
            SelectProps={{ SelectDisplayProps: { "aria-label": "Group by" } }}
            sx={{ minWidth: 190, ...compactSx }}
          >
            {GROUP_OPTIONS.map((o) => (
              <MenuItem key={o.value} value={o.value} sx={{ typography: "s2" }}>
                {o.label}
              </MenuItem>
            ))}
          </TextField>
          <Box sx={{ flex: 1 }} />
          <ViewerLock locked={cannotRun} title={EPOCHS_COPY.viewerVerifyChange}>
            <Button
              size="small"
              variant="outlined"
              disabled={cannotRun}
              startIcon={
                <Iconify icon="solar:check-circle-linear" width={14} />
              }
              onClick={() => {
                if (cannotRun) return;
                setVerifying(true);
              }}
              data-testid="epochs-page-verify-change"
            >
              {EPOCHS_COPY.verifyChange}
            </Button>
          </ViewerLock>
          <ViewerLock locked={cannotRun} title={EPOCHS_COPY.viewerNewEpoch}>
            <Button
              size="small"
              variant="contained"
              color="primary"
              disabled={cannotRun}
              startIcon={<Iconify icon="solar:add-linear" width={14} />}
              onClick={() => {
                if (cannotRun) return;
                setCreating(true);
              }}
            >
              {EPOCHS_COPY.newEpoch}
            </Button>
          </ViewerLock>
        </ListToolbar>
        {error && !isNotFound(error) && fixes.length === 0 ? (
          <ErrorState
            role="alert"
            title="Couldn't load epochs"
            detail={EPOCHS_COPY.failed}
            onRetry={() => refetch?.()}
            sx={{ flex: 1 }}
          />
        ) : (
          <EpochsTable
            groups={groups}
            grouped={grouped}
            agentTypes={agentTypes}
            backTo={backTo}
            isLoading={isLoading}
            emptyMessage={
              filtering ? EPOCHS_COPY.emptyFiltered : EPOCHS_COPY.empty
            }
          />
        )}
        {count > 0 && (
          <DataTablePagination
            page={page}
            pageSize={pageSize}
            total={count}
            onPageChange={setPage}
            onPageSizeChange={(size: number) => {
              change({
                size: size === FIX_RUNS_PAGE_SIZE ? null : String(size),
                page: null,
              });
            }}
          />
        )}
      </Box>
      {/* Mounted only while open: its agent list is read when someone starts one. */}
      {creating && !cannotRun && (
        <NewEpochDrawer
          open
          onClose={() => setCreating(false)}
          backTo={backTo}
        />
      )}
      {verifying && !cannotRun && (
        <VerifyChangeDrawer
          open
          onClose={() => setVerifying(false)}
          initialEnvId={envId || undefined}
          backTo={backTo}
        />
      )}
    </Box>
  );
}
