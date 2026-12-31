import { ClosableDialog } from "src/components/custom-dialog";
import SelectionBar from "src/components/selection-bar";
import {
  Box,
  Button,
  DialogTitle,
  DialogContent,
  DialogActions,
  InputAdornment,
  TextField,
  Typography,
} from "@mui/material";
import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { Helmet } from "react-helmet-async";
import GridTable from "./GridTable";
import {
  getWorkspaceQueryOptions,
  workspaceDirectoryKey,
} from "./getWorkspaceQueryOptions";
import { useQueryClient } from "@tanstack/react-query";
import { fDateTimeLocal } from "src/utils/format-time";
import { LocalDateTime } from "src/components/date-time/LocalDateTime";
import AllActionForm from "./AllActionForm";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import Iconify from "src/components/iconify";
import logger from "src/utils/logger";
import PropTypes from "prop-types";
import { useNavigate } from "react-router";
import { APP_CONSTANTS, RESPONSE_CODES } from "src/utils/constants";
import { useCreateWorkspace } from "src/api/workspaces/create";
import { useSnackbar } from "notistack";
import { useOrganization } from "src/contexts/OrganizationContext";
import { isPrototypeMode } from "src/utils/prototype";
import ListLoadError from "src/sections/common/ux/ListLoadError";

const SelectionHeader = (props) => {
  const onCheckboxClick = (e) => {
    logger.debug("onCheckboxClick", e);
    e.stopPropagation(); // Stop event from reaching the header
    const api = props.api;
    const { selectAll } = api.getServerSideSelectionState();
    if (selectAll) {
      api.setServerSideSelectionState({ selectAll: false, toggledNodes: [] });
    } else {
      api.setServerSideSelectionState({ selectAll: true, toggledNodes: [] });
    }
  };

  return (
    <div className="">
      <div onClick={onCheckboxClick} className=""></div>
    </div>
  );
};

SelectionHeader.propTypes = {
  api: PropTypes.shape({
    getServerSideSelectionState: PropTypes.func.isRequired,
    setServerSideSelectionState: PropTypes.func.isRequired,
  }).isRequired,
};

// The list API accepts one scalar ordering field. Response date aliases must
// map to model fields; admin names and updated_at are not sortable there.
const WORKSPACE_SORT_FIELDS = {
  display_name: "display_name",
  start_data: "created_at",
};

const selectionColumnDef = {
  pinned: true,
  lockPinned: true,
  sortable: false,
  headerComponent: SelectionHeader,
};

