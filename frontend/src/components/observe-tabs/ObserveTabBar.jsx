import React, {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useState,
  useRef,
} from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  ButtonBase,
  CircularProgress,
  Divider,
  Typography,
} from "@mui/material";
import {
  DndContext,
  closestCenter,
  PointerSensor,
  KeyboardSensor,
  useSensor,
  useSensors,
} from "@dnd-kit/core";
import {
  SortableContext,
  horizontalListSortingStrategy,
  useSortable,
  sortableKeyboardCoordinates,
} from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import {
  useGetSavedViews,
  useUpdateSavedView,
  useRefreshSavedViews,
  useReorderSavedViews,
} from "src/api/project/saved-views";
import {
  useTabStore,
  useTabStoreShallow,
} from "src/sections/projects/LLMTracing/tabStore";
import { useObserveHeader } from "src/sections/project/context/ObserveHeaderContext";
import useObserveProjectPermissions from "src/sections/project/useObserveProjectPermissions";

import {
  Link as RouterLink,
  useNavigate,
  useSearchParams,
} from "react-router-dom";
import DeleteViewDialog from "./DeleteViewDialog";
import ShareViewDialog from "./ShareViewDialog";
import FixedTab from "./FixedTab";
import { BAR, hideInNarrowBar } from "./tabBarStyles";
import CustomViewTab from "./CustomViewTab";
import OverflowButton from "./OverflowButton";
import { insideOverlay, typingInto } from "./shortcutGuards";
import SaveViewPopover from "src/components/traceDetail/SaveViewDialog";
import { useRegisterCommands } from "src/sections/common/CommandPalette/commandRegistry";
import {
  useCreateSavedView,
  getOwnViewNames,
} from "src/api/project/saved-views";
import { TRACE_DRAWER_TAB_TYPE } from "src/api/project/saved-view-types";
import { enqueueSnackbar } from "notistack";
import { getRequestErrorMessage } from "src/utils/errorUtils";
import { useAuthContext } from "src/auth/hooks";
import { CAPABILITY, useFeatureDenied } from "src/hooks/useCapabilities";
import { useInsightsHubEnabled } from "src/sections/insights-hub/insightsHubFlag";
import { useTopicsTabEnabled } from "src/sections/topics/topicsTabFlag";
import {
  HUB_TAB_LABELS,
  HUB_TABS,
  defaultHubTab,
  hubPath,
  hubTabsFor,
} from "src/sections/insights-hub/insightsHubLinks";
import EnterpriseMark from "src/components/capability-gate/EnterpriseMark";

// Fixed default tabs — matches backend DEFAULT_TABS
const FIXED_TABS = [
  { key: "traces", label: "Trace", icon: "solar:link-linear", shortcut: "1" },
  {
    key: "sessions",
    label: "Sessions",
    icon: "solar:users-group-rounded-linear",
    shortcut: "2",
  },
  { key: "users", label: "Users", icon: "solar:user-linear", shortcut: "3" },
  { key: "query", label: "Query", icon: "solar:database-linear" },
  {
    key: "score-analytics",
    label: "Annotation scores",
    icon: "solar:star-linear",
  },
  {
    key: "downloads",
    label: "Downloads",
    icon: "solar:download-minimalistic-linear",
  },
  // Letter shortcut so the digit shortcuts of saved views don't shift.
  // Insights is Enterprise: without it the tab is marked and opens its gate.
  {
    key: "insights",
    label: "Insights",
    icon: "solar:magic-stick-3-linear",
    shortcut: "A",
    feature: CAPABILITY.INSIGHTS,
  },
];

