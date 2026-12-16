/* eslint-disable react/prop-types */
import {
  LIST_PAGE_PX,
  LIST_PAGE_PT,
} from "src/sections/common/ux/listPageLayout";
import { ROW_HEIGHT } from "src/theme/sizes";
import { Box, Button, Tooltip, Typography } from "@mui/material";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { formatDistanceToNow } from "date-fns";
import React, { useCallback, useEffect, useMemo, useState } from "react";
import { Helmet } from "react-helmet-async";
import { useNavigate } from "react-router-dom";

import Iconify from "src/components/iconify";
import SvgColor from "src/components/svg-color";
import PageHeader from "src/components/page-header";
import ListToolbar from "src/components/list-toolbar";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import { DataTable, DataTablePagination } from "src/components/data-table";
import AgentTypeFilter from "src/components/scenarios/AgentTypeFilter";
import DeleteScenarioDialog from "src/components/scenarios/DeleteScenarioDialog";
import EditScenarioDialog from "src/components/scenarios/EditScenarioDialog";
import ScenarioActionMenu from "src/components/scenarios/ScenariosActionMenu";
import { getChipConfig } from "src/components/scenarios/CustomCellRenderers/ChipCellRenderer";
import ScenarioStatusChip from "src/components/scenarios/CustomCellRenderers/ScenarioStatusCellRenderer";
import ListLoadError from "src/sections/common/ux/ListLoadError";
import { isScenarioInProgress } from "src/utils/scenarioStatus";

import { useAuthContext } from "src/auth/hooks";
import { useDebounce } from "src/hooks/use-debounce";
import axios, { endpoints } from "src/utils/axios";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";

import SimulationScenarioEmptyScreen from "./SimulationScenarioEmptyScreen";

// ── Cell renderers ──

function ChipCell({ getValue }) {
  const value = getValue();
  if (!value) return null;
  const config = getChipConfig(value);
  return (
    <Box
      sx={{
        display: "inline-flex",
        alignItems: "center",
        gap: 0.5,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "4px",
        px: 1.5,
        py: 0.25,
      }}
    >
      {config.icon && (
        <SvgColor
          src={config.icon}
          sx={{ width: 16, height: 16, color: "text.primary" }}
        />
      )}
      <Typography variant="caption" sx={{ fontWeight: 500 }}>
        {config.label}
      </Typography>
    </Box>
  );
}

function CreatedAtCell({ value }) {
  const [, setTick] = useState(0);
  // Re-render every minute so the relative "time ago" stays current even when
  // the grid data itself hasn't changed.
  useEffect(() => {
    const id = setInterval(() => setTick((t) => t + 1), 60000);
    return () => clearInterval(id);
  }, []);

  if (!value) {
    return (
      <Typography variant="body2" sx={{ fontSize: 12, color: "text.disabled" }}>
        -
      </Typography>
    );
  }
  try {
    return (
      <Typography variant="body2" sx={{ fontSize: 12 }}>
        {formatDistanceToNow(new Date(value), { addSuffix: true })}
      </Typography>
    );
  } catch {
    return null;
  }
}

// ── Component ──