const WorkSpaceManagement = () => {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { enqueueSnackbar } = useSnackbar();
  const { orgLevel } = useOrganization();
  // L7c g1 (settings:pages): the prototype mocks no workspace creation, so
  // the button is absent there rather than a door that does nothing.
  const canCreateWorkspace =
    typeof orgLevel === "number" && orgLevel >= 8 && !isPrototypeMode();
  // L7c g1 (settings:pages): no workspace invite is mocked either, so the
  // prototype has no row selection whose only action is Share invite.
  const canInvite = !isPrototypeMode();
  const gridApiRef = useRef(null);
  const loadGenerationRef = useRef(0);
  const [loadError, setLoadError] = useState(null);
  const [searchQuery, setSearchQuery] = useState("");
  const [toggledNodes, setToggleNodes] = useState([]);
  const [selectedAll, setSelectedAll] = useState(false);
  const [inviteOpen, setInviteOpen] = useState(null);
  const [createOpen, setCreateOpen] = useState(false);
  const [newWorkspaceName, setNewWorkspaceName] = useState("");

  const createMutation = useCreateWorkspace({
    onSuccess: () => {
      enqueueSnackbar("Workspace created", { variant: "success" });
      setCreateOpen(false);
      setNewWorkspaceName("");
      setLoadError(null);
      queryClient.invalidateQueries({ queryKey: workspaceDirectoryKey });
      gridApiRef?.current?.api?.refreshServerSide({ purge: true });
    },
    onError: (err) => {
      // The app's shared error message already gives the server's reason.
      if (err?.result || err?.statusCode === RESPONSE_CODES.PAYMENT_REQUIRED)
        return;
      enqueueSnackbar("Failed to create workspace", { variant: "error" });
    },
  });

  const handleCreateWorkspace = () => {
    if (!newWorkspaceName.trim()) return;
    createMutation.mutate({
      name: newWorkspaceName.trim(),
      display_name: newWorkspaceName.trim(),
      emails: [],
      role: "workspace_admin", // Backend expects lowercase with underscore, not "Workspace Admin"
    });
  };

  const columnDefs = useMemo(
    () => [
      {
        headerName: "Workspace name",
        field: "display_name",
        sortable: true,
        flex: 1,
        valueGetter: (params) =>
          params?.data?.display_name || params?.data?.name || "",
      },
      {
        headerName: "Admin names",
        field: "admin_names.0.name",
        sortable: false,
        flex: 1,
      },
      {
        headerName: "Start date",
        field: "start_data",
        sortable: true,
        flex: 1,
        valueFormatter: (params) => fDateTimeLocal(params.value),
        cellRenderer: (params) => (
          <LocalDateTime
            value={params.value}
            withTime
            emptyText="No start date recorded"
          />
        ),
      },
      {
        headerName: "Last updated date",
        field: "last_update_date",
        sortable: false,
        flex: 1,
        valueFormatter: (params) => fDateTimeLocal(params.value),
        cellRenderer: (params) => (
          <LocalDateTime
            value={params.value}
            withTime
            emptyText="No update date recorded"
          />
        ),
      },
    ],
    [],
  );

  const getDataSource = (queryClient, searchQuery) => {
    const generation = ++loadGenerationRef.current;
    return {
      getRows: async (params) => {
        const { request } = params;
        const pageNumber = Math.floor(request.startRow / 20);
        const primarySort = request?.sortModel?.[0];
        const sortField = WORKSPACE_SORT_FIELDS[primarySort?.colId];
        const sort = sortField
          ? `${primarySort.sort === "desc" ? "-" : ""}${sortField}`
          : undefined;
        const search = searchQuery || "";

        try {
          const queryOptions = getWorkspaceQueryOptions(
            {
              pageNumber,
              sort,
              search: search,
            },
            {},
          );
          const data = await queryClient.fetchQuery({ ...queryOptions });
          const stale = generation !== loadGenerationRef.current;
          const rows = data?.data?.results;
          const totalRows = data?.data?.count;

          if (!stale) {
            setLoadError(null);
            params.api.setGridOption("context", {
              totalRowCount: totalRows,
            });
          }

          params.success({
            rowData: rows || [],
            rowCount: totalRows,
          });
        } catch (e) {
          params.fail();
          if (
            generation === loadGenerationRef.current &&
            (request?.startRow ?? 0) === 0
          ) {
            setLoadError(e);
          }
        }
      },
    };
  };

  const handleRetry = useCallback(() => {
    loadGenerationRef.current += 1;
    setLoadError(null);
  }, []);

  const getSelectedRowData = useCallback(() => {
    if (!gridApiRef?.current?.api) {
      return [];
    }

    const selectedNodes = gridApiRef.current.api.getSelectedNodes();
    return selectedNodes
      .map((node) => node.data)
      .filter((data) => data !== undefined);
  }, []);

  const onHeaderClicked = (params) => {
    logger.info(params);
    // const { api, column, event } = params
    // Check if click is from checkbox - if so, don't handle header click
    // if (event?.target?.classList?.contains("ag-selection-checkbox")) {
    //   return;
    // }
    // if (column?.colId === APP_CONSTANTS.AG_GRID_SELECTION_COLUMN) {
    //   const { selectAll } = api.getServerSideSelectionState();
    //   if (selectAll) {
    //     api.setServerSideSelectionState({ selectAll: false, toggledNodes: [] });
    //     setSelectedAll(false);
    //     setToggleNodes([]);
    //   } else {
    //     api.setServerSideSelectionState({ selectAll: true, toggledNodes: [] });
    //     setSelectedAll(true);
    //     setToggleNodes([]);
    //   }
    // }
  };

  const onRowSelectionChanged = ({ api, context, source }) => {
    logger.debug("onRowSelectionChanged", { api, context, source });
    const totalRowCount = context?.totalRowCount;
    const { selectAll, toggledNodes } = api.getServerSideSelectionState();

    if (selectAll && totalRowCount - toggledNodes.length === 0) {
      api.deselectAll();
    }

    setSelectedAll(selectAll);
    const data = getSelectedRowData();
    // Under select all these are the rows left out of it.
    setToggleNodes(selectAll ? toggledNodes : data);
  };

  const unCheckedHandler = () => {
    setSelectedAll(false);
    setToggleNodes([]);
    gridApiRef?.current?.api?.deselectAll?.();
  };

  useEffect(() => {
    loadGenerationRef.current += 1;
    setLoadError(null);
    if (gridApiRef?.current?.api) {
      const dataSource = getDataSource(queryClient, searchQuery);
      gridApiRef.current?.api?.setGridOption(
        "serverSideDatasource",
        dataSource,
      );
      // Optionally refresh the data
      gridApiRef?.current?.api?.refreshServerSide({ purge: true });
    }
  }, [searchQuery, queryClient]);

  const onGridReady = useCallback(
    (params) => {
      const dataSource = getDataSource(queryClient, searchQuery);
      params.api.setGridOption("serverSideDatasource", dataSource);
      params.api.setGridOption("onSelectionChanged", onRowSelectionChanged);
      params.api.setGridOption("onColumnHeaderClicked", onHeaderClicked);
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [queryClient, searchQuery],
  );

  const selectedCount = useMemo(() => {
    const context = gridApiRef?.current?.api?.getGridOption("context");
    if (selectedAll) {
      return (context?.totalRowCount ?? 0) - toggledNodes.length;
    } else {
      return toggledNodes.length;
    }
  }, [toggledNodes, selectedAll, gridApiRef]);

  return (
    <>
      <Helmet>
        <title>Workspaces</title>
      </Helmet>
      <Box sx={{ paddingX: "2px" }}>
        <Box>
          <Typography
            sx={{
              typography: "m2",
              fontWeight: "fontWeightSemiBold",
              color: "text.primary",
            }}
          >
            Workspaces
          </Typography>
          <Typography
            sx={{
              typography: "s1",
              fontWeight: "fontWeightRegular",
              color: "text.primary",
              marginTop: (theme) => theme.spacing(0.5),
            }}
          >
            Manage your organization workspaces
          </Typography>
        </Box>
        <Box
          sx={{
            paddingX: 0,
            paddingY: 2,
            display: "flex",
            gap: 2,
            width: "100%",
            justifyContent: "space-between",
          }}
        >
          <FormSearchField
            autoFocus
            searchQuery={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            size="small"
            sx={{ width: 400 }}
            placeholder="Search workspaces by name"
            InputProps={{
              startAdornment: (
                <InputAdornment position="start">
                  <Iconify
                    // @ts-ignore
                    icon="solar:magnifier-linear"
                    width={14}
                    sx={{ color: "text.disabled" }}
                  />
                </InputAdornment>
              ),
            }}
          />
          <Box sx={{ display: "flex", gap: 2, alignItems: "center" }}>
            {canInvite && (selectedAll || toggledNodes.length > 0) && (
              <SelectionBar
                count={selectedCount}
                onCancel={() => unCheckedHandler()}
                actions={[
                  {
                    label: "Share invite",
                    icon: "solar:share-linear",
                    onClick: () => setInviteOpen(true),
                  },
                ]}
              />
            )}
            {canCreateWorkspace && (
              <Button
                variant="contained"
                size="medium"
                color="primary"
                onClick={() => setCreateOpen(true)}
                startIcon={
                  <Iconify
                    // @ts-ignore
                    icon="solar:add-linear"
                  />
                }
              >
                Create New Workspace
              </Button>
            )}
          </Box>
        </Box>

        {canInvite && inviteOpen && (
          <AllActionForm
            openActionForm={{ action: "invite-workspace-user" }}
            onClose={() => setInviteOpen(null)}
            gridApi={gridApiRef?.current?.api}
          />
        )}
        {/* tablde data */}
        <Box sx={{ height: "calc(100vh - 160px)" }}>
          {loadError ? (
            <ListLoadError
              thing="workspaces"
              error={loadError}
              onRetry={handleRetry}
            />
          ) : (
            <GridTable
              // @ts-ignore
              onGridReady={onGridReady}
              ref={gridApiRef}
              columnDefs={columnDefs}
              otherGridOption={{
                suppressMultiSort: true,
                ...(canInvite
                  ? {
                      rowSelection: { mode: "multiRow" },
                      selectionColumnDef: selectionColumnDef,
                    }
                  : {}),
                onCellClicked: (params) => {
                  if (
                    params?.column?.getColId() ===
                    APP_CONSTANTS.AG_GRID_SELECTION_COLUMN
                  ) {
                    const selected = params.node.isSelected();
                    params.node.setSelected(!selected);
                    return;
                  } else {
                    navigate(
                      `/dashboard/settings/workspace/${params.data.id}`,
                      {
                        state: {
                          workspaceName:
                            params?.data?.display_name || params?.data?.name,
                        },
                      },
                    );
                  }
                },
              }}
            />
          )}
        </Box>
      </Box>

      <ClosableDialog
        open={createOpen}
        onClose={() => {
          setCreateOpen(false);
          setNewWorkspaceName("");
        }}
        maxWidth={false}
        PaperProps={{ sx: { maxWidth: 720 } }}
        fullWidth
      >
        <DialogTitle>Create New Workspace</DialogTitle>
        <DialogContent>
          <TextField
            autoFocus
            margin="dense"
            label="Workspace Name"
            fullWidth
            value={newWorkspaceName}
            onChange={(e) => setNewWorkspaceName(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") handleCreateWorkspace();
            }}
            placeholder="Enter workspace name"
          />
        </DialogContent>
        <DialogActions>
          <Button
            onClick={() => {
              setCreateOpen(false);
              setNewWorkspaceName("");
            }}
          >
            Cancel
          </Button>
          <Button
            variant="contained"
            onClick={handleCreateWorkspace}
            disabled={!newWorkspaceName.trim() || createMutation.isPending}
          >
            {createMutation.isPending ? "Creating..." : "Create"}
          </Button>
        </DialogActions>
      </ClosableDialog>
    </>
  );
};

export default WorkSpaceManagement;
