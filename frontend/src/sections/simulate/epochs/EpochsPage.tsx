import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  Box,
  Button,
  InputAdornment,
  MenuItem,
  TextField,
} from "@mui/material";

import Iconify from "src/components/iconify";
import ListToolbar from "src/components/list-toolbar";
import PageHeader from "src/components/page-header";
import DataTablePagination from "src/components/data-table/DataTablePagination";
import { useDebounce } from "src/hooks/use-debounce";
import {
  FIX_RUNS_PAGE_SIZE,
  isNotFound,
  useWorkspaceFixRuns,
} from "src/api/simulate-environments/fixRuns";
import { listHarnessEnvironments } from "src/api/simulate-environments/harnessEnvironments";
import {
  ALL_STATUSES,
  STATUS_OPTIONS,
} from "src/sections/simulate/environments/workspace/improvements/fixRunView";

import EpochsTable from "./EpochsTable";
import NewEpochDrawer from "./NewEpochDrawer";
import { type EpochGroup, groupByEnvironment } from "./epochGroups";

const EPOCHS_COPY = {
  title: "Epochs",
  subtitle: "Every epoch across your environments.",
  search: "Search by environment or agent",
  allEnvironments: "All environments",
  newEpoch: "New epoch",
  empty: "No epochs yet. Start one with New epoch.",
  emptyFiltered: "Nothing matches.",
  failed: "Could not load the epochs. Reload the page to try again.",
};

const SEARCH_DEBOUNCE_MS = 300;
// The Environment menu lists the first page of the workspace's environments.
const ENVIRONMENT_OPTIONS_LIMIT = 100;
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

// The workspace's environments, for the Environment menu and each row's agent
// type (voice or chat).
function useEnvironmentOptions() {
  const { data } = useQuery({
    queryKey: ["epochs-page", "environments"],
    queryFn: () =>
      listHarnessEnvironments({ page: 1, limit: ENVIRONMENT_OPTIONS_LIMIT }),
  });
  return (data?.results ?? []) as EnvironmentRow[];
}

// The navbar's Epochs page: every epoch of the workspace's environments, newest
// first, grouped by environment. A row opens the epoch's page in its environment.
export default function EpochsPage() {
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(FIX_RUNS_PAGE_SIZE);
  const [status, setStatus] = useState(ALL_STATUSES);
  const [envId, setEnvId] = useState("");
  const [groupBy, setGroupBy] = useState("environment");
  const [typed, setTyped] = useState("");
  const [creating, setCreating] = useState(false);
  const search = useDebounce(typed, SEARCH_DEBOUNCE_MS).trim();
  const option =
    STATUS_OPTIONS.find((o) => o.value === status) ?? STATUS_OPTIONS[0];

  const environments = useEnvironmentOptions();
  const { fixes, count, environmentCounts, isLoading, error } =
    useWorkspaceFixRuns({
      envId,
      page,
      pageSize,
      states: option.states,
      search,
    });

  // Every filter starts the list again from its first page.
  useEffect(() => setPage(0), [envId, status, search]);
  // Epochs leave a status as they run, so a page can end up past the end: the
  // server refuses it, and the list steps back.
  useEffect(() => {
    if (page > 0 && isNotFound(error)) setPage(page - 1);
  }, [error, page]);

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
                    width={16}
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
            onChange={(e) => setEnvId(e.target.value)}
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
            onChange={(e) => setStatus(e.target.value)}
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
            onChange={(e) => setGroupBy(e.target.value)}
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
          <Button
            size="small"
            variant="contained"
            color="primary"
            startIcon={<Iconify icon="solar:add-linear" width={16} />}
            onClick={() => setCreating(true)}
          >
            {EPOCHS_COPY.newEpoch}
          </Button>
        </ListToolbar>
        <EpochsTable
          groups={groups}
          grouped={grouped}
          agentTypes={agentTypes}
          isLoading={isLoading}
          emptyMessage={
            error && !isNotFound(error)
              ? EPOCHS_COPY.failed
              : filtering
                ? EPOCHS_COPY.emptyFiltered
                : EPOCHS_COPY.empty
          }
        />
        {count > 0 && (
          <DataTablePagination
            page={page}
            pageSize={pageSize}
            total={count}
            onPageChange={setPage}
            onPageSizeChange={(size: number) => {
              setPageSize(size);
              setPage(0);
            }}
          />
        )}
      </Box>
      {/* Mounted only while open: its agent list is read when someone starts one. */}
      {creating && <NewEpochDrawer open onClose={() => setCreating(false)} />}
    </Box>
  );
}
