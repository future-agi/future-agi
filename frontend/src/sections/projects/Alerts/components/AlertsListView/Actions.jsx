import {
  Badge,
  Box,
  Button,
  IconButton,
  Stack,
  Tooltip,
  useTheme,
} from "@mui/material";
import React, { useEffect, useRef, useState } from "react";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import Iconify from "src/components/iconify";
import SvgColor from "src/components/svg-color";
import RowActions from "./RowActions";
import ColumnDropdown from "src/components/ColumnDropdown/ColumnDropdown";
import { camelCase } from "lodash";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import { ObjectFilterPanel } from "src/components/filter";
import { useAlertStore } from "../../store/useAlertStore";
import {
  useAlertFilterFields,
  useAlertFilterShallow,
} from "../../store/useAlertFilterStore";
import { useProjectList } from "../../../LLMTracing/common";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { VIEWER_CANT_CREATE_ALERTS } from "src/sections/projects/runPermission";

export default function Actions() {
  const theme = useTheme();
  const phone = theme.breakpoints.down("sm");
  const { role } = useAuthContext();
  const canCreate = Boolean(
    RolePermission.OBSERVABILITY[PERMISSIONS.ADD_TASKS_ALERTS][role],
  );
  const {
    searchQuery,
    onSearchQueryChange,
    handleStartCreatingAlerts,
    selectedRows,
    columns,
    setColumns,
    selectedAll,
    setCurrentTab,
    selectedProject,
    handleOpenProjectModal,
    mainPage,
  } = useAlertStore();
  const {
    activeFilters,
    hasValidFilters,
    setActiveFilters,
    setProjectOptions,
  } = useAlertFilterShallow();
  const filterFields = useAlertFilterFields(mainPage);

  const columnConfigureRef = useRef();
  const filterRef = useRef();
  const [openColumnConfigure, setOpenColumnConfigure] = useState(false);
  const [openFilter, setOpenFilter] = useState(false);

  // Project is only a filterable field on the cross-project alerts page.
  const { data: projectList } = useProjectList("", mainPage);

  useEffect(() => {
    if (Array.isArray(projectList)) {
      setProjectOptions(projectList);
    }
  }, [projectList, setProjectOptions]);

  const onColumnVisibilityChange = (columnId) => {
    const newColumnData = columns.map((col) =>
      camelCase(col.id) === columnId
        ? { ...col, isVisible: !col.isVisible }
        : col,
    );

    setColumns(newColumnData);
  };

  const handleOnNewAlert = () => {
    trackEvent(Events.createNewAlertClicked, {
      [PropertyName.click]: true,
    });
    if (selectedProject) {
      handleStartCreatingAlerts();
      setCurrentTab(0);
    } else {
      handleOpenProjectModal();
    }
  };

  return (
    <>
      <Stack
        direction={"row"}
        alignItems={"center"}
        justifyContent={"space-between"}
        // On a phone the search box takes its own row and the buttons wrap
        // under it, so New Alert stays on screen.
        sx={{ [phone]: { flexWrap: "wrap", rowGap: 1.5 } }}
      >
        <FormSearchField
          size="small"
          placeholder="Search"
          sx={{
            minWidth: "250px",
            "& .MuiOutlinedInput-root": { height: "30px" },
            [phone]: { minWidth: 0, flex: "1 1 100%" },
          }}
          searchQuery={searchQuery}
          onChange={(e) => onSearchQueryChange(e.target.value)}
        />
        {selectedAll || selectedRows?.length > 0 ? (
          <RowActions />
        ) : (
          <Stack
            direction={"row"}
            gap={2.5}
            sx={{ [phone]: { marginLeft: "auto" } }}
          >
            <Tooltip title="Filter alerts" arrow>
              <IconButton
                ref={filterRef}
                onClick={() => setOpenFilter(true)}
                size="small"
                aria-label="Filter alerts"
                sx={{
                  color: "text.primary",
                }}
              >
                {hasValidFilters ? (
                  <Badge
                    variant="dot"
                    color="error"
                    overlap="circular"
                    anchorOrigin={{ vertical: "top", horizontal: "right" }}
                    sx={{
                      "& .MuiBadge-badge": {
                        top: 1,
                        right: 1,
                      },
                    }}
                  >
                    <SvgColor
                      src="/assets/icons/components/ic_filter.svg"
                      sx={{ height: 16, width: 16 }}
                    />
                  </Badge>
                ) : (
                  <SvgColor
                    src="/assets/icons/components/ic_filter.svg"
                    sx={{ height: 16, width: 16 }}
                  />
                )}
              </IconButton>
            </Tooltip>
            <Tooltip title="Show or hide columns" arrow>
              <IconButton
                ref={columnConfigureRef}
                onClick={() => setOpenColumnConfigure(true)}
                size="small"
                aria-label="Show or hide columns"
                sx={{
                  color: "text.primary",
                }}
              >
                <SvgColor
                  sx={{
                    height: 16,
                    width: 16,
                  }}
                  src="/assets/icons/action_buttons/ic_column.svg"
                />
              </IconButton>
            </Tooltip>
            <Box sx={{ display: "flex", gap: 1.5, alignItems: "center" }}>
              <Button
                variant="outlined"
                size="small"
                sx={{
                  color: "text.primary",
                  borderColor: "divider",
                }}
                startIcon={<SvgColor src="/assets/icons/ic_docs_single.svg" />}
                component="a"
                href="https://docs.futureagi.com/docs/observe/features/alerts"
                target="_blank"
              >
                View Docs
              </Button>
              {/* A disabled button fires no pointer events, so the reason a
                  Viewer can't create an alert sits on a wrapper. */}
              <Tooltip title={canCreate ? "" : VIEWER_CANT_CREATE_ALERTS} arrow>
                <span>
                  <Button
                    variant="contained"
                    color="primary"
                    data-alert-action="new"
                    startIcon={
                      <Iconify
                        icon="solar:add-linear"
                        color="background.paper"
                        width="20px"
                      />
                    }
                    onClick={handleOnNewAlert}
                    disabled={!canCreate}
                  >
                    Create alert
                  </Button>
                </span>
              </Tooltip>
            </Box>
          </Stack>
        )}
      </Stack>
      <ObjectFilterPanel
        anchorEl={filterRef?.current}
        open={openFilter}
        onClose={() => setOpenFilter(false)}
        filterFields={filterFields}
        currentFilters={activeFilters}
        onApply={setActiveFilters}
        basicOnly
        placement="bottom-end"
      />
      <ColumnDropdown
        open={openColumnConfigure}
        onClose={() => setOpenColumnConfigure(false)}
        anchorEl={columnConfigureRef?.current}
        columns={columns?.map((col) => ({
          ...col,
          id: camelCase(col.id),
        }))}
        onColumnVisibilityChange={onColumnVisibilityChange}
        setColumns={setColumns}
        defaultGrouping="Data columns"
      />
    </>
  );
}