// ---------------------------------------------------------------------------
// Sortable wrapper for custom view tabs
// ---------------------------------------------------------------------------
const SortableViewTab = ({ tab, idx, canMove, isRenaming, ...tabProps }) => {
  const canDrag = Boolean(canMove && !isRenaming);
  const {
    attributes,
    listeners,
    setNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({ id: tab.view.id, disabled: !canDrag });

  const style = {
    transform: CSS.Transform.toString(transform),
    transition,
    opacity: isDragging ? 0.5 : 1,
    flexShrink: 0,
    ...(canDrag && { cursor: "grab" }),
  };

  return (
    <Box
      ref={setNodeRef}
      style={style}
      {...(canDrag && { ...attributes, ...listeners })}
    >
      <CustomViewTab
        view={tab.view}
        shortcut={idx + 4 <= 9 ? String(idx + 4) : undefined}
        isRenaming={isRenaming}
        {...tabProps}
      />
    </Box>
  );
};

SortableViewTab.propTypes = {
  tab: PropTypes.object.isRequired,
  idx: PropTypes.number.isRequired,
  canMove: PropTypes.bool,
  isRenaming: PropTypes.bool,
};

// ---------------------------------------------------------------------------
// ObserveTabBar
// ---------------------------------------------------------------------------
// The shortcuts' guards (typing, an open overlay) live in shortcutGuards.js,
// shared with the Insights hub, which answers the same keys.

// "Topics, Ask and Insights"
const listHubTabs = (tabs) => {
  const labels = tabs.map((tab) => HUB_TAB_LABELS[tab]);
  return labels.length > 1
    ? `${labels.slice(0, -1).join(", ")} and ${labels[labels.length - 1]}`
    : labels[0];
};

const ObserveTabBar = ({
  projectId,
  activeTab,
  onTabChange,
  renderRight,
  projectSource,
  projectName,
  canSaveView = true,
  canManageViews = true,
}) => {
  const navigate = useNavigate();
  const insightsHubEnabled = useInsightsHubEnabled();
  // Hide Sessions/Users tabs for voice (simulator) projects. With the
  // Insights hub on, Insights lives only there: the bar keeps its link-out
  // and drops its own Insights tab.
  const visibleFixedTabs = useMemo(() => {
    const tabs = insightsHubEnabled
      ? FIXED_TABS.filter((t) => t.key !== "insights")
      : FIXED_TABS;
    if (projectSource === "simulator") {
      return tabs.filter((t) => t.key === "traces" || t.key === "query");
    }
    return tabs;
  }, [projectSource, insightsHubEnabled]);
  const {
    data: savedViewsData,
    isPending: isLoadingViews,
    isError,
  } = useGetSavedViews(projectId);
  const refreshViews = useRefreshSavedViews(projectId);
  const createButtonRef = useRef(null);
  const [deletingView, setDeletingView] = useState(null);
  const [sharingNewView, setSharingNewView] = useState(null);
  const insightsDenied = useFeatureDenied(CAPABILITY.INSIGHTS);
  const instantEvalDenied = useFeatureDenied(CAPABILITY.INSTANT_EVAL);
  // With the insightsHub flag on, "Insights hub ↗" opens this project in the
  // hub, on the tab the hub opens for it (Topics, else Reports, for voice
  // projects too). It is marked when that tab's feature is denied.
  const topicsTabEnabled = useTopicsTabEnabled();
  const hubLinkTab = defaultHubTab(projectSource, topicsTabEnabled);
  const hubLinkLocked =
    hubLinkTab === HUB_TABS.ASK ? instantEvalDenied : insightsDenied;
  // With Topics on too, its tooltip names the project and the hub's tabs
  // (Topics, Ask and Insights, voice projects included), and T opens Topics.
  const hubTabs = hubTabsFor(projectSource, topicsTabEnabled);
  const topicsShortcut =
    insightsHubEnabled && hubTabs.includes(HUB_TABS.TOPICS);
  const hubLinkHint = topicsTabEnabled
    ? `Opens the Insights hub for ${
        projectName || "this project"
      }: ${listHubTabs(hubTabs)} tabs${topicsShortcut ? " · Press T" : ""}`
    : "Open in Insights hub";
  const { user } = useAuthContext();
  const { canEdit } = useObserveProjectPermissions();
  const showCreateView =
    canEdit &&
    canSaveView &&
    !["insights", "query", "score-analytics", "downloads"].includes(activeTab);
  // Only show trace-list views (traces/spans/voice) — exclude "imagine" tabs
  // and the drawer's shared display (those belong to trace detail)
  const customViews = (savedViewsData?.custom_views ?? []).filter(
    (v) => v.tab_type !== "imagine" && v.tab_type !== TRACE_DRAWER_TAB_TYPE,
  );
  // Guard against the unfiltered list — project uniqueness includes imagine views.
  const ownViewNames = getOwnViewNames(savedViewsData?.custom_views, user?.id);

  // Mutations
  const { mutate: updateView } = useUpdateSavedView(projectId);
  const { mutate: reorderViews } = useReorderSavedViews(projectId);

  const {
    isDirty,
    editingTabId,
    openContextMenu,
    stopRenaming,
    saveAsNewRequested,
    consumeSaveAsNew,
  } = useTabStoreShallow((s) => ({
    isDirty: s.isDirty,
    saveAsNewRequested: s.saveAsNewRequested,
    consumeSaveAsNew: s.consumeSaveAsNew,
    editingTabId: s.editingTabId,
    openContextMenu: s.openContextMenu,
    stopRenaming: s.stopRenaming,
  }));

  // Inline Save View popover (replaces ViewConfigModal)
  const [saveViewAnchor, setSaveViewAnchor] = useState(null);
  const [isSavingView, setIsSavingView] = useState(false);
  const { mutate: createSavedView } = useCreateSavedView(projectId);
  const { getViewConfig } = useObserveHeader();
  const [searchParams] = useSearchParams();

  const hasMountedRef = useRef(false);
  useEffect(() => {
    const pendingBeforeMount = !hasMountedRef.current;
    hasMountedRef.current = true;
    if (!useTabStore.getState().saveAsNewRequested) return;
    consumeSaveAsNew();
    if (!pendingBeforeMount) setSaveViewAnchor(createButtonRef.current);
  }, [saveAsNewRequested, consumeSaveAsNew]);

  // Derive tab_type for a new saved view. Priority:
  //  - on a saved view tab, inherit the view's tab_type.
  //  - on the Users fixed tab, save as "users".
  //  - on the Sessions fixed tab, save as "sessions".
  //  - on the Traces fixed tab, read the trace/span grouping from the URL.
  const resolveTabType = useCallback(() => {
    if (activeTab === "users") return "users";
    if (activeTab === "sessions") return "sessions";
    if (activeTab === "traces" || activeTab === "spans") {
      // URL is the source of truth; the old getTabType callback raced and
      // mis-saved spans as traces.
      return searchParams.get("selectedTab") === "spans" ? "spans" : "traces";
    }
    if (activeTab?.startsWith("view-")) {
      const currentId = activeTab.replace("view-", "");
      const current = customViews.find((v) => v.id === currentId);
      return current?.tab_type ?? current?.tabType ?? "traces";
    }
    return "traces";
  }, [activeTab, customViews, searchParams]);

  const handleSaveViewConfirm = useCallback(
    (name, visibility = "personal", confirmed = false) => {
      if (isSavingView) return;
      const snapshot = confirmed
        ? sharingNewView.config
        : getViewConfig?.() ?? null;
      if (visibility === "project" && !confirmed) {
        setSharingNewView({ name, config: snapshot, visibility: "personal" });
        return;
      }
      setIsSavingView(true);
      const tabType = resolveTabType();
      createSavedView(
        {
          project_id: projectId,
          name,
          visibility,
          tab_type: tabType,
          config: snapshot ?? {},
        },
        {
          onSuccess: (res) => {
            enqueueSnackbar("View created", { variant: "success" });
            const newId = res?.data?.result?.id;
            if (newId) onTabChange?.(`view-${newId}`);
            setSaveViewAnchor(null);
            setSharingNewView(null);
            setIsSavingView(false);
          },
          onError: (err) => {
            enqueueSnackbar(
              getRequestErrorMessage(err, "Failed to create view"),
              {
                variant: "error",
              },
            );
            setIsSavingView(false);
          },
        },
      );
    },
    [
      projectId,
      createSavedView,
      onTabChange,
      getViewConfig,
      resolveTabType,
      isSavingView,
      sharingNewView,
    ],
  );

  // DnD sensors — require 5px of movement before starting drag
  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 5 } }),
    useSensor(KeyboardSensor, {
      coordinateGetter: sortableKeyboardCoordinates,
    }),
  );

  // -----------------------------------------------------------------------
  // Build tab lists
  // -----------------------------------------------------------------------
  const allCustomTabs = useMemo(
    () =>
      customViews.map((v) => ({
        key: `view-${v.id}`,
        name: v.name,
        view: v,
      })),
    [customViews],
  );

  const sortableIds = allCustomTabs.map((t) => t.view.id);

  // -----------------------------------------------------------------------
  // DnD handler
  // -----------------------------------------------------------------------
  const handleDragEnd = useCallback(
    (event) => {
      const { active, over } = event;
      if (!over || active.id === over.id) return;

      const oldIndex = customViews.findIndex((v) => v.id === active.id);
      const newIndex = customViews.findIndex((v) => v.id === over.id);
      if (oldIndex === -1 || newIndex === -1) return;

      // Build new order
      const reordered = [...customViews];
      const [moved] = reordered.splice(oldIndex, 1);
      reordered.splice(newIndex, 0, moved);

      const order = reordered.map((v, i) => ({ id: v.id, position: i }));
      reorderViews(
        {
          project_id: projectId,
          order,
          expected_revision: savedViewsData?.tab_order?.revision,
        },
        {
          onError: (err) =>
            enqueueSnackbar(
              getRequestErrorMessage(
                err,
                "Could not reorder views. Please retry.",
              ),
              { variant: "error" },
            ),
        },
      );
    },
    [customViews, projectId, reorderViews, savedViewsData?.tab_order?.revision],
  );

  // The search of commands finds this project's scores by what people call
  // them, and by the tab's earlier name.
  const hasScores = visibleFixedTabs.some((t) => t.key === "score-analytics");
  useRegisterCommands(
    "observe-annotation-scores",
    hasScores
      ? [
          {
            id: "go.annotation-scores",
            group: "Go to",
            label: "Go to Annotation scores",
            hint: projectName || undefined,
            keywords: [
              "score analytics",
              "scores",
              "feedback",
              "ratings",
              "thumbs",
              "stars",
              "reviewers",
            ],
            icon: "solar:star-linear",
            requiresLiveRegistration: true,
            run: () => onTabChange("score-analytics"),
          },
        ]
      : [],
    [hasScores, projectName],
  );

  // On a phone the fixed tabs scroll sideways, and many views do anywhere:
  // the open one is in view.
  const tabsRef = useRef(null);
  useEffect(() => {
    tabsRef.current
      ?.querySelector('[role="tab"][aria-selected="true"]')
      ?.scrollIntoView?.({ block: "nearest", inline: "nearest" });
  }, [activeTab, visibleFixedTabs, allCustomTabs]);

  // Where the views' tabs don't all fit, a list names them.
  const viewTabsRef = useRef(null);
  const [viewsOverflow, setViewsOverflow] = useState(false);
  useLayoutEffect(() => {
    const strip = viewTabsRef.current;
    if (!strip) return undefined;
    const measure = () =>
      setViewsOverflow(strip.scrollWidth > strip.clientWidth + 1);
    measure();
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(strip);
    return () => observer.disconnect();
  }, [allCustomTabs]);

  // -----------------------------------------------------------------------
  // Keyboard shortcuts (1-9)
  // -----------------------------------------------------------------------
  useEffect(() => {
    const handleKeyDown = (e) => {
      if (typingInto(e.target) || typingInto(document.activeElement)) return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;

      if (e.key === "a" || e.key === "A") {
        // With the hub on, A still opens Insights' reports: in the hub.
        if (insightsHubEnabled) {
          if (e.repeat || e.isComposing || e.keyCode === 229) return;
          if (insideOverlay(e.target) || insideOverlay(document.activeElement))
            return;
          navigate(hubPath(projectId, HUB_TABS.REPORTS));
          return;
        }
        // Already on Insights: keep its URL (the report, run or new report
        // open there).
        if (
          activeTab !== "insights" &&
          visibleFixedTabs.some((t) => t.key === "insights")
        )
          onTabChange("insights");
        return;
      }
      if (e.key === "t" || e.key === "T") {
        // A held key's repeats and an IME composition are not a fresh press.
        if (e.repeat || e.isComposing || e.keyCode === 229) return;
        if (insideOverlay(e.target) || insideOverlay(document.activeElement))
          return;
        if (topicsShortcut) navigate(hubPath(projectId, HUB_TABS.TOPICS));
        return;
      }
      const num = parseInt(e.key, 10);
      if (isNaN(num) || num < 1 || num > 9) return;

      if (num <= 3) {
        const fixedTab = visibleFixedTabs.find(
          (tab) => tab.shortcut === String(num),
        );
        if (fixedTab) onTabChange(fixedTab.key);
      } else {
        const idx = num - 4;
        if (idx < allCustomTabs.length) {
          onTabChange(allCustomTabs[idx].key);
        }
      }
    };

    document.addEventListener("keydown", handleKeyDown);
    return () => document.removeEventListener("keydown", handleKeyDown);
  }, [
    onTabChange,
    allCustomTabs,
    visibleFixedTabs,
    activeTab,
    topicsShortcut,
    insightsHubEnabled,
    navigate,
    projectId,
  ]);

  // -----------------------------------------------------------------------
  // Tab action handlers
  // -----------------------------------------------------------------------
  const handleContextMenu = useCallback(
    (x, y, viewId) => {
      if (!canManageViews) return;
      openContextMenu(x, y, viewId);
    },
    [canManageViews, openContextMenu],
  );

  const handleClose = useCallback(
    (viewId) => {
      if (!canManageViews) return;
      const view = customViews.find((v) => v.id === viewId);
      if (view?.can_delete) setDeletingView(view);
    },
    [canManageViews, customViews],
  );

  const handleRenameSubmit = useCallback(
    (viewId, newName) => {
      if (!canManageViews) {
        stopRenaming();
        return;
      }
      const view = customViews.find((v) => v.id === viewId);
      if (!view?.can_edit) {
        stopRenaming();
        return;
      }
      updateView(
        { id: viewId, name: newName, expected_revision: view.revision },
        {
          onError: (err) =>
            enqueueSnackbar(
              getRequestErrorMessage(err, "Failed to rename view"),
              {
                variant: "error",
              },
            ),
        },
      );
      // Always exit edit mode — a lingering rename state would re-submit on blur.
      stopRenaming();
    },
    [canManageViews, updateView, stopRenaming, customViews],
  );

  const handleRenameCancel = useCallback(() => {
    stopRenaming();
  }, [stopRenaming]);

  return (
    <Box
      data-observe-tab-bar
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        flexWrap: "wrap",
        minHeight: 36,
        columnGap: 1,
        rowGap: 0.75,
        containerType: "inline-size",
        containerName: BAR,
      }}
    >
      {/* ── Left: Tabs ── */}
      <Box
        ref={tabsRef}
        data-observe-tabs-group
        role="tablist"
        aria-label="Observe views"
        onKeyDown={(event) => {
          if (
            !["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key) ||
            event.target.closest("input")
          )
            return;
          // DnD handles arrows on its own drag handle.
          if (event.target.getAttribute("role") !== "tab") return;
          const tabs = [
            ...event.currentTarget.querySelectorAll('[role="tab"]'),
          ];
          const index = tabs.indexOf(event.target);
          const next =
            event.key === "Home"
              ? 0
              : event.key === "End"
                ? tabs.length - 1
                : (index +
                    (event.key === "ArrowRight" ? 1 : -1) +
                    tabs.length) %
                  tabs.length;
          event.preventDefault();
          tabs[next]?.focus();
        }}
        sx={{
          display: "flex",
          alignItems: "center",
          gap: "4px",
          flex: "1 1 auto",
          maxWidth: "100%",
        }}
      >
        {/* Fixed tabs — always pinned */}
        <Box
          data-fixed-section
          sx={{
            display: "flex",
            alignItems: "center",
            gap: "4px",
            flexShrink: 0,
            maxWidth: "100%",
            overflowX: "auto",
            overflowY: "hidden",
          }}
        >
          {visibleFixedTabs.map((tab) => (
            <FixedTab
              key={tab.key}
              tabKey={tab.key}
              label={tab.label}
              icon={tab.icon}
              shortcut={tab.shortcut}
              isActive={activeTab === tab.key}
              locked={tab.feature === CAPABILITY.INSIGHTS && insightsDenied}
              onClick={(key) =>
                // Re-clicking Insights would reset its URL (mode, scope).
                !(key === "insights" && activeTab === "insights") &&
                onTabChange(key)
              }
            />
          ))}
          {/* A link, not a tab: it leaves Observe for the Insights hub, the
              only home of Topics, Ask and Reports while the hub is on. It is
              bordered like the tabs, with the hub's own icon, its sidebar
              name and a ↗. Like a tab, it carries the Enterprise mark when it
              opens onto an upgrade gate. */}
          {insightsHubEnabled && (
            <CustomTooltip
              show
              title={
                hubLinkLocked
                  ? `Enterprise feature · ${hubLinkHint}`
                  : hubLinkHint
              }
              placement="bottom"
              arrow
              size="small"
              type="black"
            >
              <ButtonBase
                component={RouterLink}
                to={hubPath(projectId, hubLinkTab)}
                aria-label={
                  hubLinkLocked
                    ? "Open in Insights hub, Enterprise feature"
                    : "Open in Insights hub"
                }
                data-insights-hub-link
                sx={{
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 0.75,
                  height: 26,
                  px: "5px",
                  // The tabs' chip (FixedTab): border, radius and surface.
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: "4px",
                  bgcolor: "background.paper",
                  color: "text.primary",
                  flexShrink: 0,
                  transition: "background-color 100ms",
                  "&:hover": { bgcolor: "background.neutral" },
                }}
              >
                {/* The Insights hub's icon in the sidebar. */}
                <Iconify
                  icon="solar:chart-2-linear"
                  width={14}
                  sx={hideInNarrowBar}
                />
                <Typography
                  component="span"
                  variant="s1"
                  sx={{
                    fontWeight: 500,
                    // The same typeface as the tabs beside it (FixedTab).
                    fontFamily: "'IBM Plex Sans', sans-serif",
                    color: "inherit",
                    whiteSpace: "nowrap",
                  }}
                >
                  Insights
                </Typography>
                <Iconify
                  icon="solar:arrow-right-up-linear"
                  width={13}
                  sx={{ color: "text.secondary" }}
                />
                {hubLinkLocked && <EnterpriseMark compact />}
              </ButtonBase>
            </CustomTooltip>
          )}
        </Box>

        {/* Divider between fixed and custom tabs */}
        {customViews.length > 0 && (
          <Divider
            orientation="vertical"
            flexItem
            sx={{ mx: 0.5, my: 1, borderColor: "divider", flexShrink: 0 }}
          />
        )}

        {/* Custom view tabs — horizontally scrollable, sortable via DnD */}
        <Box
          ref={viewTabsRef}
          sx={{
            display: "flex",
            alignItems: "center",
            gap: "4px",
            // As wide as its views, so "+" stands right after the last tab.
            flex: "0 1 auto",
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
          <DndContext
            sensors={sensors}
            collisionDetection={closestCenter}
            onDragEnd={handleDragEnd}
          >
            <SortableContext
              items={sortableIds}
              strategy={horizontalListSortingStrategy}
            >
              {allCustomTabs.map((tab, idx) => (
                <SortableViewTab
                  key={tab.key}
                  tab={tab}
                  idx={idx}
                  isActive={activeTab === tab.key}
                  isDirty={isDirty}
                  projectName={projectName}
                  isRenaming={
                    canManageViews &&
                    editingTabId === tab.view.id &&
                    tab.view.can_edit
                  }
                  canManage={canManageViews}
                  onClick={onTabChange}
                  // The server refuses a Viewer every change of a view, their
                  // own included.
                  canMove={canEdit}
                  onClose={canEdit ? handleClose : undefined}
                  onContextMenu={canEdit ? handleContextMenu : undefined}
                  onRenameSubmit={handleRenameSubmit}
                  onRenameCancel={handleRenameCancel}
                />
              ))}
            </SortableContext>
          </DndContext>
        </Box>

        {isLoadingViews && (
          <CircularProgress size={16} aria-label="Loading views" />
        )}
        {isError && (
          <Button onClick={refreshViews} size="small">
            Retry views
          </Button>
        )}

        {viewsOverflow && (
          <OverflowButton
            views={allCustomTabs}
            activeKey={activeTab}
            onSelect={onTabChange}
          />
        )}

        {/* Create view button — pinned after scrollable area. Insights, Query and
            pages without a list (canSaveView false) have no list config to
            save as a view. */}
        {showCreateView && (
          <CustomTooltip
            show
            title="Create new view"
            placement="bottom"
            arrow
            size="small"
            type="black"
          >
            <ButtonBase
              ref={createButtonRef}
              aria-label="Create new view"
              data-create-view-btn
              onClick={(e) => setSaveViewAnchor(e.currentTarget)}
              sx={{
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

      {/* ── Right: Toolbar portal target + renderRight fallback ── */}
      <Box
        data-observe-toolbar-group
        sx={{
          display: "flex",
          alignItems: "center",
          flexWrap: "wrap",
          gap: 1,
          // The room the tabs leave, or a line of its own, goes to the toolbar:
          // its search grows and its actions stand at the end.
          flex: "999 0 auto",
          ml: "auto",
          maxWidth: "100%",
        }}
      >
        {/* Portal target — ObserveToolbar renders into this */}
        <Box
          id="observe-toolbar-slot"
          sx={{
            display: "flex",
            alignItems: "center",
            flexWrap: "wrap",
            gap: 1,
            flex: "1 1 auto",
            maxWidth: "100%",
          }}
        />
        {renderRight}
      </Box>

      {deletingView && (
        <DeleteViewDialog
          view={deletingView}
          projectId={projectId}
          projectName={projectName}
          onClose={() => {
            const id = deletingView.id;
            setDeletingView(null);
            requestAnimationFrame(() =>
              document.querySelector(`[data-view-id="${id}"]`)?.focus(),
            );
          }}
          onDeleted={(id) => {
            if (activeTab === `view-${id}`) onTabChange("traces");
          }}
        />
      )}
      {sharingNewView && (
        <ShareViewDialog
          view={sharingNewView}
          projectName={projectName}
          pending={isSavingView}
          onClose={() => setSharingNewView(null)}
          onConfirm={() =>
            handleSaveViewConfirm(sharingNewView.name, "project", true)
          }
        />
      )}
      {/* Save View Popover — inline, anchored to "+" button */}
      <SaveViewPopover
        anchorEl={saveViewAnchor}
        open={showCreateView && Boolean(saveViewAnchor)}
        onClose={() => setSaveViewAnchor(null)}
        onSave={handleSaveViewConfirm}
        isLoading={isSavingView}
        existingNames={ownViewNames}
        projectName={projectName}
        allowSharing={
          !activeTab?.startsWith("view-") ||
          customViews.find((v) => `view-${v.id}` === activeTab)?.is_owner
        }
      />
    </Box>
  );
};

ObserveTabBar.propTypes = {
  projectId: PropTypes.string.isRequired,
  activeTab: PropTypes.string.isRequired,
  onTabChange: PropTypes.func.isRequired,
  renderRight: PropTypes.node,
  projectSource: PropTypes.string,
  projectName: PropTypes.string,
  canSaveView: PropTypes.bool,
  canManageViews: PropTypes.bool,
};

export default React.memo(ObserveTabBar);
