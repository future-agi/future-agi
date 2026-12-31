import React, { useRef } from "react";
import PropTypes from "prop-types";
import { Box, ButtonBase, Divider, Stack, Typography } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import {
  DndContext,
  closestCenter,
  PointerSensor,
  useSensor,
  useSensors,
} from "@dnd-kit/core";
import {
  SortableContext,
  horizontalListSortingStrategy,
  useSortable,
} from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { viewerCant } from "src/utils/rolePermissionMapping";

// Shown on a control this release keeps visible but cannot run.
const NOT_IN_RELEASE = "Not available in this release";
// The Imagine tab a drawer opens before its view is saved.
const NEW_IMAGINE_TAB = "__new_imagine__";

// Shared 24px bordered pill button
export const ToolbarPill = React.forwardRef(
  ({ icon, label, onClick, sx }, ref) => (
    <ButtonBase
      ref={ref}
      onClick={onClick}
      sx={{
        display: "inline-flex",
        alignItems: "center",
        gap: 0.5,
        height: 24,
        px: 1,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "4px",
        bgcolor: "transparent",
        fontSize: 11,
        fontWeight: 400,
        fontFamily: "'Inter', sans-serif",
        color: "text.primary",
        whiteSpace: "nowrap",
        flexShrink: 0,
        "&:hover": {
          bgcolor: "action.hover",
          borderColor: "text.disabled",
        },
        ...sx,
      }}
    >
      {icon && <Iconify icon={icon} width={13} />}
      {label && <span>{label}</span>}
    </ButtonBase>
  ),
);

ToolbarPill.displayName = "ToolbarPill";

ToolbarPill.propTypes = {
  icon: PropTypes.string,
  label: PropTypes.string,
  onClick: PropTypes.func,
  sx: PropTypes.object,
};

// Tab pill inside the toolbar
const TabPill = ({
  label,
  icon,
  isActive,
  isDefault,
  onClick,
  onClose,
  tooltip,
}) => {
  const pill = (
    <Box
      // A view tab: reachable and operable from the keyboard, and the
      // selected state names the active one.
      role="tab"
      tabIndex={0}
      aria-selected={!!isActive}
      onClick={onClick}
      onKeyDown={(e) => {
        // Only a key aimed at the pill itself, not at something inside it.
        if (e.target !== e.currentTarget) return;
        if (e.key !== "Enter" && e.key !== " ") return;
        e.preventDefault();
        onClick?.();
      }}
      sx={{
        display: "inline-flex",
        alignItems: "center",
        gap: 0.5,
        px: 1,
        py: 0.5,
        cursor: "pointer",
        borderBottom: isActive ? "2px solid" : "2px solid transparent",
        borderColor: isActive ? "primary.main" : "transparent",
        flexShrink: 0,
        "&:hover": { bgcolor: "action.hover", borderRadius: "4px 4px 0 0" },
      }}
    >
      {icon && (
        <Iconify
          icon={icon}
          width={13}
          color={isActive ? "primary.main" : "text.secondary"}
        />
      )}
      <Typography
        variant="body2"
        sx={{
          fontSize: 11,
          fontWeight: isActive ? 600 : 400,
          color: isActive ? "primary.main" : "text.secondary",
          whiteSpace: "nowrap",
          overflow: "hidden",
          textOverflow: "ellipsis",
          maxWidth: 200,
        }}
      >
        {label}
      </Typography>
      {!isDefault && onClose && (
        <Iconify
          icon="solar:close-linear"
          width={11}
          color="text.disabled"
          onPointerDown={(e) => e.stopPropagation()}
          onClick={(e) => {
            e.stopPropagation();
            onClose();
          }}
          sx={{
            ml: 0.25,
            cursor: "pointer",
            borderRadius: "50%",
            "&:hover": { bgcolor: "action.hover" },
          }}
        />
      )}
    </Box>
  );

  const effectiveTooltip = tooltip || (!isDefault ? label : undefined);
  if (!effectiveTooltip) return pill;
  return (
    <CustomTooltip
      show
      title={effectiveTooltip}
      placement="bottom"
      arrow
      size="small"
    >
      {pill}
    </CustomTooltip>
  );
};

