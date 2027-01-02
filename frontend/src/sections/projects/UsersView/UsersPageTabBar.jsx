import React, {
  useCallback,
  useMemo,
  useState,
  useEffect,
  useRef,
} from "react";
import PropTypes from "prop-types";
import { Box, ButtonBase, Divider } from "@mui/material";
import { enqueueSnackbar } from "notistack";

import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import FixedTab from "src/components/observe-tabs/FixedTab";
import CustomViewTab from "src/components/observe-tabs/CustomViewTab";
import SaveViewPopover from "src/components/traceDetail/SaveViewDialog";
import { getRequestErrorMessage } from "src/utils/errorUtils";
import useObserveProjectPermissions from "src/sections/project/useObserveProjectPermissions";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { viewerCant } from "src/utils/rolePermissionMapping";
import {
  useGetWorkspaceSavedViews,
  useCreateWorkspaceSavedView,
  useUpdateWorkspaceSavedView,
  useDeleteWorkspaceSavedView,
} from "src/api/project/saved-views";

const USERS_TAB_TYPE = "users";
const ALL_USERS_KEY = "all";
const ALL_USERS_LABEL = "All Users";

const UsersPageTabBar = ({
  activeTab,
  onTabChange,
  getConfig,
  applyConfig,
}) => {
  const { canEdit } = useObserveProjectPermissions();
  const { data: savedViewsData } = useGetWorkspaceSavedViews(USERS_TAB_TYPE);
  const customViews = useMemo(
    () => savedViewsData?.custom_views ?? [],
    [savedViewsData],
  );

  const { mutate: createSavedView } =
    useCreateWorkspaceSavedView(USERS_TAB_TYPE);
  const { mutate: updateSavedView } =
    useUpdateWorkspaceSavedView(USERS_TAB_TYPE);
  const { mutate: deleteSavedView } =
    useDeleteWorkspaceSavedView(USERS_TAB_TYPE);

  // A Viewer sees the save control switched off, with the reason. While the
  // role here is not known, no write control is shown at all.
  const hasWriteRole = useCanStartRuns();
  const readOnly = !canEdit && !hasWriteRole;
  // Save-view popover state
  const [saveViewAnchor, setSaveViewAnchor] = useState(null);
  const [isSavingView, setIsSavingView] = useState(false);

  // Rename state (scoped locally — no shared tabStore for workspace views)
  const [renamingId, setRenamingId] = useState(null);

  // Track the last tab whose config we successfully applied. Only re-apply on
  // real transitions (not on every customViews refetch), otherwise React Query
  // refetches would stomp in-progress filter/column state.
  const lastAppliedTabRef = useRef(null);

  useEffect(() => {
    if (lastAppliedTabRef.current === activeTab) return;

    if (!activeTab || activeTab === ALL_USERS_KEY) {
      lastAppliedTabRef.current = activeTab;
      applyConfig?.(null);
      return;
    }
    const id = activeTab.startsWith("view-") ? activeTab.slice(5) : null;
    if (!id) {
      lastAppliedTabRef.current = activeTab;
      return;
    }
    const view = customViews.find((v) => v.id === id);
    if (view?.config) {
      applyConfig?.(view.config);
      lastAppliedTabRef.current = activeTab;
    }
    // If not found (customViews not loaded yet), leave lastAppliedTabRef unchanged
    // so the next run after customViews arrives can retry.
  }, [activeTab, applyConfig, customViews]);

  const handleSaveViewConfirm = useCallback(
    (name) => {
      setIsSavingView(true);
      const config = getConfig?.() ?? {};
      createSavedView(
        { name, config },
        {
          onSuccess: (res) => {
            enqueueSnackbar("View created", { variant: "success" });
            const newId = res?.data?.result?.id;
            if (newId) onTabChange?.(`view-${newId}`);
            setSaveViewAnchor(null);
            setIsSavingView(false);
          },
          onError: (err) => {
            enqueueSnackbar(getRequestErrorMessage(err, "Failed to create view"), {
              variant: "error",
            });
            setIsSavingView(false);
          },
        },
      );
    },
    [createSavedView, getConfig, onTabChange],
  );

  const handleClose = useCallback(
    (viewId) => {
      deleteSavedView(viewId, {
        onSuccess: () => {
          if (activeTab === `view-${viewId}`) onTabChange?.(ALL_USERS_KEY);
        },
        onError: (err) =>
          enqueueSnackbar(
            getRequestErrorMessage(err, "Failed to delete view"),
            { variant: "error" },
          ),
      });
    },
    [deleteSavedView, activeTab, onTabChange],
  );

  const handleRenameSubmit = useCallback(
    (viewId, newName) => {
      updateSavedView(
        { id: viewId, name: newName },
        {
          onError: (err) =>
            enqueueSnackbar(getRequestErrorMessage(err, "Failed to rename view"), {
              variant: "error",
            }),
        },
      );
      // Always exit edit mode — a lingering rename state would re-submit on blur.
      setRenamingId(null);
    },
    [updateSavedView],
  );

  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        minHeight: 36,
        gap: 1,
        width: "100%",
      }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: "4px",
          flex: 1,
          minWidth: 0,
        }}
      >
        {/* Fixed "All Users" tab */}
        <FixedTab
          tabKey={ALL_USERS_KEY}
          label={ALL_USERS_LABEL}
          icon="solar:users-group-rounded-linear"
          shortcut="1"
          isActive={activeTab === ALL_USERS_KEY}
          onClick={onTabChange}
        />

        {customViews.length > 0 && (
          <Divider
            orientation="vertical"
            flexItem
            sx={{ mx: 0.5, my: 1, borderColor: "divider", flexShrink: 0 }}
          />
        )}

        {/* Custom view tabs */}
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: "4px",
            flex: 1,
            minWidth: 0,
            overflowX: "auto",
            overflowY: "hidden",
            scrollbarWidth: "thin",
            "&::-webkit-scrollbar": { height: 6 },
            "&::-webkit-scrollbar-track": { bgcolor: "transparent" },
            "&::-webkit-scrollbar-thumb": {
              bgcolor: "divider",
              borderRadius: 3,
            },
          }}
        >
          {customViews.map((view, idx) => (
            <CustomViewTab
              key={`view-${view.id}`}
              view={view}
              shortcut={idx + 2 <= 9 ? String(idx + 2) : undefined}
              isActive={activeTab === `view-${view.id}`}
              isRenaming={renamingId === view.id}
              onClick={onTabChange}
              onClose={canEdit ? handleClose : undefined}
              onContextMenu={
                canEdit ? (x, y, id) => setRenamingId(id) : undefined
              }
              onRenameSubmit={handleRenameSubmit}
              onRenameCancel={() => setRenamingId(null)}
              canManage={canEdit}
            />
          ))}
        </Box>

        {/* Create view button */}
        {(canEdit || readOnly) && (
          <CustomTooltip
            show
            title={
              readOnly ? viewerCant("save or share views") : "Save current view"
            }
            placement="bottom"
            arrow
            size="small"
            type="black"
          >
            <ButtonBase
              data-create-view-btn
              aria-disabled={readOnly || undefined}
              disableRipple={readOnly}
              onClick={(e) => {
                if (!readOnly) setSaveViewAnchor(e.currentTarget);
              }}
              sx={{
                ...(readOnly && { opacity: 0.5, cursor: "not-allowed" }),
                display: "inline-flex",
                alignItems: "center",
                justifyContent: "center",
                height: 26,
                width: 26,
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "4px",
                bgcolor: "background.paper",
                flexShrink: 0,
                "&:hover": { bgcolor: "background.neutral" },
              }}
            >
              <Iconify
                icon="solar:add-linear"
                width={14}
                sx={{ color: "text.primary" }}
              />
            </ButtonBase>
          </CustomTooltip>
        )}
      </Box>

      {canEdit && (
        <SaveViewPopover
          anchorEl={saveViewAnchor}
          open={Boolean(saveViewAnchor)}
          onClose={() => setSaveViewAnchor(null)}
          onSave={handleSaveViewConfirm}
          isLoading={isSavingView}
          existingNames={customViews.map((v) => v.name)}
        />
      )}
    </Box>
  );
};

UsersPageTabBar.propTypes = {
  activeTab: PropTypes.string.isRequired,
  onTabChange: PropTypes.func.isRequired,
  getConfig: PropTypes.func.isRequired,
  applyConfig: PropTypes.func.isRequired,
};

export default UsersPageTabBar;
