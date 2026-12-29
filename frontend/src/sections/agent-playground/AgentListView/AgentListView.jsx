import SelectionBar from "src/components/selection-bar";
import PropTypes from "prop-types";
import {
  Avatar,
  AvatarGroup,
  Box,
  Button,
  Checkbox,
  Stack,
  Typography,
  useMediaQuery,
} from "@mui/material";
import { LoadingButton } from "@mui/lab";
import React, { useCallback, useMemo, useState } from "react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useNavigate } from "react-router";
import { format } from "date-fns";
import {
  fmtTimeAbsolute,
  fmtTimeRelative,
} from "src/sections/common/format/fmt";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import SvgColor from "src/components/svg-color";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import { DataTable, DataTablePagination } from "src/components/data-table";
import OverflowCellText from "src/components/data-table/OverflowCellText";
import { useDebounce } from "src/hooks/use-debounce";
import axios, { endpoints } from "src/utils/axios";
import { useAgentPlaygroundStoreShallow } from "../store";
import useCanEditAgent from "../hooks/useCanEditAgent";
import DeleteAgentsDialog from "../components/DeleteAgentsDialog";
import {
  useCreateGraph,
  useDeleteGraphs,
} from "../../../api/agent-playground/agent-playground";
import ListToolbar from "src/components/list-toolbar";
import PageHeader from "src/components/page-header";
import ListLoadError from "src/sections/common/ux/ListLoadError";
import AgentEmptyState from "../AgentEmptyState";

import { isPrototypeMode } from "src/utils/prototype";

// L7c merge (walk sv2-run-cd d02): Create Agent posts an unmocked
// /agent-playground/graphs/ and opens a builder with no version, so the
// prototype build offers no Create Agent (the seeded Support Agent stays).

const PAGE_SIZE_DEFAULT = 25;

const mapGraph = (graph) => {
  const createdByRaw = graph.created_by ?? graph.createdBy;
  return {
    id: graph.id,
    name: graph.name,
    description: graph.description,
    noOfNodes: graph.node_count ?? graph.nodeCount ?? 0,
    createdBy:
      (typeof createdByRaw === "object" ? createdByRaw?.name : createdByRaw) ??
      "",
    collaborators: graph.collaborators || [],
    activeVersionId: graph.active_version_id ?? graph.activeVersionId ?? null,
    created: graph.created_at,
    updated: graph.updated_at,
  };
};

// "1 Nov": day and month name, never read as month-first.
const shortDate = (value) => {
  try {
    return format(new Date(value), "d MMM");
  } catch {
    return "";
  }
};

function AgentCardList({ items, loading, selected, onToggle, onOpen }) {
  return (
    <Stack
      component="ul"
      aria-label="Agents"
      aria-busy={loading}
      gap={1}
      sx={{
        opacity: loading ? 0.5 : 1,
        listStyle: "none",
        m: 0,
        p: 0,
        overflowY: "auto",
        flex: 1,
        minHeight: 0,
      }}
    >
      {items.length === 0 && !loading && (
        <Typography variant="body2" color="text.secondary" sx={{ p: 2 }}>
          No agents found
        </Typography>
      )}
      {items.map((row) => (
        <Box
          component="li"
          key={row.id}
          onClick={() => onOpen(row)}
          sx={{
            display: "flex",
            alignItems: "flex-start",
            gap: 0.5,
            p: 1,
            border: "1px solid",
            borderColor: selected[row.id] ? "primary.main" : "divider",
            borderRadius: 1,
            bgcolor: selected[row.id] ? "action.selected" : "background.paper",
            cursor: "pointer",
            minWidth: 0,
          }}
        >
          <Checkbox
            size="small"
            checked={Boolean(selected[row.id])}
            onClick={(e) => e.stopPropagation()}
            onChange={() => onToggle(row.id)}
            inputProps={{ "aria-label": `Select ${row.name}` }}
            sx={{ p: 0.5 }}
          />
          <Stack gap={0.5} sx={{ flex: 1, minWidth: 0 }}>
            <Typography
              typography="s1"
              fontWeight="fontWeightSemiBold"
              sx={{ overflowWrap: "anywhere" }}
            >
              {row.name}
            </Typography>
            <Typography typography="s2" color="text.secondary">
              {`${row.noOfNodes} ${row.noOfNodes === 1 ? "node" : "nodes"}`}
              {row.createdBy ? ` · ${row.createdBy}` : ""}
              {row.created ? ` · Created ${shortDate(row.created)}` : ""}
              {row.updated ? ` · Updated ${fmtTimeRelative(row.updated)}` : ""}
            </Typography>
          </Stack>
        </Box>
      ))}
    </Stack>
  );
}
AgentCardList.propTypes = {
  items: PropTypes.array.isRequired,
  loading: PropTypes.bool.isRequired,
  selected: PropTypes.object.isRequired,
  onToggle: PropTypes.func.isRequired,
  onOpen: PropTypes.func.isRequired,
};

