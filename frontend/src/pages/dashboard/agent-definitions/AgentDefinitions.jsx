import { ROW_HEIGHT } from "src/theme/sizes";
import SelectionBar from "src/components/selection-bar";
/* eslint-disable react/prop-types */
import { Box, Button, Typography } from "@mui/material";
import React, { useCallback, useMemo, useState } from "react";
import { Helmet } from "react-helmet-async";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router";

import Iconify from "src/components/iconify";
import SvgColor from "src/components/svg-color";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import { DataTable, DataTablePagination } from "src/components/data-table";
import DeleteAgentDefinitionDialog from "src/components/agent-definitions/DeleteAgentDefinitionDialog";
import { languageMap } from "src/components/agent-definitions/helper";
import { getChipConfig } from "src/components/scenarios/CustomCellRenderers/ChipCellRenderer";
import SimulationAgentEmptyScreen from "src/sections/agents/SimulationAgentEmptyScreen";
import { AGENT_TYPES } from "src/sections/agents/constants";
import { useAuthContext } from "src/auth/hooks";
import { useDebounce } from "src/hooks/use-debounce";
import axios, { endpoints } from "src/utils/axios";
import {
  Events,
  PropertyName,
  trackEvent,
  handleOnDocsClicked,
} from "src/utils/Mixpanel";
import { camelCaseToTitleCase } from "src/utils/utils";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import PageHeader from "src/components/page-header";
import ListLoadError from "src/sections/common/ux/ListLoadError";
// ── Cell renderers (inlined, MUI-native) ──

function AgentNameCell({ row }) {
  const { agent_name: agentName } = row.original;
  return (
    <Typography
      variant="body2"
      noWrap
      sx={{ fontWeight: 500, color: "text.primary" }}
    >
      {agentName}
    </Typography>
  );
}