function Scenarios() {
  const { role } = useAuthContext();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const [searchQuery, setSearchQuery] = useState("");
  // "" lists every agent type; "voice" or "text" lists one.
  const [agentType, setAgentType] = useState("");
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(25);

  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  const [scenarioToDelete, setScenarioToDelete] = useState(null);
  const [editDialogOpen, setEditDialogOpen] = useState(false);
  const [scenarioToEdit, setScenarioToEdit] = useState(null);

  const debouncedSearchQuery = useDebounce(searchQuery.trim(), 500);

  const { data, isLoading, isError, error, refetch } = useQuery({
    queryKey: ["scenarios", page, pageSize, debouncedSearchQuery, agentType],
    queryFn: () =>
      axios.get(endpoints.scenarios.list, {
        params: {
          page: page + 1,
          limit: pageSize,
          search: debouncedSearchQuery,
          ...(agentType && { agent_type: agentType }),
        },
      }),
    select: (d) => d.data,
    keepPreviousData: true,
    // The page shows its own error with Try again: no second toast.
    meta: { errorHandled: true },
    refetchInterval: (query) => {
      const results = query?.state?.data?.data?.results ?? [];
      const hasInProgress = results.some((s) =>
        isScenarioInProgress(s?.status),
      );
      return hasInProgress ? 5000 : false;
    },
  });

  const items = useMemo(() => data?.results ?? [], [data]);
  const total = data?.count ?? 0;

  // The first-run screen is only for a workspace with no scenarios at all. A
  // search or agent type that matches nothing keeps the toolbar, so it can be
  // changed back.
  const hasFilters = debouncedSearchQuery !== "" || agentType !== "";
  const showEmptyScreen = !isLoading && data && total === 0 && !hasFilters;

  // A narrower list can have fewer pages than the one being shown.
  const handleAgentTypeChange = useCallback((value) => {
    setAgentType(value);
    setPage(0);
  }, []);

  const handleRowClick = useCallback(
    (row) => {
      if (!row?.id) return;
      trackEvent(Events.scenarioNameClicked, { [PropertyName.id]: row.id });
      navigate(`/dashboard/simulate/scenarios/${row.id}`);
    },
    [navigate],
  );

  const handleAddScenario = useCallback(() => {
    trackEvent(Events.scenarioAddClicked, { [PropertyName.click]: true });
    navigate("/dashboard/simulate/scenarios/create");
  }, [navigate]);

  const handleEditScenario = useCallback((scenario) => {
    setScenarioToEdit(scenario);
    setEditDialogOpen(true);
  }, []);

  const handleDeleteScenario = useCallback((scenario) => {
    setScenarioToDelete(scenario);
    setDeleteDialogOpen(true);
  }, []);

  const handleMutationSuccess = useCallback(() => {
    queryClient.invalidateQueries({ queryKey: ["scenarios"] });
  }, [queryClient]);

  const canManage =
    RolePermission.SIMULATION_AGENT[PERMISSIONS.UPDATE][role] &&
    RolePermission.SIMULATION_AGENT[PERMISSIONS.DELETE][role];

  const columns = useMemo(() => {
    const cols = [
      {
        id: "name",
        accessorKey: "name",
        header: "Name",
        meta: { flex: 2 },
        minSize: 260,
        enableSorting: false,
        cell: ({ getValue }) => (
          <Typography
            variant="body2"
            noWrap
            sx={{ fontWeight: 500, color: "text.primary" }}
          >
            {getValue()}
          </Typography>
        ),
      },
      {
        id: "agent_type",
        accessorKey: "agent_type",
        header: "Agent Type",
        size: 170,
        enableSorting: false,
        cell: ChipCell,
      },
      {
        id: "dataset_rows",
        accessorKey: "dataset_rows",
        header: "No of Datapoints",
        size: 140,
        enableSorting: false,
        cell: ({ getValue }) => (
          <Typography variant="body2" sx={{ fontSize: 12 }}>
            {getValue() ?? "-"}
          </Typography>
        ),
      },
      {
        id: "status",
        accessorKey: "status",
        header: "Status",
        size: 140,
        enableSorting: false,
        cell: ({ getValue }) => <ScenarioStatusChip status={getValue()} />,
      },
      {
        id: "scenario_type",
        accessorKey: "scenario_type",
        header: "Scenario Type",
        size: 150,
        enableSorting: false,
        cell: ChipCell,
      },
      {
        id: "created_at",
        accessorKey: "created_at",
        header: "Created At",
        size: 170,
        enableSorting: false,
        cell: ({ getValue }) => <CreatedAtCell value={getValue()} />,
      },
    ];

    if (canManage) {
      cols.push({
        id: "actions",
        accessorKey: "id",
        header: "",
        size: 80,
        enableSorting: false,
        cell: ({ row }) => (
          <Box
            onClick={(e) => e.stopPropagation()}
            sx={{ display: "flex", alignItems: "center" }}
          >
            <ScenarioActionMenu
              scenario={row.original}
              onEdit={handleEditScenario}
              onDelete={handleDeleteScenario}
            />
          </Box>
        ),
      });
    }

    return cols;
  }, [canManage, handleEditScenario, handleDeleteScenario]);

  return (
    <>
      <Helmet>
        <title>Scenarios</title>
      </Helmet>

      <Box
        sx={{
          backgroundColor: "background.paper",
          height: "100%",
          // The Agents page's 24 px gutter.
          px: LIST_PAGE_PX,
          pt: LIST_PAGE_PT,
          pb: 3,
          display: "flex",
          flexDirection: "column",
          gap: 1.5,
          overflow: "hidden",
          minHeight: 0,
        }}
      >
        <PageHeader
          title="Scenarios"
          description="Write or generate the conversations your agent is tested on: who calls, what they want and how it can go."
          sx={{ mb: 0 }}
          actions={
            <>
              <Button
                variant="outlined"
                size="small"
                startIcon={<SvgColor src="/assets/icons/ic_docs_single.svg" />}
                component="a"
                href="https://docs.futureagi.com/docs/simulation/concepts/scenarios"
                target="_blank"
              >
                View docs
              </Button>
              {!showEmptyScreen && (
                <Tooltip
                  title={isError ? "The scenarios list didn't load." : ""}
                >
                  <span>
                    <Button
                      variant="contained"
                      color="primary"
                      size="small"
                      startIcon={<Iconify width={16} icon="solar:add-linear" />}
                      disabled={
                        isError ||
                        !RolePermission.SIMULATION_AGENT[PERMISSIONS.CREATE][
                          role
                        ]
                      }
                      onClick={handleAddScenario}
                    >
                      Add scenario
                    </Button>
                  </span>
                </Tooltip>
              )}
            </>
          }
        />
        {showEmptyScreen ? (
          <SimulationScenarioEmptyScreen underHeader />
        ) : (
          <>
            {/* Search & agent type filter: not while the read failed */}
            {!isError && (
              <ListToolbar flexWrap="wrap" rowGap={1} sx={{ pt: 0, pb: 0 }}>
                <FormSearchField
                  size="small"
                  placeholder="Search"
                  sx={{
                    minWidth: "250px",
                    "& .MuiOutlinedInput-root": { height: "30px" },
                  }}
                  searchQuery={searchQuery}
                  onChange={(e) => {
                    setSearchQuery(e.target.value);
                    setPage(0);
                  }}
                />
                <AgentTypeFilter
                  value={agentType}
                  onChange={handleAgentTypeChange}
                />
              </ListToolbar>
            )}

            {/* Table */}
            {isError ? (
              <ListLoadError
                thing="scenarios"
                error={error}
                onRetry={() => refetch()}
              />
            ) : (
              <>
                <DataTable
                  columns={columns}
                  data={items}
                  isLoading={isLoading}
                  rowCount={total}
                  onRowClick={handleRowClick}
                  getRowId={(row) => row.id}
                  rowHeight={ROW_HEIGHT.default}
                  emptyMessage="No scenarios found"
                />

                <DataTablePagination
                  page={page}
                  pageSize={pageSize}
                  total={total}
                  onPageChange={setPage}
                  onPageSizeChange={(size) => {
                    setPageSize(size);
                    setPage(0);
                  }}
                />
              </>
            )}
          </>
        )}
      </Box>

      <DeleteScenarioDialog
        open={deleteDialogOpen}
        onClose={() => {
          setDeleteDialogOpen(false);
          setScenarioToDelete(null);
        }}
        scenario={scenarioToDelete}
        onDeleteSuccess={handleMutationSuccess}
      />

      <EditScenarioDialog
        open={editDialogOpen}
        onClose={() => {
          setEditDialogOpen(false);
          setScenarioToEdit(null);
        }}
        scenario={scenarioToEdit}
        onEditSuccess={handleMutationSuccess}
      />
    </>
  );
}

export default Scenarios;
