/* eslint-disable react-refresh/only-export-components */
import SelectionBar from "src/components/selection-bar";
import ErrorState from "src/components/error-state";
import { Badge, Box, Button, Typography } from "@mui/material";
import { styled } from "@mui/material/styles";
import LoadingButton from "@mui/lab/LoadingButton";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import React, { useRef, useState } from "react";
import axios, { endpoints } from "src/utils/axios";
import { useLocation } from "react-router";
import { Helmet } from "react-helmet-async";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import axiosInstance from "src/utils/axios";
import { useSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import { ConfirmDialog } from "src/components/custom-dialog";
import { observeProjectsPageQuery } from "src/api/project/observe-project-list";
import { getRequestErrorMessage } from "src/utils/errorUtils";

import ExperimentListView from "./ExperimentListView";
import ObserveListView from "./ObserveListView";
import useObserveProjectPermissions from "./useObserveProjectPermissions";
import ProjectObserveContextProvider from "./context/ProjectObserveContextProvider";
import ProjectExperimentContextProvider from "./context/ProjectExperimentContextProvider";
import ProjectRightSection from "./RightSection/ProjectRightSection";
import ProjectFtux from "./ProjectFtux";
import TraceFilterPanel from "../projects/LLMTracing/TraceFilterPanel";
import {
  PROJECT_FILTER_PROPERTIES,
  PROJECT_FILTER_DEFAULT_OPERATORS,
  PROJECT_FILTER_DEFAULT_ROW,
  projectOperatorFilter,
} from "./common";

export const SearchFieldBox = styled(Box)(({ theme }) => ({
  display: "flex",
  alignItems: "center",
  border: `1px solid ${theme.palette.divider}`,
  borderRadius: theme.spacing(0.5),
  height: "38px",
  width: "360px",
  // margin: '0 auto 17px'
}));

export function resolveSelectedProjects(selectedRowsData, loadedProjects) {
  const byId = new Map();
  for (const proj of loadedProjects || []) {
    if (proj && proj.id != null) {
      byId.set(String(proj.id), proj);
    }
  }
  return (selectedRowsData || []).map((entry) => {
    if (entry && typeof entry === "object") {
      const id = entry.id != null ? String(entry.id) : "";
      const matched = id ? byId.get(id) : null;
      return {
        id,
        name: entry.name || matched?.name || id || "Unnamed project",
      };
    }
    const id = entry != null ? String(entry) : "";
    const matched = id ? byId.get(id) : null;
    return {
      id,
      name: matched?.name || id || "Unnamed project",
    };
  });
}

const ProjectWrapperView = () => {
  const [searchQuery, setSearchQuery] = useState("");
  const [observeFirstRun, setObserveFirstRun] = useState(false);
  const [selectedAll, setSelectedAll] = useState(false);
  const [selectedRowsData, setSelectedRowsData] = useState([]);
  const [filterAnchorEl, setFilterAnchorEl] = useState(null);
  const [observeFilters, setObserveFilters] = useState(null);
  const [deleteModalOpen, setDeleteModalOpen] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState({
    ids: [],
    projects: [],
    type: null,
    wrapperQueryKey: [],
  });
  const location = useLocation();
  const gridRef = useRef(null);
  const currentTab = location.pathname.split("/").pop();
  const observePermissions = useObserveProjectPermissions();
  // Only prototype projects skip the Observe role check.
  const canDelete = currentTab === "prototype" || observePermissions.canDelete;
  const { enqueueSnackbar } = useSnackbar();
  const queryClient = useQueryClient();
  const { data, isLoading, isError, error, refetch } = useQuery(
    currentTab === "observe"
      ? // Only the total is read here (first-run or list). The grid's first
        // view is this same query, so the page sends one list request. Keep
        // the app's 5 s freshness for the first-run decision, so a first
        // trace sent from another tab shows up on return.
        { ...observeProjectsPageQuery(), staleTime: 5_000 }
      : {
          queryKey: [`project-${currentTab}-list`],
          queryFn: ({ signal }) =>
            axios.get(endpoints.project.projectExperimentList, {
              signal,
              params: {
                project_type: "experiment",
              },
            }),
          retry: 1,
          select: (response) => response.data,
        },
  );

  // Nothing traced yet: search and filter have nothing to act on, but Add
  // Project stays so a first-run user can still create one.
  const hideListControls = currentTab === "observe" && observeFirstRun;

  const isProjectCount =
    currentTab === "observe"
      ? data?.totalRows > 0
      : data?.result?.projects?.length > 0;

  const handleSearchChange = (e) => {
    setSearchQuery(e.target.value);
  };

  const handleSelectionChanged = (event) => {
    if (!event) {
      setTimeout(() => {
        setSelectedRowsData([]);
      }, 300);
      return;
    }
    if (event?.data?.id) {
      const rowId = event?.data?.id;
      setSelectedRowsData((prevSelectedItems) => {
        const updatedSelectedRowsData = [...prevSelectedItems];

        const rowIndex = updatedSelectedRowsData?.findIndex(
          (row) => row === rowId,
        );

        if (rowIndex === -1) {
          updatedSelectedRowsData.push(event?.data?.id);
        } else {
          updatedSelectedRowsData.splice(rowIndex, 1);
        }

        return updatedSelectedRowsData;
      });
    }
  };

  const clearSelection = () => {
    gridRef.current?.clearSelection?.();
    setSelectedAll(false);
    setSelectedRowsData([]);
  };

  const loadedProjects = (() => {
    const rows = [];
    if (Array.isArray(data?.rows)) rows.push(...data.rows);
    if (Array.isArray(data?.result?.projects)) rows.push(...data.result.projects);
    const cachedObserve = queryClient.getQueriesData({
      queryKey: ["observe-projects"],
    });
    for (const [, cached] of cachedObserve) {
      if (Array.isArray(cached?.rows)) rows.push(...cached.rows);
    }
    return rows;
  })();

  const selectedProjects = resolveSelectedProjects(
    selectedRowsData,
    loadedProjects,
  );

  const handleDelete = () => {
    const ids = selectedRowsData.map((row) =>
      typeof row === "object" && row !== null ? row.id : row,
    );
    setDeleteTarget({
      ids,
      projects: selectedProjects.map((project) => ({ ...project })),
      type: currentTab === "observe" ? "observe" : "experiment",
      wrapperQueryKey: [`project-${currentTab}-list`],
    });
    setDeleteModalOpen(true);
  };

  const { mutate: confirmDelete, isPending: isDeleting } = useMutation({
    mutationFn: () => {
      if (!deleteTarget.ids.length) return Promise.resolve();
      return axiosInstance.delete(endpoints.project.deleteObservePrototype, {
        data: {
          project_ids: deleteTarget.ids,
          project_type: deleteTarget.type,
        },
      });
    },
    onSuccess: () => {
      const filesLength = deleteTarget.ids.length;
      const message =
        filesLength === 1
          ? "Project has been deleted."
          : `${filesLength} Projects have been deleted.`;
      setDeleteModalOpen(false);
      enqueueSnackbar(message, {
        variant: "success",
      });
      queryClient.invalidateQueries({
        queryKey: deleteTarget.wrapperQueryKey,
      });
      queryClient.invalidateQueries({
        queryKey: [
          deleteTarget.type === "observe"
            ? "observe-projects"
            : "experiment-projects",
        ],
      });
      gridRef?.current?.clearSelection?.();
      setSelectedRowsData([]);
      setDeleteTarget({
        ids: [],
        projects: [],
        type: null,
        wrapperQueryKey: [],
      });
    },
    onError: (error) => {
      enqueueSnackbar(
        error?.message ||
          "An unexpected error occurred while deleting projects.",
        {
          variant: "error",
        },
      );
    },
  });

  // The count only decides first-run vs list. While it loads, render the list
  // so its own query runs in parallel and the table shows the only loader.
  // On the observe tab the count shares the grid's first-view query, which
  // later refreshes (reload, delete, focus) also refetch. A failed refresh
  // keeps the earlier total; the grid shows its own error, so only a first
  // read with nothing to show replaces the page.
  if (isError && !(currentTab === "observe" && data !== undefined)) {
    return (
      <ErrorState
        title="Could not load projects"
        detail={getRequestErrorMessage(error, "Could not load projects")}
        onRetry={() => refetch()}
      />
    );
  }

  if (!isLoading && !isProjectCount) {
    return <ProjectFtux />;
  }

  return (
    <ProjectExperimentContextProvider>
      <ProjectObserveContextProvider>
        <Helmet>
          <title>{currentTab === "observe" ? "Tracing" : "Prototype"}</title>
        </Helmet>
        <Box
          sx={{
            backgroundColor: "background.paper",
            height: "100%",
            padding: (theme) => theme.spacing(2),
            display: "flex",
            flexDirection: "column",
            gap: (theme) => theme.spacing(2),
          }}
        >
          <Box
            sx={{
              display: "flex",
              flexDirection: "column",
              gap: (theme) => theme.spacing(0.25),
            }}
          >
            <Typography
              color="text.primary"
              variant="m1"
              fontWeight={"fontWeightSemiBold"}
            >
              {currentTab === "observe" ? "Tracing" : "Prototype"}
            </Typography>
            <Box
              sx={{
                display: "flex",
                gap: (theme) => theme.spacing(0.5),
                alignItems: "center",
              }}
            >
              <Typography
                variant="s2_1"
                color="text.tertiary"
                fontWeight={"fontWeightRegular"}
              >
                Send traces from your agents to inspect every step, debug
                failures and track cost and latency.
              </Typography>
            </Box>
          </Box>

          <Box
            sx={{
              display: "flex",
              flexWrap: "wrap",
              justifyContent: hideListControls ? "flex-end" : "space-between",
              alignItems: "center",
              gap: 1,
            }}
          >
            <Box
              sx={{
                display: hideListControls ? "none" : "flex",
                flexWrap: "wrap",
                alignItems: "center",
                gap: 1,
                minWidth: 0,
                maxWidth: "100%",
              }}
            >
              <FormSearchField
                size="small"
                placeholder="Search"
                searchQuery={searchQuery}
                onChange={handleSearchChange}
                sx={{
                  minWidth: { xs: 0, sm: "250px" },
                  flex: { xs: "1 1 160px", sm: "0 0 auto" },
                  maxWidth: "100%",
                  "& .MuiOutlinedInput-root": { height: "30px" },
                }}
              />
              {currentTab === "observe" && (
                <Button
                  size="small"
                  variant="outlined"
                  startIcon={
                    observeFilters?.length > 0 ? (
                      <Badge variant="dot" color="error" overlap="circular">
                        <Iconify icon="solar:filter-linear" width={14} />
                      </Badge>
                    ) : (
                      <Iconify icon="solar:filter-linear" width={14} />
                    )
                  }
                  onClick={(e) => setFilterAnchorEl(e.currentTarget)}
                  sx={{
                    borderColor: "divider",
                    color: "text.secondary",
                  }}
                >
                  Filter
                </Button>
              )}
            </Box>
            {selectedRowsData.length > 0 ? (
              <SelectionBar
                count={selectedRowsData.length}
                onCancel={clearSelection}
                actions={[
                  {
                    label: "Delete",
                    icon: "solar:trash-bin-trash-linear",
                    onClick: handleDelete,
                    disabled: !canDelete,
                    tooltip: canDelete
                      ? undefined
                      : "Only workspace or organization admins can delete projects.",
                  },
                ]}
              />
            ) : (
              <ProjectRightSection isObserve={currentTab === "observe"} />
            )}
          </Box>

          {currentTab === "observe" ? (
            <>
              <ObserveListView
                ref={gridRef}
                searchQuery={searchQuery}
                onSelectionChanged={handleSelectionChanged}
                selectedAll={selectedAll}
                setSelectedAll={setSelectedAll}
                setSelectedRowsData={setSelectedRowsData}
                filters={observeFilters}
                onFirstRunChange={setObserveFirstRun}
                countPending={isLoading}
              />
              <TraceFilterPanel
                anchorEl={filterAnchorEl}
                open={Boolean(filterAnchorEl)}
                onClose={() => setFilterAnchorEl(null)}
                currentFilters={observeFilters}
                onApply={setObserveFilters}
                properties={PROJECT_FILTER_PROPERTIES}
                categories={[]}
                source="observe"
                showAi={false}
                operatorFilter={projectOperatorFilter}
                defaultOperatorForType={PROJECT_FILTER_DEFAULT_OPERATORS}
                defaultRow={PROJECT_FILTER_DEFAULT_ROW}
              />
            </>
          ) : (
            <ExperimentListView
              ref={gridRef}
              searchQuery={searchQuery}
              setSelectedRowsData={setSelectedRowsData}
            />
          )}
          <ConfirmDialog
            open={canDelete && deleteModalOpen}
            onClose={() => {
              setDeleteModalOpen(false);
              setDeleteTarget({
                ids: [],
                projects: [],
                type: null,
                wrapperQueryKey: [],
              });
            }}
            title="Delete Project"
            content={
              <Box>
                <Typography color="text.secondary">
                  Are you sure you want to delete{" "}
                  {deleteTarget.projects.length === 1
                    ? `project "${deleteTarget.projects[0].name}"?`
                    : `these ${deleteTarget.projects.length} projects?`}
                </Typography>
                {deleteTarget.projects.length > 1 && (
                  <Box
                    component="ul"
                    data-testid="bulk-delete-project-names"
                    sx={{ mt: 1, mb: 1, pl: 2.5, color: "text.primary" }}
                  >
                    {deleteTarget.projects.slice(0, 10).map((project, idx) => (
                      <li key={project.id || idx}>
                        <Typography variant="body2" component="span">
                          {project.name}
                        </Typography>
                      </li>
                    ))}
                    {deleteTarget.projects.length > 10 && (
                      <li>
                        <Typography variant="body2" color="text.secondary" component="span">
                          +{deleteTarget.projects.length - 10} more
                        </Typography>
                      </li>
                    )}
                  </Box>
                )}
                <Typography variant="caption" color="text.secondary" sx={{ display: "block", mt: 1 }}>
                  {deleteTarget.projects.length === 1
                    ? "The project and its settings are removed right away. Cleanup of its"
                    : "The projects and their settings are removed right away. Cleanup of their"}{" "}
                  traces, spans, evaluations, and scores continues in the
                  background.
                </Typography>
              </Box>
            }
            action={
              <LoadingButton
                variant="contained"
                color="error"
                size="small"
                onClick={confirmDelete}
                loading={isDeleting}
              >
                <Typography variant="s2" fontWeight="fontWeightSemiBold">
                  Delete
                </Typography>
              </LoadingButton>
            }
          />
        </Box>
      </ProjectObserveContextProvider>
    </ProjectExperimentContextProvider>
  );
};

export default ProjectWrapperView;
