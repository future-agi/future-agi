/* eslint-disable react/prop-types */
import { ROW_HEIGHT } from "src/theme/sizes";
import {
  Box,
  Button,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Popover,
  Stack,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { formatDistanceToNow } from "date-fns";
import { enqueueSnackbar } from "notistack";
import PropTypes from "prop-types";
import React, { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";

import EmptyLayout from "src/components/EmptyLayout/EmptyLayout";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import Iconify from "src/components/iconify";
import ListToolbar from "src/components/list-toolbar";
import SvgColor from "src/components/svg-color";
import { DataTable, DataTablePagination } from "src/components/data-table";
import OverflowCellText from "src/components/data-table/OverflowCellText";
import AgentTypeFilter from "src/components/scenarios/AgentTypeFilter";
import { ShowComponent } from "src/components/show";
import CustomDialog from "src/sections/develop-detail/Common/CustomDialog/CustomDialog";

import { useAuthContext } from "src/auth/hooks";
import { useDebounce } from "src/hooks/use-debounce";
import axios, { endpoints } from "src/utils/axios";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";

import { SIMULATION_TYPE } from "./common";

// ── Hover popover with chip list (same pattern as TaskListView) ──

function HoverChipList({ items, label, emptyText, getLabel, getTooltip }) {
  const [anchorEl, setAnchorEl] = useState(null);
  const open = Boolean(anchorEl);

  const resolveLabel = (item) => {
    if (!item) return "—";
    if (typeof item === "string") return item;
    return getLabel ? getLabel(item) : item.name || "—";
  };

  if (!items?.length) {
    return (
      <Typography variant="caption" color="text.disabled">
        {emptyText}
      </Typography>
    );
  }

  const firstItem = resolveLabel(items[0]);
  const remaining = items.length - 1;

  // Plain text, not a bordered tag — these sit inside table cells.
  const itemStyles = {
    color: "text.primary",
    fontWeight: 400,
    fontSize: "12px",
    lineHeight: "18px",
    overflow: "hidden",
    textOverflow: "ellipsis",
    whiteSpace: "nowrap",
  };

  return (
    <>
      <Box
        onMouseEnter={(e) => setAnchorEl(e.currentTarget)}
        onMouseLeave={() => setAnchorEl(null)}
        sx={{
          display: "flex",
          alignItems: "center",
          height: "100%",
          gap: 0.5,
          minWidth: 0,
        }}
      >
        <Typography sx={{ ...itemStyles, maxWidth: 180 }}>
          {firstItem}
        </Typography>
        {remaining > 0 && (
          <Typography
            variant="caption"
            sx={{
              color: "text.subtitle",
              fontSize: "11px",
              pl: 0.5,
              // The first name gives way; the count stays whole.
              flexShrink: 0,
              whiteSpace: "nowrap",
            }}
          >
            +{remaining} other{remaining > 1 ? "s" : ""}
          </Typography>
        )}
      </Box>
      <Popover
        open={open}
        anchorEl={anchorEl}
        onClose={() => setAnchorEl(null)}
        sx={{ pointerEvents: "none" }}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        disableRestoreFocus
        PaperProps={{
          sx: {
            pointerEvents: "auto",
            p: 1.5,
            maxWidth: 360,
            maxHeight: 320,
            overflowY: "auto",
            bgcolor: "background.paper",
            boxShadow: (theme) =>
              theme.customShadows?.dropdown || theme.shadows[8],
            borderRadius: "8px",
          },
        }}
      >
        <Typography
          variant="caption"
          fontWeight={600}
          sx={{ display: "block", mb: 1, color: "text.primary" }}
        >
          {label} ({items.length})
        </Typography>
        <Box sx={{ display: "flex", flexDirection: "column", gap: 0.75 }}>
          {items.map((item, idx) => {
            const labelText = resolveLabel(item);
            const tooltip = getTooltip ? getTooltip(item) : "";
            const chip = (
              <Typography
                sx={{
                  ...itemStyles,
                  alignSelf: "flex-start",
                  maxWidth: "100%",
                }}
              >
                {labelText}
              </Typography>
            );
            return (
              <Box key={idx}>
                {tooltip ? (
                  <Tooltip title={tooltip} placement="right" arrow>
                    <Box sx={{ display: "inline-flex", maxWidth: "100%" }}>
                      {chip}
                    </Box>
                  </Tooltip>
                ) : (
                  chip
                )}
              </Box>
            );
          })}
        </Box>
      </Popover>
    </>
  );
}

// ── Row actions menu (inlined so DataTable cell can stopPropagation) ──

function RunTestActionMenu({ test, onView, onDelete }) {
  const [anchorEl, setAnchorEl] = useState(null);
  const open = Boolean(anchorEl);
  const theme = useTheme();

  const handleOpen = (event) => {
    event.stopPropagation();
    setAnchorEl(event.currentTarget);
  };
  const handleClose = () => setAnchorEl(null);

  return (
    <>
      <Button
        variant="outlined"
        size="small"
        onClick={handleOpen}
        sx={{
          display: "flex",
          gap: 1,
          borderColor: `${theme.palette.divider} !important`,
          minWidth: 71,
        }}
      >
        <SvgColor
          sx={{ bgcolor: "text.disabled", height: 16.5, width: 16.5 }}
          src="/assets/icons/action_buttons/ic_configure.svg"
        />
        <SvgColor
          sx={{
            bgcolor: "text.disabled",
            height: 16.5,
            width: 16.5,
            transform: "rotate(90deg)",
          }}
          src="/assets/icons/custom/lucide--chevron-right.svg"
        />
      </Button>
      <Menu
        anchorEl={anchorEl}
        open={open}
        onClose={handleClose}
        PaperProps={{ sx: { mt: 1, minWidth: 200, p: 0.5 } }}
        transformOrigin={{ horizontal: "right", vertical: "top" }}
        anchorOrigin={{ horizontal: "right", vertical: "bottom" }}
      >
        <MenuItem
          onClick={(e) => {
            e.stopPropagation();
            onView?.(test);
            handleClose();
          }}
          sx={{ px: 1.25, py: 0.75 }}
        >
          <ListItemIcon sx={{ minWidth: "unset", mr: 1 }}>
            <SvgColor
              src="/assets/icons/ic_hide.svg"
              sx={{ width: 16, height: 16 }}
            />
          </ListItemIcon>
          <ListItemText
            primary="View details"
            primaryTypographyProps={{ typography: "s1", fontWeight: 500 }}
          />
        </MenuItem>
        <MenuItem
          onClick={(e) => {
            e.stopPropagation();
            onDelete?.(test);
            handleClose();
          }}
          sx={{ px: 1.25, py: 0.75 }}
        >
          <ListItemIcon sx={{ minWidth: "unset", mr: 1 }}>
            <SvgColor
              src="/assets/icons/ic_delete.svg"
              sx={{ height: 20, width: 20 }}
            />
          </ListItemIcon>
          <ListItemText
            primary="Delete"
            primaryTypographyProps={{ typography: "s1", fontWeight: 500 }}
          />
        </MenuItem>
      </Menu>
    </>
  );
}

// ── Component ──

const RunTestsContent = ({
  simulationType,
  promptTemplateId = null,
  showHeader = true,
  showSearch = true,
  onRowClick: customRowClick = null,
  onCreateClick: customCreateClick = null,
  createButtonText = "Create a Simulation",
  emptyTitle = "No tests found",
  emptyDescription = "Get started by creating your first test to evaluate your AI agents.",
  emptyIcon = "/assets/icons/navbar/ic_evaluate.svg",
  gridRef: externalGridRef = null,
}) => {
  const { role } = useAuthContext();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const [searchQuery, setSearchQuery] = useState("");
  // "" lists every agent type; "voice" or "text" lists one.
  const [agentType, setAgentType] = useState("");
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(25);
  const [testToDelete, setTestToDelete] = useState(null);

  // Every prompt simulation runs as Chat, so a type filter there would only
  // ever list all of them or none.
  const showAgentTypeFilter = simulationType !== SIMULATION_TYPE.PROMPT;

  const debouncedSearchQuery = useDebounce(searchQuery.trim(), 500);

  const invalidate = useCallback(() => {
    queryClient.invalidateQueries({ queryKey: ["run-tests"] });
  }, [queryClient]);

  // Backward-compat shim: expose `ref.current.api.refreshServerSide({ purge })`
  // so existing callers (RunTests.jsx, SimulateContent.jsx) that still use the
  // AG-Grid-style imperative refresh keep working.
  useEffect(() => {
    if (!externalGridRef) return;
    externalGridRef.current = {
      api: {
        refreshServerSide: () => invalidate(),
      },
    };
  }, [externalGridRef, invalidate]);

  const handleRowClick = useCallback(
    (row) => {
      if (!row?.id) return;
      trackEvent(Events.runTestTaskClicked, { [PropertyName.id]: row.id });
      if (customRowClick) {
        customRowClick(row);
      } else {
        navigate(`/dashboard/simulate/test/${row.id}`);
      }
    },
    [customRowClick, navigate],
  );

  const { mutate: deleteTest, isPending: deleteTestPending } = useMutation({
    mutationFn: (data) => axios.delete(endpoints.runTests.detail(data.id)),
    onSuccess: () => {
      enqueueSnackbar({
        message: "Test deleted successfully",
        variant: "success",
      });
      setTestToDelete(null);
      invalidate();
    },
  });

  const handleDeleteTest = useCallback((data) => setTestToDelete(data), []);

  const handleAddRunTest = useCallback(() => {
    trackEvent(Events.runTestCreatenewtaskClicked, {
      [PropertyName.click]: true,
    });
    customCreateClick?.();
  }, [customCreateClick]);

  const queryParams = useMemo(() => {
    const params = {
      page: page + 1,
      limit: pageSize,
      search: debouncedSearchQuery,
      simulation_type: simulationType,
      summary: true,
    };
    if (simulationType === SIMULATION_TYPE.PROMPT && promptTemplateId) {
      params.prompt_template_id = promptTemplateId;
    }
    if (agentType) {
      params.agent_type = agentType;
    }
    return params;
  }, [
    page,
    pageSize,
    debouncedSearchQuery,
    simulationType,
    promptTemplateId,
    agentType,
  ]);

  const { isPending, isError, isFetching, refetch, data } = useQuery({
    queryKey: [
      "run-tests",
      simulationType,
      promptTemplateId,
      page,
      pageSize,
      debouncedSearchQuery,
      agentType,
    ],
    queryFn: () => axios.get(endpoints.runTests.list, { params: queryParams }),
    select: (d) => d.data,
    keepPreviousData: true,
  });

  const items = useMemo(() => data?.results ?? [], [data]);
  const total = data?.count ?? 0;

  // The first-run screen is only for a list with no simulations at all. A
  // search or agent type that matches nothing keeps the toolbar and its
  // actions, so it can be changed back.
  const hasFilters = debouncedSearchQuery !== "" || agentType !== "";
  const showEmptyScreen = !isPending && data && total === 0 && !hasFilters;

  // A narrower list can have fewer pages than the one being shown.
  const handleAgentTypeChange = useCallback((value) => {
    setAgentType(value);
    setPage(0);
  }, []);
  // A failed list must read as an error, not as "No tests found". A failed
  // refresh keeps the list already on screen; only a failed read with nothing
  // to show gets the error line and Try again.
  const showError = isError && data === undefined;

  const canManage =
    RolePermission.SIMULATION_AGENT[PERMISSIONS.UPDATE][role] &&
    RolePermission.SIMULATION_AGENT[PERMISSIONS.DELETE][role];

  const columns = useMemo(() => {
    const cols = [
      {
        id: "name",
        accessorKey: "name",
        header: "Name",
        meta: { flex: 1.4 },
        // Every column's minimum (778 px) fits the 784 px a 1024 px window
        // leaves the table (1024 - 200 menu - 2 x 16 padding, less the 8 px
        // bar when the rows scroll), settings button included; wider
        // windows give the room to the four name columns. A long name ends
        // in an ellipsis and shows whole on hover or when its cell takes
        // focus.
        minSize: 148,
        enableSorting: false,
        cell: ({ getValue }) => (
          <OverflowCellText
            text={getValue()}
            sx={{ fontWeight: 500, color: "text.primary" }}
          />
        ),
      },
      {
        id: "agent",
        accessorKey: "agent_definition_detail",
        header: "Agent",
        meta: { flex: 1 },
        minSize: 124,
        enableSorting: false,
        cell: ({ row }) => {
          const agent = row.original.agent_definition_detail;
          if (!agent?.agent_name) {
            return (
              <Typography variant="caption" color="text.disabled">
                —
              </Typography>
            );
          }
          const tooltip = [
            `Name: ${agent.agent_name}`,
            agent.agent_type ? `Type: ${agent.agent_type}` : null,
            agent.provider ? `Provider: ${agent.provider}` : null,
            agent.contact_number ? `Phone: ${agent.contact_number}` : null,
          ]
            .filter(Boolean)
            .join("\n");
          return (
            <Tooltip
              title={<Box sx={{ whiteSpace: "pre-line" }}>{tooltip}</Box>}
              placement="top"
              arrow
            >
              <Typography
                variant="body2"
                noWrap
                sx={{ fontSize: 12, color: "text.primary" }}
              >
                {agent.agent_name}
              </Typography>
            </Tooltip>
          );
        },
      },
      {
        id: "scenarios",
        accessorKey: "scenarios_detail",
        header: "Scenarios",
        meta: { flex: 1.2 },
        minSize: 140,
        enableSorting: false,
        cell: ({ row }) => (
          <HoverChipList
            items={row.original.scenarios_detail || []}
            label="Scenarios"
            emptyText="—"
            getLabel={(item) => item.name}
            getTooltip={(item) =>
              [
                item.name ? `Name: ${item.name}` : null,
                item.scenario_type_display
                  ? `Type: ${item.scenario_type_display}`
                  : item.scenario_type
                    ? `Type: ${item.scenario_type}`
                    : null,
                item.dataset_rows != null
                  ? `Datapoints: ${item.dataset_rows}`
                  : null,
                item.description ? `\n${item.description}` : null,
              ]
                .filter(Boolean)
                .join("\n")
            }
          />
        ),
      },
      {
        id: "evals",
        accessorKey: "evals_detail",
        header: "Evals",
        meta: { flex: 1.2 },
        minSize: 124,
        enableSorting: false,
        cell: ({ row }) => (
          <HoverChipList
            items={row.original.evals_detail || []}
            label="Evals"
            emptyText="—"
            getLabel={(item) => item.name}
            getTooltip={(item) =>
              [
                item.name ? `Name: ${item.name}` : null,
                item.model_type ? `Model: ${item.model_type}` : null,
                item.status ? `Status: ${item.status}` : null,
                item.eval_group ? `Group: ${item.eval_group}` : null,
              ]
                .filter(Boolean)
                .join("\n")
            }
          />
        ),
      },
      {
        id: "last_run_at",
        accessorKey: "last_run_at",
        header: "Last Run",
        // "less than a minute ago" (127.5 px at 12 px/400 Inter), whole.
        size: 150,
        enableSorting: false,
        cell: ({ row }) => {
          const v = row.original.last_run_at;
          return (
            <Typography
              variant="body2"
              color="text.secondary"
              noWrap
              sx={{ fontSize: 12 }}
            >
              {v ? formatDistanceToNow(new Date(v), { addSuffix: true }) : "-"}
            </Typography>
          );
        },
      },
    ];
    if (canManage) {
      cols.push({
        id: "actions",
        accessorKey: "id",
        header: "",
        // The 71 px settings button.
        size: 92,
        enableSorting: false,
        cell: ({ row }) => (
          <Box
            onClick={(e) => e.stopPropagation()}
            sx={{ display: "flex", alignItems: "center" }}
          >
            <RunTestActionMenu
              test={row.original}
              onView={handleRowClick}
              onDelete={handleDeleteTest}
            />
          </Box>
        ),
      });
    }
    return cols;
  }, [canManage, handleRowClick, handleDeleteTest]);

  return (
    <>
      <Box
        sx={{
          display: "flex",
          backgroundColor: showHeader ? "background.paper" : "transparent",
          flexDirection: "column",
          height: "100%",
          gap: 1.5,
          minHeight: 0,
          overflow: "hidden",
        }}
      >
        <ShowComponent condition={showHeader}>
          <Box
            sx={{
              display: "flex",
              justifyContent: "space-between",
              alignItems: "center",
            }}
          >
            <Box>
              <Typography typography="m2" fontWeight={600}>
                Run Simulation
              </Typography>
              <Typography typography="s1" color="text.secondary">
                Run your agent through scenarios at scale and score every
                conversation with your evals.
              </Typography>
            </Box>
          </Box>
        </ShowComponent>

        {showEmptyScreen ? (
          <EmptyLayout
            title={emptyTitle}
            description={emptyDescription}
            action={
              <Button
                variant="contained"
                startIcon={<Iconify icon="solar:add-linear" />}
                onClick={handleAddRunTest}
                sx={{
                  bgcolor: "primary.main",
                  "&:hover": { bgcolor: "primary.dark" },
                }}
                disabled={
                  !RolePermission.SIMULATION_AGENT[PERMISSIONS.CREATE][role]
                }
              >
                {createButtonText}
              </Button>
            }
            icon={emptyIcon}
          />
        ) : (
          <>
            {/* Search, agent type, then the actions on the right. */}
            <ListToolbar flexWrap="wrap" rowGap={1} sx={{ pt: 0, pb: 0 }}>
              <ShowComponent condition={showSearch}>
                <FormSearchField
                  value={searchQuery}
                  onChange={(e) => {
                    setSearchQuery(e.target.value);
                    setPage(0);
                  }}
                  size="small"
                  placeholder="Search"
                  sx={{
                    minWidth: "250px",
                    "& .MuiOutlinedInput-root": { height: "30px" },
                  }}
                />
              </ShowComponent>
              <ShowComponent condition={showAgentTypeFilter}>
                <AgentTypeFilter
                  value={agentType}
                  onChange={handleAgentTypeChange}
                />
              </ShowComponent>
              <Box sx={{ flex: 1 }} />
              <Box sx={{ display: "flex", gap: 1.5, alignItems: "center" }}>
                <ShowComponent condition={showHeader}>
                  <Button
                    variant="outlined"
                    size="small"
                    sx={{
                      color: "text.primary",
                      borderColor: "divider",
                    }}
                    startIcon={
                      <SvgColor src="/assets/icons/ic_docs_single.svg" />
                    }
                    component="a"
                    href="https://docs.futureagi.com/docs/simulation"
                    target="_blank"
                  >
                    View Docs
                  </Button>
                </ShowComponent>
                <Button
                  variant="contained"
                  startIcon={<Iconify icon="solar:add-linear" />}
                  onClick={handleAddRunTest}
                  sx={{
                    bgcolor: "primary.main",
                    color: "primary.contrastText",
                    "&:hover": { bgcolor: "primary.dark" },
                  }}
                  disabled={
                    !RolePermission.SIMULATION_AGENT[PERMISSIONS.CREATE][role]
                  }
                >
                  {createButtonText}
                </Button>
              </Box>
            </ListToolbar>

            {showError ? (
              <Box
                sx={{
                  flex: 1,
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "center",
                }}
              >
                <Stack spacing={1.5} alignItems="center">
                  <Stack spacing={0.5} alignItems="center">
                    <Typography
                      sx={{ typography: "s2", color: "text.secondary" }}
                    >
                      Couldn&apos;t load your simulations.
                    </Typography>
                    <Typography
                      sx={{ typography: "s3", color: "text.subtitle" }}
                    >
                      Something went wrong loading the list.
                    </Typography>
                  </Stack>
                  <Button
                    variant="contained"
                    color="primary"
                    size="small"
                    disabled={isFetching}
                    onClick={() => refetch()}
                  >
                    Try again
                  </Button>
                </Stack>
              </Box>
            ) : (
              <>
                {/* Table */}
                <DataTable
                  columns={columns}
                  data={items}
                  isLoading={isPending}
                  rowCount={total}
                  onRowClick={handleRowClick}
                  getRowId={(row) => row.id}
                  rowHeight={ROW_HEIGHT.default}
                  showScrollbar
                  pinnedRight="actions"
                  emptyMessage="No tests found"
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

      <CustomDialog
        title={"Delete selected test?"}
        open={Boolean(testToDelete)}
        actionButton={"Delete"}
        onClickAction={() => deleteTest(testToDelete)}
        onClose={() => setTestToDelete(null)}
        loading={deleteTestPending}
        color="error"
      >
        <Box>
          <Box
            sx={{
              mt: 2,
              p: 2,
              bgcolor: "background.default",
              borderRadius: 1,
            }}
          >
            <Typography variant="subtitle2" color="text.secondary">
              Test Name:
            </Typography>
            <Typography variant="body2" fontWeight="medium">
              {testToDelete?.name}
            </Typography>
          </Box>
          <Typography
            typography="s2"
            color="text.secondary"
            sx={{ mt: 2, mx: 1 }}
          >
            This action cannot be undone*
          </Typography>
        </Box>
      </CustomDialog>
    </>
  );
};

RunTestsContent.propTypes = {
  simulationType: PropTypes.oneOf(Object.values(SIMULATION_TYPE)),
  promptTemplateId: PropTypes.string,
  showHeader: PropTypes.bool,
  showSearch: PropTypes.bool,
  onRowClick: PropTypes.func,
  onCreateClick: PropTypes.func,
  createButtonText: PropTypes.string,
  emptyTitle: PropTypes.string,
  emptyDescription: PropTypes.string,
  emptyIcon: PropTypes.string,
  gridRef: PropTypes.object,
};

export default RunTestsContent;