TabPill.propTypes = {
  label: PropTypes.string.isRequired,
  icon: PropTypes.string,
  isActive: PropTypes.bool,
  isDefault: PropTypes.bool,
  onClick: PropTypes.func,
  onClose: PropTypes.func,
  tooltip: PropTypes.string,
};

// Sortable wrapper — draggable via dnd-kit for non-default tabs
const SortableTabPill = ({ tab, ...pillProps }) => {
  const {
    attributes,
    listeners,
    setNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({ id: tab.id });

  const style = {
    transform: CSS.Transform.toString(transform),
    transition,
    opacity: isDragging ? 0.5 : 1,
    display: "inline-flex",
    flexShrink: 0,
    cursor: "grab",
  };

  return (
    <Box ref={setNodeRef} style={style} {...attributes} {...listeners}>
      <TabPill {...pillProps} />
    </Box>
  );
};

SortableTabPill.propTypes = {
  tab: PropTypes.shape({ id: PropTypes.string.isRequired }).isRequired,
};

// ---------------------------------------------------------------------------
// DrawerToolbar
// ---------------------------------------------------------------------------
const DrawerToolbar = ({
  tabs,
  activeTabId,
  onTabChange,
  onCloseTab,
  onCreateTab,
  createTabPending = false,
  // Why "Create new view" is off for this person (e.g. a Viewer), given
  // instead of onCreateTab.
  createTabDisabledReason,
  onCreateImagineTab,
  onReorderTabs,
  onFilterOpen,
  onDisplayOpen,
  hasActiveFilter,
  readOnly = false,
  canManageViews = true,
  readOnlyTabTooltip,
  hideFilter = false,
  hideDisplay = false,
  rightSlot = null,
}) => {
  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 5 } }),
  );
  const displayRef = useRef(null);
  const { isOSS } = useDeploymentMode();
  // The server refuses a Viewer every change of a saved view, their own
  // included, and the chat that builds an Imagine view.
  const isViewer = !useCanStartRuns();
  const viewsLocked = isViewer || !canManageViews;
  const canCreateTab = Boolean(onCreateTab) && !viewsLocked;
  const imagineOff = isOSS
    ? "Imagine is not available in OSS"
    : isViewer
      ? viewerCant("build views with Imagine")
      : null;
  const theme = useTheme();
  const phone = theme.breakpoints.down("sm");

  const effectiveTabs = tabs?.length
    ? tabs
    : [
        {
          id: "trace",
          label: "Trace",
          icon: "solar:link-linear",
          isDefault: true,
        },
      ];

  const defaultTabs = effectiveTabs.filter((t) => t.isDefault);
  const customTabs = effectiveTabs.filter((t) => !t.isDefault);
  const sortableIds = customTabs.map((t) => t.id);

  // No close button on a tab this person may not close. A tab that is not
  // saved yet closes without a request, so a Viewer may close it.
  const closeHandler = (tab) =>
    readOnly ||
    tab.canClose === false ||
    tab.canDelete === false ||
    (isViewer && tab.id !== NEW_IMAGINE_TAB)
      ? null
      : () => onCloseTab?.(tab.id);

  const handleDragEnd = (event) => {
    const { active, over } = event;
    if (!over || active.id === over.id) return;
    const oldIndex = customTabs.findIndex((t) => t.id === active.id);
    const newIndex = customTabs.findIndex((t) => t.id === over.id);
    if (oldIndex === -1 || newIndex === -1) return;
    const reordered = [...customTabs];
    const [moved] = reordered.splice(oldIndex, 1);
    reordered.splice(newIndex, 0, moved);
    onReorderTabs?.(reordered.map((t) => t.id));
  };

  return (
    <Stack
      direction="row"
      alignItems="center"
      justifyContent="space-between"
      sx={{
        px: 1.5,
        py: 0,
        borderBottom: "1px solid",
        borderColor: "divider",
        flexShrink: 0,
        minHeight: 36,
        // On a phone the actions drop below the tabs when both do not fit,
        // instead of covering them.
        [phone]: { flexWrap: "wrap" },
      }}
    >
      {/* Left: Tabs */}
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 0,
          flex: 1,
          minWidth: 0,
          // Sized to its tabs, so the row can tell they do not fit beside
          // the actions; on its own line it shrinks and the tabs scroll.
          [phone]: { flex: "1 1 auto", maxWidth: "100%" },
        }}
      >
        {/* The view tabs, pinned and custom, form one tab list */}
        <Box
          role="tablist"
          aria-label="Views"
          sx={{
            display: "flex",
            alignItems: "center",
            flex: 1,
            minWidth: 0,
          }}
        >
          {/* Default tabs — pinned, not draggable */}
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              flexShrink: 0,
            }}
          >
            {defaultTabs.map((tab) => (
              <TabPill
                key={tab.id}
                label={tab.label}
                icon={tab.icon}
                isActive={(activeTabId || "trace") === tab.id}
                isDefault={tab.isDefault}
                onClick={() => onTabChange?.(tab.id)}
                tooltip={readOnly ? readOnlyTabTooltip : undefined}
              />
            ))}
          </Box>

          {/* Custom tabs — horizontally scrollable, draggable to reorder */}
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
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
              "&::-webkit-scrollbar-thumb:hover": {
                bgcolor: "text.disabled",
              },
            }}
          >
            {onReorderTabs && !isViewer ? (
              <DndContext
                sensors={sensors}
                collisionDetection={closestCenter}
                onDragEnd={handleDragEnd}
              >
                <SortableContext
                  items={sortableIds}
                  strategy={horizontalListSortingStrategy}
                >
                  {customTabs.map((tab) => (
                    <SortableTabPill
                      key={tab.id}
                      tab={tab}
                      label={tab.label}
                      icon={tab.icon}
                      isActive={(activeTabId || "trace") === tab.id}
                      isDefault={false}
                      onClick={() => onTabChange?.(tab.id)}
                      onClose={closeHandler(tab)}
                      tooltip={readOnly ? readOnlyTabTooltip : undefined}
                    />
                  ))}
                </SortableContext>
              </DndContext>
            ) : (
              customTabs.map((tab) => (
                <TabPill
                  key={tab.id}
                  label={tab.label}
                  icon={tab.icon}
                  isActive={(activeTabId || "trace") === tab.id}
                  isDefault={false}
                  onClick={() => onTabChange?.(tab.id)}
                  onClose={closeHandler(tab)}
                  tooltip={readOnly ? readOnlyTabTooltip : undefined}
                />
              ))
            )}
          </Box>
        </Box>

        {/* "+" create view button — works only when the drawer can create a
            view it shows as a tab; otherwise shown disabled with a reason and
            no click path; hidden in read-only mode */}
        {!readOnly && !canCreateTab && (
          <CustomTooltip
            show
            describeChild
            title={
              createTabDisabledReason ||
              (viewsLocked ? viewerCant("save or share views") : NOT_IN_RELEASE)
            }
            placement="bottom"
            arrow
            size="small"
          >
            <ButtonBase
              aria-label="Create new view"
              aria-disabled
              disableRipple
              sx={{
                display: "inline-flex",
                alignItems: "center",
                justifyContent: "center",
                height: 20,
                width: 20,
                borderRadius: "4px",
                ml: 0.5,
                flexShrink: 0,
                color: "text.disabled",
                opacity: 0.5,
                cursor: "not-allowed",
              }}
            >
              <Iconify icon="solar:add-linear" width={13} />
            </ButtonBase>
          </CustomTooltip>
        )}
        {!readOnly && canCreateTab && (
          <CustomTooltip
            show
            title="Create new view"
            placement="bottom"
            arrow
            size="small"
          >
            <ButtonBase
              aria-label="Create new view"
              aria-disabled={createTabPending || undefined}
              onClick={(e) => {
                if (!createTabPending) onCreateTab(e);
              }}
              sx={{
                display: "inline-flex",
                alignItems: "center",
                justifyContent: "center",
                height: 20,
                width: 20,
                borderRadius: "4px",
                ml: 0.5,
                flexShrink: 0,
                color: "text.disabled",
                "&:hover": { bgcolor: "action.hover", color: "text.secondary" },
              }}
            >
              <Iconify icon="solar:add-linear" width={13} />
            </ButtonBase>
          </CustomTooltip>
        )}

        {/* Imagine with AI — only in trace detail, not list page or read-only */}
        {!readOnly && onCreateImagineTab && (
          <CustomTooltip
            show
            title={imagineOff || "Imagine with AI"}
            placement="bottom"
            arrow
            size="small"
          >
            {/* Kept mounted rather than `disabled` so the tooltip still fires on hover */}
            <ButtonBase
              aria-disabled={imagineOff ? true : undefined}
              onClick={() => {
                if (!imagineOff) onCreateImagineTab?.();
              }}
              disableRipple={Boolean(imagineOff)}
              sx={{
                display: "inline-flex",
                alignItems: "center",
                gap: 0.5,
                height: 22,
                px: 0.75,
                borderRadius: "4px",
                ml: 0.5,
                flexShrink: 0,
                color: "text.disabled",
                opacity: imagineOff ? 0.5 : 1,
                cursor: imagineOff ? "not-allowed" : "pointer",
                "&:hover": imagineOff
                  ? {}
                  : {
                      bgcolor: "action.hover",
                      color: "accent.brand",
                    },
              }}
            >
              <Iconify icon="solar:stars-minimalistic-linear" width={13} />
              <Typography sx={{ fontSize: 11, fontWeight: 500, lineHeight: 1 }}>
                Imagine
              </Typography>
            </ButtonBase>
          </CustomTooltip>
        )}
      </Box>

      {/* Right: Action buttons — hidden when Imagine tab is active */}
      {(activeTabId || "trace") !== "__new_imagine__" &&
        !(tabs || []).find(
          (t) => t.id === activeTabId && t.tabType === "imagine",
        ) && (
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.5}
            sx={{ flexShrink: 0 }}
          >
            {(!hideFilter || !hideDisplay || rightSlot) && (
              <Divider
                orientation="vertical"
                flexItem
                sx={{ my: 0.75, borderColor: "divider" }}
              />
            )}

            {/* Filter — red dot when active */}
            {!hideFilter && (
              <Box sx={{ position: "relative", display: "inline-flex" }}>
                <ToolbarPill
                  icon="solar:filter-linear"
                  onClick={(e) => onFilterOpen?.(e)}
                />
                {hasActiveFilter && (
                  <Box
                    sx={{
                      position: "absolute",
                      top: 2,
                      right: 2,
                      width: 6,
                      height: 6,
                      borderRadius: "50%",
                      bgcolor: "status.danger.solid",
                      border: "1px solid",
                      borderColor: "background.paper",
                    }}
                  />
                )}
              </Box>
            )}

            {/* Display */}
            {!hideDisplay && (
              <ToolbarPill
                ref={displayRef}
                icon="solar:tuning-2-linear"
                label="Display"
                onClick={(e) => onDisplayOpen?.(e.currentTarget)}
              />
            )}

            {rightSlot}
          </Stack>
        )}
    </Stack>
  );
};

DrawerToolbar.propTypes = {
  tabs: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string.isRequired,
      label: PropTypes.string.isRequired,
      icon: PropTypes.string,
      isDefault: PropTypes.bool,
      canClose: PropTypes.bool,
      canDelete: PropTypes.bool,
    }),
  ),
  activeTabId: PropTypes.string,
  onTabChange: PropTypes.func,
  onCloseTab: PropTypes.func,
  onCreateTab: PropTypes.func,
  createTabPending: PropTypes.bool,
  createTabDisabledReason: PropTypes.string,
  onCreateImagineTab: PropTypes.func,
  onReorderTabs: PropTypes.func,
  onFilterOpen: PropTypes.func,
  onDisplayOpen: PropTypes.func,
  hasActiveFilter: PropTypes.bool,
  readOnly: PropTypes.bool,
  canManageViews: PropTypes.bool,
  readOnlyTabTooltip: PropTypes.string,
  hideFilter: PropTypes.bool,
  hideDisplay: PropTypes.bool,
  rightSlot: PropTypes.node,
};

export default React.memo(DrawerToolbar);