function AgentTypeCell({ row }) {
  const data = row.original;
  const key =
    data.agent_type === AGENT_TYPES.VOICE
      ? data.inbound
        ? "voice_inbound"
        : "voice_outbound"
      : "chat";
  const config = getChipConfig(key);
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

function LanguagesCell({ getValue }) {
  const value = getValue();
  if (!value || !Array.isArray(value) || value.length === 0) return null;
  const maxVisible = 2;
  const visible = value
    .slice(0, maxVisible)
    .map((lang) => languageMap[lang] || lang);
  const remaining = value.length - maxVisible;
  return (
    <Typography variant="body2" noWrap sx={{ fontSize: 12 }}>
      {visible.join(", ")}
      {remaining > 0 ? `, +${remaining}` : ""}
    </Typography>
  );
}

// ── Component ──

function AgentDefinitions() {
  const { role } = useAuthContext();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const [searchQuery, setSearchQuery] = useState("");
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(25);
  const [rowSelection, setRowSelection] = useState({});
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  const [deleteTargets, setDeleteTargets] = useState([]);

  const debouncedSearchQuery = useDebounce(searchQuery.trim(), 500);

  const { data, isLoading, isError, error, refetch } = useQuery({
    queryKey: ["agentDefinitions", page, pageSize, debouncedSearchQuery],
    queryFn: () =>
      axios.get(endpoints.agentDefinitions.list, {
        params: {
          page: page + 1,
          limit: pageSize,
          search: debouncedSearchQuery,
        },
      }),
    select: (d) => d.data,
    keepPreviousData: true,
    // The page shows its own error with Try again: no second toast.
    meta: { errorHandled: true },
  });

  const items = useMemo(() => data?.results ?? [], [data]);
  const total = data?.count ?? 0;

  // Show the empty screen only when there are truly zero agents (first page,
  // no search). `data` becomes defined after the first fetch.
  const showEmptyScreen =
    !isLoading && data && total === 0 && debouncedSearchQuery === "";

  // Selected items — matched by stable record ID.
  const selectedItems = useMemo(
    () => items.filter((item) => rowSelection[item.id]),
    [rowSelection, items],
  );

  const columns = useMemo(
    () => [
      {
        id: "agentName",
        accessorKey: "agent_name",
        header: "Agent Name",
        meta: { flex: 2 },
        minSize: 280,
        enableSorting: false,
        cell: AgentNameCell,
      },
      {
        id: "type",
        accessorKey: "agent_type",
        header: "Type",
        size: 170,
        enableSorting: false,
        cell: AgentTypeCell,
      },
      {
        id: "provider",
        accessorKey: "provider",
        header: "Provider",
        size: 140,
        enableSorting: false,
        cell: ({ getValue }) => (
          <Typography variant="body2" sx={{ fontSize: 12 }}>
            {getValue() ? camelCaseToTitleCase(getValue()) : "-"}
          </Typography>
        ),
      },
      {
        id: "contact_number",
        accessorKey: "contact_number",
        header: "Contact Number",
        size: 170,
        enableSorting: false,
        cell: ({ row, getValue }) => {
          const isChat = row.original.agent_type === AGENT_TYPES.CHAT;
          return (
            <Typography variant="body2" sx={{ fontSize: 12 }}>
              {isChat ? "NA" : getValue() || "-"}
            </Typography>
          );
        },
      },
      {
        id: "languages",
        accessorKey: "languages",
        header: "Languages",
        size: 170,
        enableSorting: false,
        cell: LanguagesCell,
      },
      {
        id: "latestVersion",
        accessorKey: "latest_version",
        header: "Version",
        size: 100,
        enableSorting: false,
        cell: ({ getValue }) => (
          <Typography variant="body2" sx={{ fontSize: 12 }}>
            {getValue() ? `v${getValue()}` : "-"}
          </Typography>
        ),
      },
    ],
    [],
  );

  const handleRowClick = useCallback(
    (row) => {
      if (!row?.id) return;
      if (!RolePermission.SIMULATION_AGENT[PERMISSIONS.UPDATE][role]) return;
      trackEvent(Events.agentDefClicked, { [PropertyName.id]: row.id });
      navigate(`${row.id}`, { state: { agentDefinitionId: row.id } });
    },
    [navigate, role],
  );

  const handleAddAgent = useCallback(() => {
    trackEvent(Events.addAgentDefClicked, { [PropertyName.click]: true });
    navigate("create-new-agent-definition");
  }, [navigate]);

  const handleCancelSelection = useCallback(() => setRowSelection({}), []);

  const handleDeleteSuccess = useCallback(() => {
    queryClient.invalidateQueries({ queryKey: ["agentDefinitions"] });
    setRowSelection({});
    setDeleteDialogOpen(false);
  }, [queryClient]);

  return (
    <>
      <Helmet>
        <title>Agent Definitions</title>
      </Helmet>

      <Box
        sx={{
          backgroundColor: "background.paper",
          height: "100%",
          p: 2,
          display: "flex",
          flexDirection: "column",
          gap: 1.5,
          overflow: "hidden",
          minHeight: 0,
        }}
      >
        {showEmptyScreen ? (
          <SimulationAgentEmptyScreen />
        ) : (
          <>
            <PageHeader
              title="Agent definitions"
              description="Specifies how your AI agent behaves during voice conversations"
              actions={
                <>
                  <Button
                    variant="outlined"
                    size="small"
                    onClick={() => {
                      handleOnDocsClicked("agent-definition");
                      window.open(
                        "https://docs.futureagi.com/docs/simulation/concepts/agent-definition",
                        "_blank",
                      );
                    }}
                  >
                    <SvgColor
                      src="/assets/icons/agent/docs.svg"
                      sx={{ height: 16, width: 16, mr: 1 }}
                    />
                    <Typography typography="s1" fontWeight="fontWeightMedium">
                      View Docs
                    </Typography>
                  </Button>
                  <Button
                    variant="contained"
                    color="primary"
                    startIcon={<Iconify icon="solar:add-linear" width={16} />}
                    disabled={
                      !RolePermission.SIMULATION_AGENT[PERMISSIONS.CREATE][role]
                    }
                    onClick={handleAddAgent}
                  >
                    <Typography typography="s1" fontWeight="fontWeightMedium">
                      Create agent definition
                    </Typography>
                  </Button>
                </>
              }
            />

            {/* Search + bulk bar */}
            <Box
              sx={{
                display: "flex",
                justifyContent: "space-between",
                alignItems: "center",
                gap: 2,
              }}
            >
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
              {selectedItems.length > 0 ? (
                <SelectionBar
                  count={selectedItems.length}
                  onCancel={handleCancelSelection}
                  actions={[
                    {
                      label: "Delete",
                      icon: "solar:trash-bin-trash-linear",
                      onClick: () => {
                        setDeleteTargets(
                          selectedItems.map((item) => ({ ...item })),
                        );
                        setDeleteDialogOpen(true);
                      },
                      disabled:
                        !RolePermission.SIMULATION_AGENT[PERMISSIONS.DELETE][
                          role
                        ],
                    },
                  ]}
                />
              ) : null}
            </Box>

            {/* Table */}
            {isError ? (
              <ListLoadError
                thing="agent definitions"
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
                  rowSelection={rowSelection}
                  selectionScope={[
                    page,
                    pageSize,
                    searchQuery,
                    debouncedSearchQuery,
                  ]}
                  onRowSelectionChange={setRowSelection}
                  onRowClick={handleRowClick}
                  getRowId={(row) => row.id}
                  enableSelection
                  rowHeight={ROW_HEIGHT.default}
                  emptyMessage="No agent definitions found"
                />

                {/* Pagination */}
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

      <DeleteAgentDefinitionDialog
        open={deleteDialogOpen}
        onClose={() => setDeleteDialogOpen(false)}
        agents={deleteTargets.map((a) => ({
          id: a.id,
          agentName: a.agent_name,
        }))}
        onDeleteSuccess={handleDeleteSuccess}
      />
    </>
  );
}

export default AgentDefinitions;