export default function AgentListView({ embedded = false }) {
  const navigate = useNavigate();
  // On a phone each agent is a card (as on the Datasets list), not a table
  // cut off after "Created by".
  const phone = useMediaQuery("(max-width:767.95px)");
  const { setCurrentAgent } = useAgentPlaygroundStoreShallow((s) => ({
    setCurrentAgent: s.setCurrentAgent,
  }));

  const [searchQuery, setSearchQuery] = useState("");
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(PAGE_SIZE_DEFAULT);
  const [rowSelection, setRowSelection] = useState({});
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  const [deleteTargets, setDeleteTargets] = useState([]);

  const debouncedSearch = useDebounce(searchQuery.trim(), 500);

  const { data, isLoading, isPlaceholderData, isError, error, refetch } =
    useQuery({
      queryKey: [
        "agent-playground",
        "graphs",
        { page: page + 1, search: debouncedSearch, pageSize },
      ],
      queryFn: () =>
        axios.get(endpoints.agentPlayground.listGraphs, {
          params: {
            page_number: page + 1,
            page_size: pageSize,
            ...(debouncedSearch && { search: debouncedSearch }),
          },
        }),
      select: (d) => d.data?.result,
      placeholderData: keepPreviousData,
      // The page shows its own error with Try again: no second toast.
      meta: { errorHandled: true },
    });

  const items = useMemo(() => (data?.graphs ?? []).map(mapGraph), [data]);
  const total = data?.metadata?.total_count ?? 0;

  const selectedItems = useMemo(
    () => items.filter((item) => rowSelection[item.id]),
    [rowSelection, items],
  );

  const selectedCount = selectedItems.length;

  const deleteMutation = useDeleteGraphs({
    onSuccess: () => {
      setDeleteDialogOpen(false);
      setRowSelection({});
    },
  });

  const handleDeleteConfirm = () => {
    const ids = deleteTargets.map((item) => item.id);
    if (!ids.length) return;
    deleteMutation.mutate({ ids });
  };

  const { mutate: createAgent, isPending: isCreatingAgent } = useCreateGraph({
    navigate,
    setCurrentAgent,
  });

  const { canCreate: canCreateAgent, canDelete: canDeleteAgent } =
    useCanEditAgent();

  const handleRowClick = useCallback(
    (row) => {
      if (!row?.activeVersionId) {
        navigate(`/dashboard/agents/playground/${row.id}/build`);
      } else {
        navigate(
          `/dashboard/agents/playground/${row.id}/build?version=${row.activeVersionId}`,
        );
      }
    },
    [navigate],
  );

  const columns = useMemo(
    () => [
      {
        id: "name",
        accessorKey: "name",
        header: "Agent Name",
        meta: { flex: 2 },
        // Every column's minimum, the checkbox's 50 included (764 px), fits
        // the 776 px table a 1024 px window leaves (1024 - 200 menu -
        // 2 x 24 padding), even after the grid takes its 8 px bar out of
        // that width when rows scroll, so nothing hides past the right edge.
        // Wider windows give the room to the name and Created by: about
        // 120 px at 1024, 319 at 1280, 425 at 1440. A longer name ends in an
        // ellipsis and shows whole on hover or when its cell takes focus.
        minSize: 116,
        enableSorting: false,
        cell: ({ getValue }) => (
          <Box
            data-testid="agent-name-link"
            sx={{
              minWidth: 0,
              width: 1,
              color: "primary.main",
              fontWeight: 500,
              ".MuiDataGrid-row:hover &": {
                textDecoration: "underline",
              },
            }}
          >
            <OverflowCellText text={getValue()} sx={{ fontWeight: 500 }} />
          </Box>
        ),
      },
      {
        id: "noOfNodes",
        accessorKey: "noOfNodes",
        header: "Nodes",
        size: 90,
        enableSorting: false,
        cell: ({ getValue }) => (
          <Typography variant="body2" sx={{ fontSize: 11 }}>
            {getValue()}
          </Typography>
        ),
      },
      {
        id: "createdBy",
        accessorKey: "createdBy",
        header: "Created by",
        meta: { flex: 1 },
        // Room for the whole header; at 72 px it read "Created...".
        minSize: 100,
        enableSorting: false,
        cell: ({ getValue }) => (
          <Typography variant="body2" noWrap sx={{ fontSize: 11 }}>
            {getValue() || "-"}
          </Typography>
        ),
      },
      {
        id: "collaborators",
        accessorKey: "collaborators",
        header: "Collaborators",
        // Two avatars and "+N" (or three) fit, and the whole header.
        size: 100,
        enableSorting: false,
        cell: ({ getValue }) => {
          const collabs = getValue();
          if (!collabs || collabs.length === 0) {
            return (
              <Typography
                variant="body2"
                color="text.secondary"
                sx={{ fontSize: 11 }}
              >
                -
              </Typography>
            );
          }
          return (
            <AvatarGroup
              max={3}
              sx={{
                justifyContent: "flex-start",
                "& .MuiAvatar-root": {
                  width: 24,
                  height: 24,
                  fontSize: 11,
                },
              }}
            >
              {collabs.map((c, i) => (
                <CustomTooltip
                  size="small"
                  arrow
                  key={i}
                  title={
                    c?.name
                      ? `${c.name} · ${c?.email ?? ""}`.replace(/ · $/, "")
                      : c?.email
                  }
                  show
                >
                  <Avatar
                    data-avatar-tile="theme"
                    sx={{
                      width: 24,
                      height: 24,
                      fontSize: 11,
                      fontWeight: 600,
                      // A hairline in the divider colour, so the light tile
                      // stays visible on the white row.
                      boxShadow: (theme) =>
                        `0 0 0 1px ${theme.palette.divider}`,
                    }}
                  >
                    {(c?.name?.[0] || "?").toUpperCase()}
                  </Avatar>
                </CustomTooltip>
              ))}
            </AvatarGroup>
          );
        },
      },
      {
        id: "created",
        accessorKey: "created",
        header: "Created",
        // Every "d MMM yyyy, h:mm a" value whole at 12 px/400 Inter, within
        // the 154 px the old "dd-MM-yyyy, h:mm a" needed (the cell's 2 x 10 px
        // padding and 1 px for rounding included).
        size: 154,
        enableSorting: false,
        cell: ({ getValue }) => {
          const val = getValue();
          if (!val)
            return (
              <Typography variant="body2" color="text.disabled">
                -
              </Typography>
            );
          try {
            // Day, month name, year: never read as month-first. The exact
            // time (with its zone) is in the title.
            return (
              <Typography
                variant="body2"
                noWrap
                title={fmtTimeAbsolute(val)}
                sx={{ fontSize: 11 }}
              >
                {format(new Date(val), "d MMM yyyy, h:mm a")}
              </Typography>
            );
          } catch {
            return (
              <Typography variant="body2" color="text.disabled">
                -
              </Typography>
            );
          }
        },
      },
      {
        id: "updated",
        accessorKey: "updated",
        header: "Updated",
        // As Created at.
        size: 154,
        enableSorting: false,
        cell: ({ getValue }) => {
          const val = getValue();
          if (!val)
            return (
              <Typography variant="body2" color="text.disabled">
                -
              </Typography>
            );
          try {
            // Relative, so it differs from Created at at a glance; the exact
            // time is in the title.
            return (
              <Typography
                variant="body2"
                noWrap
                title={fmtTimeAbsolute(val)}
                sx={{ fontSize: 11 }}
              >
                {fmtTimeRelative(val)}
              </Typography>
            );
          } catch {
            return (
              <Typography variant="body2" color="text.disabled">
                -
              </Typography>
            );
          }
        },
      },
    ],
    [],
  );

  return (
    <Box
      sx={{
        height: "100%",
        display: "flex",
        flexDirection: "column",
        p: embedded ? 0 : 2,
        overflow: "hidden",
        minHeight: 0,
      }}
    >
      {/* Header — the Agents landing supplies its own when embedded. */}
      {!embedded && (
        <PageHeader
          title="Agent playground"
          description="Break down complex tasks into sequential steps that build upon each other"
          sx={{ mb: 0 }}
          actions={
            <Button
              variant="outlined"
              size="small"
              sx={{ minWidth: 105 }}
              component="a"
              href="https://docs.futureagi.com/docs/agent-playground"
              target="_blank"
            >
              <SvgColor
                src="/assets/icons/agent/docs.svg"
                sx={{ height: 14, width: 14, mr: 1 }}
              />
              <Typography typography="s2" fontWeight="fontWeightMedium">
                View Docs
              </Typography>
            </Button>
          }
        />
      )}

      {/* Search + bulk actions / create */}
      <ListToolbar
        sx={
          phone
            ? {
                flexWrap: "wrap",
                gap: 1,
                "& > :not(style) ~ :not(style)": { ml: 0 },
              }
            : undefined
        }
      >
        {!isError && (
          <FormSearchField
            searchQuery={searchQuery}
            onChange={(e) => {
              setSearchQuery(e.target.value);
              setPage(0);
            }}
            size="small"
            placeholder="Search"
            // A phone's search is as wide as its cards; the icon sits close to
            // the placeholder (the field's own gap is wide).
            sx={{
              width: phone ? "100%" : 280,
              "& .MuiOutlinedInput-input": { pl: 0.5 },
            }}
          />
        )}
        {!phone && <Box data-testid="toolbar-spacer" sx={{ flex: 1 }} />}
        {selectedCount > 0 ? (
          <SelectionBar
            count={selectedCount}
            onCancel={() => setRowSelection({})}
            actions={[
              {
                label: "Delete",
                icon: "solar:trash-bin-trash-linear",
                onClick: () => {
                  setDeleteTargets(selectedItems.map((item) => ({ ...item })));
                  setDeleteDialogOpen(true);
                },
                disabled: !canDeleteAgent,
                tooltip: canDeleteAgent
                  ? undefined
                  : "You don't have permission to delete agents.",
              },
            ]}
          />
        ) : embedded ? null : (
          <Box
            sx={{ display: "flex", gap: 2, alignItems: "center", ml: "auto" }}
          >
            {isPrototypeMode() ? null : (
              <CustomTooltip
                show={!canCreateAgent || isError}
                type=""
                size="small"
                title={
                  isError
                    ? "The agents list didn't load."
                    : "You don't have permission to create agents."
                }
                arrow
              >
                <span>
                  <LoadingButton
                    variant="contained"
                    color="primary"
                    size="small"
                    loading={isCreatingAgent}
                    onClick={() => createAgent()}
                    disabled={!canCreateAgent || isError}
                    startIcon={
                      <SvgColor src="/assets/icons/ic_add.svg" width={18} />
                    }
                  >
                    Create Agent
                  </LoadingButton>
                </span>
              </CustomTooltip>
            )}
          </Box>
        )}
      </ListToolbar>

      {/* Table */}
      {isError ? (
        <ListLoadError thing="agents" error={error} onRetry={() => refetch()} />
      ) : !isLoading &&
        !isPlaceholderData &&
        total === 0 &&
        !debouncedSearch &&
        !searchQuery ? (
        // The same first-run state a fresh visit shows (AgentView).
        <AgentEmptyState />
      ) : (
        <>
          {phone && !isLoading ? (
            <AgentCardList
              items={items}
              loading={isPlaceholderData}
              selected={rowSelection}
              onToggle={(id) =>
                setRowSelection((prev) => {
                  const next = { ...prev };
                  if (next[id]) delete next[id];
                  else next[id] = true;
                  return next;
                })
              }
              onOpen={handleRowClick}
            />
          ) : (
            <DataTable
              columns={columns}
              data={items}
              isLoading={isLoading || isPlaceholderData}
              rowCount={total}
              rowSelection={rowSelection}
              selectionScope={[page, pageSize, searchQuery, debouncedSearch]}
              onRowSelectionChange={setRowSelection}
              onRowClick={handleRowClick}
              getRowId={(row) => row.id}
              enableSelection
              selectOnHover
              strongHeader
              showScrollbar
              emptyMessage="No agents found"
            />
          )}

          {/* Pagination: only when there is more than one page */}
          {total > pageSize && (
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
          )}
        </>
      )}

      <DeleteAgentsDialog
        open={deleteDialogOpen}
        onClose={() => {
          if (!deleteMutation.isPending) setDeleteDialogOpen(false);
        }}
        onConfirm={handleDeleteConfirm}
        agentCount={deleteTargets.length}
        isLoading={deleteMutation.isPending}
      />
    </Box>
  );
}

AgentListView.propTypes = { embedded: PropTypes.bool };
