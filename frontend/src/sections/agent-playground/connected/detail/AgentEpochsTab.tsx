import { useEffect, useMemo, useRef, useState } from "react";
import { useLocation, useSearchParams } from "react-router-dom";
import {
  Box,
  Button,
  InputAdornment,
  MenuItem,
  TextField,
} from "@mui/material";

import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import ListToolbar from "src/components/list-toolbar";
import DataTablePagination from "src/components/data-table/DataTablePagination";
import { useDebounce } from "src/hooks/use-debounce";
import {
  FIX_RUNS_PAGE_SIZE,
  isNotFound,
  useWorkspaceFixRuns,
} from "src/api/simulate-environments/fixRuns";
import EpochsTable from "src/sections/simulate/epochs/EpochsTable";
import NewEpochDrawer from "src/sections/simulate/epochs/NewEpochDrawer";
import {
  type EpochGroup,
  groupByEnvironment,
} from "src/sections/simulate/epochs/epochGroups";
import {
  ALL_STATUSES,
  STATUS_OPTIONS,
} from "src/sections/simulate/environments/workspace/improvements/fixRunView";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import { useAuthContext } from "src/auth/hooks";

import {
  type AgentDetailModel,
  emptyDescriptionFor,
  toAgentChoice,
} from "./agentEpochsHelpers";
import useAgentRoute from "./useAgentRoute";

const COPY = {
  search: "Search by environment",
  allEnvironments: "All environments",
  newEpoch: "New epoch",
  viewerNewEpoch: "You don't have permission to start epochs.",
  emptyTitle: "No epochs for this agent yet",
  emptyFiltered: "Nothing matches.",
  failedTitle: "Couldn't load epochs",
  failedDetail: "Reload the page or try again.",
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

function useLastEnvironments(
  agentId: string | undefined,
  environments: EnvironmentRow[],
) {
  const [kept, setKept] = useState<EnvironmentRow[]>([]);
  useEffect(() => {
    setKept([]);
  }, [agentId]);
  useEffect(() => {
    if (environments.length) setKept(environments);
  }, [environments]);
  return environments.length ? environments : kept;
}

/** Epochs: every epoch for this agent across its environments, newest first. */
export default function AgentEpochsTab() {
  const { agentId, agent } = useAgentRoute();
  const { role } = useAuthContext() as { role?: string };
  const { canEdit, canRun } = useSimulationAccess();
  // Off for a role known to read only; a role not known yet holds nothing back.
  const cannotStart = Boolean(role) && !(canEdit && canRun);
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
  const written = useRef(urlSearch);
  useEffect(() => {
    if (urlSearch === written.current) return;
    written.current = urlSearch;
    setTyped(urlSearch);
  }, [urlSearch]);

  const [creating, setCreating] = useState(false);
  const search = useDebounce(typed, SEARCH_DEBOUNCE_MS).trim();
  const option =
    STATUS_OPTIONS.find((o) => o.value === status) ?? STATUS_OPTIONS[0];
  const setPage = (next: number) =>
    change({ page: next > 0 ? String(next + 1) : null });
  const backTo = `${location.pathname}${location.search}`;

  const noEnvironments = agent?.environmentCount === 0;
  const {
    fixes,
    count,
    environmentCounts,
    environments: listed,
    isLoading: runsLoading,
    error,
    refetch,
  } = useWorkspaceFixRuns({
    envId,
    agentDefinitionId: agentId ?? "",
    page,
    pageSize,
    states: option.states,
    search,
    enabled: Boolean(agentId && agent && !noEnvironments),
  });
  const isLoading = !noEnvironments && (!agent || runsLoading);
  const environments = useLastEnvironments(agentId, listed as EnvironmentRow[]);

  useEffect(() => {
    if (urlSearch !== written.current || typed.trim() !== search) return;
    if (search !== urlSearch) {
      written.current = search;
      change({ search: search || null, page: null });
    }
  }, [search, urlSearch, typed]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (page > 0 && isNotFound(error)) setPage(page - 1);
  }, [error, page]); // eslint-disable-line react-hooks/exhaustive-deps

  const presetAgent = useMemo(
    () => (agent ? toAgentChoice(agent as AgentDetailModel) : null),
    [agent],
  );

  const filtering = !!(envId || search || status !== ALL_STATUSES);
  const grouped = groupBy === "environment";
  const groups: EpochGroup[] = grouped
    ? groupByEnvironment(fixes, environmentCounts)
    : fixes.length
      ? [{ envId: "all", name: "", count, fixes }]
      : [];
  const agentTypes = Object.fromEntries(
    environments.map((env) => [env.id, env.agent_type ?? ""]),
  );
  const environmentOptions =
    environments.some((env) => env.id === envId) || !envId
      ? environments
      : [...environments, { id: envId, name: "Selected environment" }];

  const newEpochButton = (
    <ViewerLock locked={cannotStart} title={COPY.viewerNewEpoch}>
      <Button
        size="small"
        variant="contained"
        color="primary"
        disabled={!presetAgent || cannotStart}
        startIcon={<Iconify icon="solar:add-linear" width={14} />}
        onClick={() => {
          if (cannotStart) return;
          setCreating(true);
        }}
        data-testid="agent-epochs-new-button"
      >
        {COPY.newEpoch}
      </Button>
    </ViewerLock>
  );

  const firstRunEmpty =
    !isLoading && !error && !filtering && fixes.length === 0;
  const failed = !!error && !isNotFound(error);

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        minHeight: 0,
      }}
    >
      {failed ? (
        <ErrorState
          title={COPY.failedTitle}
          detail={COPY.failedDetail}
          onRetry={() => refetch()}
          sx={{ height: "auto", py: 6 }}
        />
      ) : firstRunEmpty ? (
        <EmptyState
          variant="first-run"
          icon="solar:magic-stick-3-linear"
          title={COPY.emptyTitle}
          description={emptyDescriptionFor(
            agent as AgentDetailModel | undefined,
          )}
          action={newEpochButton}
          sx={{ pt: 6, pb: 6 }}
        />
      ) : (
        <>
          <ListToolbar flexWrap="wrap" rowGap={1}>
            <TextField
              size="small"
              value={typed}
              onChange={(e) => setTyped(e.target.value)}
              placeholder={COPY.search}
              inputProps={{ "aria-label": COPY.search }}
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
              sx={{ width: 260, ...compactSx }}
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
                {COPY.allEnvironments}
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
                  status:
                    e.target.value === ALL_STATUSES ? null : e.target.value,
                  page: null,
                })
              }
              SelectProps={{ SelectDisplayProps: { "aria-label": "Status" } }}
              sx={{ minWidth: 170, ...compactSx }}
            >
              {STATUS_OPTIONS.map((o) => (
                <MenuItem
                  key={o.value}
                  value={o.value}
                  sx={{ typography: "s2" }}
                >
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
                <MenuItem
                  key={o.value}
                  value={o.value}
                  sx={{ typography: "s2" }}
                >
                  {o.label}
                </MenuItem>
              ))}
            </TextField>
            <Box sx={{ flex: 1 }} />
            {newEpochButton}
          </ListToolbar>
          <EpochsTable
            groups={groups}
            grouped={grouped}
            showAgent={false}
            agentTypes={agentTypes}
            backTo={backTo}
            isLoading={isLoading}
            emptyMessage={COPY.emptyFiltered}
          />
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
        </>
      )}
      {creating && !cannotStart && presetAgent && (
        <NewEpochDrawer
          open
          agent={presetAgent}
          onClose={() => setCreating(false)}
          backTo={backTo}
        />
      )}
    </Box>
  );
}
