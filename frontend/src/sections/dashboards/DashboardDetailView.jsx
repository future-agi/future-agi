import { getDateRangeDisplayEnd } from "src/components/custom-datepicker/dateRange";
import LandingPageCard from "src/components/LandingPageCard/LandingPageCard";
import React, {
  forwardRef,
  useCallback,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import {
  Box,
  Breadcrumbs,
  Button,
  Chip,
  CircularProgress,
  ClickAwayListener,
  Divider,
  IconButton,
  InputBase,
  Link,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Stack,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import Section from "src/components/section";
import { LoadingScreen } from "src/components/loading-screen";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import { paths } from "src/routes/paths";
import { metricDashboardDescription } from "../derived-metrics/metric_dashboard_description";
import {
  useDashboardDetail,
  useUpdateDashboard,
  useUpdateWidget,
  useDeleteWidget,
  useDeleteDashboard,
  useExportDashboard,
  useReorderWidgets,
  useDuplicateWidget,
  useCreateWidget,
} from "src/hooks/useDashboards";
import { useCrossWorkspaceRecovery } from "src/hooks/use_cross_workspace_recovery";
import { format } from "date-fns";
import Iconify from "src/components/iconify";
import {
  DATE_PRESETS,
  WIDTH_OPTIONS,
  MIN_WIDGET_HEIGHT,
  DEFAULT_WIDGET_HEIGHT,
  DATE_CHIP_SX,
} from "./constants";
import CustomDateRangePicker from "src/components/custom-datepicker/DatePicker";
import { ConfirmDialog } from "src/components/custom-dialog";
import { ShareDialog } from "src/components/share-dialog";
import { useSnackbar } from "src/components/snackbar";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import WidgetChart from "./WidgetChart";
import TopicsWidget from "./TopicsWidget";
import SQLQueryWidget from "src/sections/projects/SQLQuery/SQLQueryWidget";
import { HUB_TABS, hubPath } from "src/sections/insights-hub/insightsHubLinks";
import {
  dashboardCustomDates,
  dashboardDisplayDates,
  dashboardTimeSearch,
  resolveGlobalDateRange,
} from "./dashboardDateRange";
import useCanEditDashboard from "./hooks/useCanEditDashboard";
import TruncatedTooltipText from "./TruncatedTooltipText";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import {
  buildWidgetAlertCreateUrl,
  canCreateAlertFromWidget,
} from "./widgetAlertPrefill";
import { downloadDashboardJson } from "./dashboardExportImport";
import {
  DndContext,
  DragOverlay,
  PointerSensor,
  closestCenter,
  useSensor,
  useSensors,
  useDraggable,
  useDroppable,
} from "@dnd-kit/core";

/** Group a flat sorted widget list into rows based on cumulative widths.
 *  Widgets in each row are normalized so their widths sum to exactly 12. */
function computeRows(widgets) {
  const sorted = [...widgets].sort((a, b) => a.position - b.position);
  const rows = [];
  let currentRow = [];
  let rowWidth = 0;
  for (const w of sorted) {
    const width = w.width || 12;
    if (rowWidth + width > 12 && currentRow.length > 0) {
      rows.push(currentRow);
      currentRow = [{ ...w, width }];
      rowWidth = width;
    } else {
      currentRow.push({ ...w, width });
      rowWidth += width;
    }
  }
  if (currentRow.length > 0) rows.push(currentRow);

  return rows;
}

// Widget editor routes carry the dashboard's time selection (`timeQuery`, from
// dashboardTimeSearch) so the editor opens on, and returns to, the same window.
const widgetEditorPath = (dashboardId, widgetId, timeQuery = "") =>
  `/dashboard/dashboards/${dashboardId}/widget/${widgetId}${timeQuery}`;

// A Topics view (added from Insights) is changed where it came from.
const TOPICS_SOURCE = "topics";

const widgetEditPath = (widget, dashboardId, timeQuery) => {
  if (widget.query_config?.source === TOPICS_SOURCE)
    return hubPath(widget.query_config.project_id ?? null, HUB_TABS.TOPICS);
  return widget.query_config?.source === "sql"
    ? `/dashboard/observe/${encodeURIComponent(widget.query_config.project_id)}/query?saved=${encodeURIComponent(widget.query_config.saved_query_id)}`
    : widgetEditorPath(dashboardId, widget.id, timeQuery);
};

const widgetPropType = PropTypes.shape({
  id: PropTypes.oneOfType([PropTypes.string, PropTypes.number]).isRequired,
  name: PropTypes.string,
  description: PropTypes.string,
  position: PropTypes.number,
  width: PropTypes.number,
  height: PropTypes.number,
  query_config: PropTypes.object,
  chart_config: PropTypes.object,
});

// ---------------------------------------------------------------------------
// InlineEdit — click-to-edit text field
// ---------------------------------------------------------------------------
const InlineEdit = forwardRef(function InlineEdit(
  { value, onSave, placeholder, typographyProps, multiline, readOnly = false },
  ref,
) {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(value || "");
  const inputRef = useRef(null);

  const startEdit = useCallback(() => {
    if (readOnly) return;
    setDraft(value || "");
    setEditing(true);
    setTimeout(() => inputRef.current?.focus(), 0);
  }, [readOnly, value]);

  useImperativeHandle(ref, () => ({ startEdit }), [startEdit]);

  const save = () => {
    setEditing(false);
    const trimmed = draft.trim();
    if (trimmed !== (value || "").trim()) {
      onSave(trimmed);
    }
  };

  const handleKeyDown = (e) => {
    if (e.key === "Enter" && !multiline) {
      e.preventDefault();
      save();
    }
    if (e.key === "Escape") {
      setEditing(false);
      setDraft(value || "");
    }
  };

  if (editing) {
    return (
      <ClickAwayListener onClickAway={save}>
        <InputBase
          inputRef={inputRef}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={handleKeyDown}
          multiline={multiline}
          fullWidth
          placeholder={placeholder}
          sx={{
            ...typographyProps?.sx,
            fontSize: typographyProps?.sx?.fontSize || "inherit",
            fontWeight: typographyProps?.sx?.fontWeight || "inherit",
            border: "2px solid",
            borderColor: "primary.main",
            borderRadius: 1,
            px: 1,
            py: 0.5,
          }}
        />
      </ClickAwayListener>
    );
  }

  return (
    <Typography
      {...typographyProps}
      onClick={startEdit}
      sx={{
        cursor: readOnly ? "default" : "pointer",
        borderRadius: 1,
        px: 1,
        py: 0.5,
        border: "2px solid transparent",
        "&:hover": readOnly
          ? undefined
          : {
              border: "2px solid",
              borderColor: "divider",
            },
        transition: "border-color 0.15s",
        ...typographyProps?.sx,
      }}
    >
      {value || (
        <span style={{ opacity: 0.45 }}>{placeholder || "Click to edit"}</span>
      )}
    </Typography>
  );
});

InlineEdit.propTypes = {
  value: PropTypes.string,
  onSave: PropTypes.func.isRequired,
  placeholder: PropTypes.string,
  typographyProps: PropTypes.object,
  multiline: PropTypes.bool,
  readOnly: PropTypes.bool,
};

// ---------------------------------------------------------------------------
// DropZone — droppable area that shows a blue indicator line when hovered
// ---------------------------------------------------------------------------
function DropZone({ id, direction = "vertical", isDragging }) {
  const { setNodeRef, isOver } = useDroppable({ id });

  if (direction === "horizontal") {
    return (
      <Box
        ref={setNodeRef}
        sx={{
          height: isDragging ? 24 : 4,
          width: "100%",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          flexShrink: 0,
          transition: "height 0.2s",
        }}
      >
        <Box
          sx={{
            height: 3,
            width: "100%",
            borderRadius: 2,
            bgcolor: isOver ? "primary.main" : "transparent",
            transition: "background-color 0.15s",
          }}
        />
      </Box>
    );
  }

  // Vertical — invisible when not dragging, expands during drag
  return (
    <Box
      ref={setNodeRef}
      sx={{
        width: isDragging ? 28 : 0,
        minHeight: isDragging ? 120 : 0,
        display: "flex",
        alignItems: "stretch",
        justifyContent: "center",
        flexShrink: 0,
        alignSelf: "stretch",
        transition: "width 0.2s",
        overflow: "hidden",
      }}
    >
      <Box
        sx={{
          width: 3,
          my: 2,
          borderRadius: 2,
          bgcolor: isOver ? "primary.main" : "transparent",
          transition: "background-color 0.15s",
        }}
      />
    </Box>
  );
}

DropZone.propTypes = {
  id: PropTypes.oneOfType([PropTypes.string, PropTypes.number]).isRequired,
  direction: PropTypes.oneOf(["horizontal", "vertical"]),
  isDragging: PropTypes.bool,
};

// ---------------------------------------------------------------------------
// ResizeHandle — draggable divider between adjacent widgets in a row
// Resizes live as you drag, snapping to grid columns.
// ---------------------------------------------------------------------------
function ResizeHandle({
  leftWidget,
  rightWidget,
  containerWidth,
  onResizeEnd,
}) {
  const handleRef = useRef(null);
  const colWidth = containerWidth / 12;

  const handleMouseDown = (e) => {
    e.preventDefault();
    e.stopPropagation();
    const startX = e.clientX;
    const leftStart = leftWidget.width || 6;
    const rightStart = rightWidget.width || 6;
    const totalWidth = leftStart + rightStart;

    // Find the sibling DOM elements for live resizing
    const handleEl = handleRef.current;
    const leftEl = handleEl?.previousElementSibling;
    const rightEl = handleEl?.nextElementSibling;
    // Skip past the DropZone that sits between handle and next widget
    const actualRightEl = rightEl?.getAttribute?.("data-widget-id")
      ? rightEl
      : rightEl?.nextElementSibling;

    let lastCols = leftStart;

    const onMouseMove = (moveE) => {
      document.body.style.cursor = "col-resize";
      const deltaPixels = moveE.clientX - startX;
      const deltaCols = Math.round(deltaPixels / colWidth);
      const newLeft = Math.max(
        2,
        Math.min(totalWidth - 2, leftStart + deltaCols),
      );
      const newRight = totalWidth - newLeft;

      if (newLeft !== lastCols) {
        lastCols = newLeft;
        // Live update the flex of both widgets
        const leftPct = (newLeft / 12) * 100;
        const rightPct = (newRight / 12) * 100;
        if (leftEl) {
          leftEl.style.flex = `1 1 ${leftPct}%`;
          leftEl.style.maxWidth = `${leftPct}%`;
        }
        if (actualRightEl) {
          actualRightEl.style.flex = `1 1 ${rightPct}%`;
          actualRightEl.style.maxWidth = `${rightPct}%`;
        }
      }
    };

    const onMouseUp = (upE) => {
      document.removeEventListener("mousemove", onMouseMove);
      document.removeEventListener("mouseup", onMouseUp);
      document.body.style.cursor = "";
      // Clear inline styles so React takes back control
      if (leftEl) {
        leftEl.style.flex = "";
        leftEl.style.maxWidth = "";
      }
      if (actualRightEl) {
        actualRightEl.style.flex = "";
        actualRightEl.style.maxWidth = "";
      }

      const deltaPixels = upE.clientX - startX;
      const deltaCols = Math.round(deltaPixels / colWidth);
      const newLeft = Math.max(
        2,
        Math.min(totalWidth - 2, leftStart + deltaCols),
      );
      const newRight = totalWidth - newLeft;
      if (newLeft !== leftStart) {
        onResizeEnd(leftWidget.id, newLeft, rightWidget.id, newRight);
      }
    };

    document.addEventListener("mousemove", onMouseMove);
    document.addEventListener("mouseup", onMouseUp);
  };

  return (
    <Box
      ref={handleRef}
      onMouseDown={handleMouseDown}
      sx={{
        width: 12,
        cursor: "col-resize",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        flexShrink: 0,
        alignSelf: "stretch",
        mx: "-6px",
        zIndex: 2,
        position: "relative",
        "&:hover .resize-bar, &:active .resize-bar": { opacity: 1 },
      }}
    >
      <Box
        className="resize-bar"
        sx={{
          width: 3,
          height: "100%",
          borderRadius: 2,
          bgcolor: "primary.main",
          opacity: 0,
          transition: "opacity 0.15s",
        }}
      />
    </Box>
  );
}

ResizeHandle.propTypes = {
  leftWidget: widgetPropType.isRequired,
  rightWidget: widgetPropType.isRequired,
  containerWidth: PropTypes.number.isRequired,
  onResizeEnd: PropTypes.func.isRequired,
};

// ---------------------------------------------------------------------------
// RowResizeHandle — a single horizontal bar below the entire row
// ---------------------------------------------------------------------------
function RowResizeHandle({ row, onRowResize }) {
  const handleMouseDown = (e) => {
    e.preventDefault();
    const startY = e.clientY;
    // Find the row container (parent of this handle)
    const rowEl = e.currentTarget.previousElementSibling;
    const cards = rowEl ? rowEl.querySelectorAll(".MuiCard-root") : [];
    const startHeight = cards.length > 0 ? cards[0].offsetHeight : 320;

    const onMouseMove = (moveE) => {
      const delta = moveE.clientY - startY;
      const newH = Math.max(MIN_WIDGET_HEIGHT, startHeight + delta);
      cards.forEach((card) => {
        card.style.height = `${newH}px`;
      });
      document.body.style.cursor = "row-resize";
    };

    const onMouseUp = (upE) => {
      document.removeEventListener("mousemove", onMouseMove);
      document.removeEventListener("mouseup", onMouseUp);
      document.body.style.cursor = "";
      const delta = upE.clientY - startY;
      const newH = Math.max(MIN_WIDGET_HEIGHT, startHeight + delta);
      if (newH !== startHeight) {
        onRowResize(row, Math.round(newH));
      }
    };

    document.addEventListener("mousemove", onMouseMove);
    document.addEventListener("mouseup", onMouseUp);
  };

  return (
    <Box
      onMouseDown={handleMouseDown}
      sx={{
        width: "100%",
        height: 12,
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        cursor: "row-resize",
        "&:hover .row-resize-bar": { opacity: 1 },
      }}
    >
      <Box
        className="row-resize-bar"
        sx={{
          width: 48,
          height: 4,
          borderRadius: 2,
          bgcolor: "text.disabled",
          opacity: 0,
          transition: "opacity 0.15s",
        }}
      />
    </Box>
  );
}

RowResizeHandle.propTypes = {
  row: PropTypes.arrayOf(widgetPropType).isRequired,
  onRowResize: PropTypes.func.isRequired,
};

// ---------------------------------------------------------------------------
// DraggableWidgetCard — individual widget card with drag handle
// ---------------------------------------------------------------------------
function DraggableWidgetCard({
  widget,
  dashboardId,
  navigate,
  onMenuOpen,
  onCreateAlert,
  canCreateAlerts,
  globalDateRange,
  _isDragActive,
  rowHeight,
  timeQuery,
  isReadOnly,
  refreshRequestId,
  onQuerySettled,
  onRestoreSavedWindow,
}) {
  const { attributes, listeners, setNodeRef, isDragging } = useDraggable({
    id: widget.id,
    data: { widget },
    disabled: isReadOnly,
  });
  const description = widget.description?.trim();
  const canCreateAlert =
    Boolean(canCreateAlerts) && canCreateAlertFromWidget(widget);

  const widgetHeight =
    rowHeight ||
    (widget.height && widget.height > 50
      ? widget.height
      : DEFAULT_WIDGET_HEIGHT);

  return (
    <Box
      ref={setNodeRef}
      data-widget-id={widget.id}
      sx={{
        flex: `1 1 ${((widget.width || 12) / 12) * 100}%`,
        maxWidth: `${((widget.width || 12) / 12) * 100}%`,
        minWidth: 0,
        px: "4px",
        opacity: isDragging ? 0.25 : 1,
        transition: "opacity 0.2s, flex 0.2s",
        position: "relative",
        "&:hover .widget-actions": { opacity: 1 },
        "&:hover .drag-handle": { opacity: 1 },
      }}
    >
      <Section
        variant="panel"
        fillBody
        sx={{
          height: widgetHeight,
          display: "flex",
          flexDirection: "column",
          overflow: "hidden",
        }}
      >
        <Box
          sx={{
            flex: 1,
            minHeight: 0,
            display: "flex",
            flexDirection: "column",
            overflow: "hidden",
          }}
        >
          {/* Header — title row plus description; the block is the drag activator */}
          <div
            {...(isReadOnly ? {} : { ...attributes, ...listeners })}
            style={{
              display: "flex",
              flexDirection: "column",
              marginBottom: 4,
              cursor: isReadOnly ? "default" : "grab",
            }}
          >
            <div
              style={{
                display: "flex",
                flexDirection: "row",
                alignItems: "center",
                minHeight: 24,
              }}
            >
              {!isReadOnly && (
                <Iconify
                  icon="solar:grip-vertical-linear"
                  width={14}
                  sx={{ color: "text.disabled", mr: 0.5, flexShrink: 0 }}
                />
              )}

              <Typography
                variant="subtitle2"
                fontWeight="fontWeightSemiBold"
                noWrap
                sx={{
                  flex: 1,
                  cursor: "pointer",
                  "&:hover": { textDecoration: "underline" },
                }}
                onPointerDown={(e) => e.stopPropagation()}
                onClick={() =>
                  navigate(widgetEditPath(widget, dashboardId, timeQuery))
                }
              >
                {widget.name}
              </Typography>

              {/* Actions */}
              {(canCreateAlert || !isReadOnly) && (
                <Stack
                  className="widget-actions"
                  direction="row"
                  spacing={0}
                  onPointerDown={(e) => e.stopPropagation()}
                  sx={{ opacity: 0, transition: "opacity 0.15s" }}
                >
                  {canCreateAlert && (
                    <Tooltip title="Create alert">
                      <IconButton
                        size="small"
                        aria-label="Create alert"
                        onClick={() => onCreateAlert?.(widget)}
                      >
                        <Iconify icon="solar:bell-bing-linear" width={14} />
                      </IconButton>
                    </Tooltip>
                  )}
                  {!isReadOnly && (
                    <>
                      <Tooltip title="Edit">
                        <IconButton
                          size="small"
                          onClick={() =>
                            navigate(
                              widgetEditPath(widget, dashboardId, timeQuery),
                            )
                          }
                        >
                          <Iconify icon="solar:pen-linear" width={14} />
                        </IconButton>
                      </Tooltip>
                      <Tooltip title="More">
                        <IconButton
                          size="small"
                          aria-label="Widget options"
                          onClick={(e) => onMenuOpen(e, widget)}
                        >
                          <Iconify
                            icon="solar:menu-dots-vertical-linear"
                            width={14}
                          />
                        </IconButton>
                      </Tooltip>
                    </>
                  )}
                </Stack>
              )}
            </div>

            {description && (
              <TruncatedTooltipText text={description}>
                {(measureRef) => (
                  <Typography
                    ref={measureRef}
                    variant="caption"
                    noWrap
                    onPointerDown={(e) => e.stopPropagation()}
                    sx={{
                      color: "text.secondary",
                      pl: isReadOnly ? 0 : "20px",
                      pr: 1,
                      mt: 0.25,
                    }}
                  >
                    {description}
                  </Typography>
                )}
              </TruncatedTooltipText>
            )}
          </div>

          {/* Chart */}
          <Box sx={{ flex: 1, minHeight: 0, overflow: "hidden" }}>
            {widget.query_config?.source === TOPICS_SOURCE ? (
              <TopicsWidget widget={widget} />
            ) : widget.query_config?.source === "sql" ? (
              <SQLQueryWidget
                widget={widget}
                dashboardId={dashboardId}
                onQuerySettled={onQuerySettled}
                globalDateRange={globalDateRange}
                refreshRequestId={refreshRequestId}
              />
            ) : (
              <WidgetChart
                widget={widget}
                dashboardId={dashboardId}
                globalDateRange={globalDateRange}
                refreshRequestId={refreshRequestId}
                onQuerySettled={onQuerySettled}
                onRestoreSavedWindow={onRestoreSavedWindow}
              />
            )}
          </Box>
        </Box>
      </Section>
    </Box>
  );
}

DraggableWidgetCard.propTypes = {
  widget: widgetPropType.isRequired,
  dashboardId: PropTypes.oneOfType([PropTypes.string, PropTypes.number])
    .isRequired,
  navigate: PropTypes.func.isRequired,
  onMenuOpen: PropTypes.func.isRequired,
  onCreateAlert: PropTypes.func,
  canCreateAlerts: PropTypes.bool,
  globalDateRange: PropTypes.object,
  _isDragActive: PropTypes.bool,
  rowHeight: PropTypes.number,
  timeQuery: PropTypes.string,
  isReadOnly: PropTypes.bool,
  refreshRequestId: PropTypes.number,
  onQuerySettled: PropTypes.func,
  onRestoreSavedWindow: PropTypes.func,
};

// ---------------------------------------------------------------------------
// DragOverlayCard — compact preview shown while dragging
// ---------------------------------------------------------------------------
function DragOverlayCard({ widget }) {
  const theme = useTheme();
  return (
    <Section
      variant="panel"
      sx={{
        width: 280,
        height: 120,
        // Section is transparent; the drag preview floats over widgets.
        bgcolor: "background.paper",
        opacity: 0.9,
        boxShadow: theme.shadows[16],
        pointerEvents: "none",
        overflow: "hidden",
      }}
    >
      <Stack direction="row" alignItems="center" spacing={0.5}>
        <Iconify
          icon="solar:grip-vertical-linear"
          width={13}
          sx={{ color: "text.disabled" }}
        />
        <Typography variant="subtitle2" noWrap>
          {widget.name}
        </Typography>
      </Stack>
      <Box
        sx={{
          mt: 1,
          height: 60,
          borderRadius: 1,
          bgcolor: "action.hover",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
        }}
      >
        <Iconify
          icon="solar:graph-up-linear"
          width={22}
          sx={{ color: "text.disabled" }}
        />
      </Box>
    </Section>
  );
}

DragOverlayCard.propTypes = {
  widget: widgetPropType.isRequired,
};

// ---------------------------------------------------------------------------
// Main Component
// ---------------------------------------------------------------------------
export default function DashboardDetailView() {
  const navigate = useNavigate();
  const { dashboardId } = useParams();
  const { enqueueSnackbar } = useSnackbar();

  const { canUpdate, isReadOnly } = useCanEditDashboard();
  const { role } = useAuthContext();
  const canCreateAlerts = Boolean(
    RolePermission.OBSERVABILITY[PERMISSIONS.ADD_TASKS_ALERTS][role],
  );

  const {
    data: dashboard,
    isLoading,
    isError,
    error,
    refetch,
  } = useDashboardDetail(dashboardId);

  // Auto-resolve and switch workspace when a dashboard 404s because it
  // belongs to a different workspace than the one the user is currently in.
  const {
    isResolving,
    isSwitching,
    resolveAttempted,
    resolveError,
    switchError,
    retryResolve,
  } = useCrossWorkspaceRecovery({
    dashboardId,
    isError,
    error,
    isLoading,
  });
  // A resolve-call failure that is transient (network / 5xx) must not be
  // rendered as "not found" — only a definitive 404 means the dashboard is
  // unavailable to this user. A failed workspace switch is transient too:
  // the dashboard exists, we just could not get the user there.
  const resolveFailedTransiently =
    Boolean(resolveError) && resolveError?.statusCode !== 404;
  const switchFailed = Boolean(switchError);
  const updateDashboard = useUpdateDashboard();
  const updateWidget = useUpdateWidget();
  const deleteWidget = useDeleteWidget();
  const deleteDashboard = useDeleteDashboard();
  const exportDashboard = useExportDashboard();
  const reorderWidgets = useReorderWidgets();
  const duplicateWidget = useDuplicateWidget();
  const createWidget = useCreateWidget();

  // Global date filter — restore from URL so returning from widget editor
  // preserves the previously selected preset and, for a custom range, its
  // exact bounds.
  const [searchParams, setSearchParams] = useSearchParams();
  const [datePreset, setDatePreset] = useState(
    () => searchParams.get("timePreset") || null,
  );
  // [start, end] exact wire bounds. The calendar and the chip label read the
  // millisecond Dates derived from them.
  const [customDateRange, setCustomDateRange] = useState(() =>
    dashboardCustomDates(searchParams),
  );
  const datePresetRef = useRef(datePreset);
  const customDateRangeRef = useRef(customDateRange);
  datePresetRef.current = datePreset;
  customDateRangeRef.current = customDateRange;

  const syncTimeSearchParams = (preset, range = customDateRangeRef.current) => {
    const nextTimeParams = new URLSearchParams(
      dashboardTimeSearch(preset, range),
    );
    setSearchParams?.(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.delete("timePreset");
        next.delete("custom_start");
        next.delete("custom_end");
        nextTimeParams.forEach((value, key) => next.set(key, value));
        return next;
      },
      { replace: true },
    );
  };
  const calendarDates = useMemo(
    () => dashboardDisplayDates(customDateRange),
    [customDateRange],
  );
  // Every link into the widget editor carries this; the editor hands it back.
  const timeQuery = dashboardTimeSearch(datePreset, customDateRange);
  const [isDatePickerOpen, setIsDatePickerOpen] = useState(false);
  const customDateAnchorRef = useRef(null);
  // The applied preset and the time its relative range is resolved from.
  // Refresh moves that time to now; custom and Default ranges ignore it.
  const [appliedDate, setAppliedDate] = useState(() => ({
    preset: datePreset,
    reference: new Date(),
  }));
  const setAppliedDatePreset = (preset) => {
    const reference = new Date();
    setAppliedDate((current) =>
      current.preset === preset ? current : { preset, reference },
    );
  };
  const presetTimerRef = useRef(null);
  useEffect(() => () => clearTimeout(presetTimerRef.current), []);

  const selectDatePreset = (preset) => {
    datePresetRef.current = preset;
    setDatePreset(preset);
    syncTimeSearchParams(preset);
    clearTimeout(presetTimerRef.current);
    presetTimerRef.current = setTimeout(
      () => setAppliedDatePreset(preset),
      500,
    );
  };

  const restoreSavedWindow = () => {
    clearTimeout(presetTimerRef.current);
    datePresetRef.current = null;
    setDatePreset(null);
    setAppliedDatePreset(null);
    syncTimeSearchParams(null);
  };

  const applyCustomDatePreset = () => {
    clearTimeout(presetTimerRef.current);
    datePresetRef.current = "custom";
    setDatePreset("custom");
    setAppliedDatePreset("custom");
    syncTimeSearchParams("custom", customDateRangeRef.current);
  };

  const globalDateRange = useMemo(
    () =>
      resolveGlobalDateRange(
        appliedDate.preset,
        customDateRange,
        appliedDate.reference,
      ),
    [appliedDate, customDateRange],
  );

  // Widget context menu
  const [menuAnchor, setMenuAnchor] = useState(null);
  const [menuWidget, setMenuWidget] = useState(null);
  const [shareDialogOpen, setShareDialogOpen] = useState(false);

  // Width submenu
  const [widthMenuAnchor, setWidthMenuAnchor] = useState(null);

  // Dashboard more menu
  const [dashMenuAnchor, setDashMenuAnchor] = useState(null);

  const [confirmDelete, setConfirmDelete] = useState(null);
  const lastConfirmDeleteRef = useRef(null);

  if (confirmDelete) lastConfirmDeleteRef.current = confirmDelete;
  const confirmDeleteView = confirmDelete ?? lastConfirmDeleteRef.current;

  // Grid container ref (for measuring column widths during resize)
  const gridContainerRef = useRef(null);

  // Drag state
  const [activeWidget, setActiveWidget] = useState(null);
  const refreshSequenceRef = useRef(0);
  const pendingRefreshWidgetsRef = useRef(new Set());
  const refreshFailedRef = useRef(false);
  const refreshPausedRef = useRef(false);
  const refreshTimesRef = useRef([]);
  const [refreshRequestId, setRefreshRequestId] = useState(0);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [lastUpdated, setLastUpdated] = useState(null);
  const activeDashboardIdRef = useRef(dashboardId);
  activeDashboardIdRef.current = dashboardId;

  useEffect(() => {
    pendingRefreshWidgetsRef.current.clear();
    refreshFailedRef.current = false;
    refreshPausedRef.current = false;
    refreshTimesRef.current = [];
    setIsRefreshing(false);
    setLastUpdated(null);
    setShareDialogOpen(false);
  }, [dashboardId]);

  // DnD sensors
  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 8 } }),
  );

  const widgets = useMemo(
    () =>
      (dashboard?.widgets || [])
        .slice()
        .sort((a, b) => a.position - b.position),
    [dashboard?.widgets],
  );

  const rows = useMemo(() => computeRows(widgets), [widgets]);

  // The time filter only acts on widgets — hide the bar until one exists
  // (an interactive-but-inert bar on an empty dashboard reads as broken).
  const hasWidgets = widgets.length > 0;

  const handleExportDashboard = useCallback(async () => {
    if (exportDashboard.isPending || !dashboardId) return;
    try {
      const res = await exportDashboard.mutateAsync(dashboardId);
      const payload = res?.data?.result;
      if (!payload) {
        throw new Error("Empty export payload");
      }
      downloadDashboardJson(payload, dashboard?.name);
      enqueueSnackbar("Dashboard exported as JSON", { variant: "success" });
    } catch {
      enqueueSnackbar("Failed to export dashboard", { variant: "error" });
    }
  }, [dashboard?.name, dashboardId, enqueueSnackbar, exportDashboard]);

  const handleRefreshDashboard = useCallback(() => {
    const queryableWidgetIds = widgets
      .filter(
        (widget) =>
          widget.query_config?.metrics?.length > 0 ||
          widget.query_config?.source === "sql",
      )
      .map((widget) => widget.id);
    if (!queryableWidgetIds.length) return;

    refreshSequenceRef.current += 1;
    pendingRefreshWidgetsRef.current = new Set(queryableWidgetIds);
    refreshFailedRef.current = false;
    refreshPausedRef.current = false;
    refreshTimesRef.current = [];
    // Re-anchor the applied relative preset; a pending selection still
    // applies on its own timer.
    const reference = new Date();
    setAppliedDate((current) =>
      current.preset && current.preset !== "custom"
        ? { ...current, reference }
        : current,
    );
    setIsRefreshing(true);
    setRefreshRequestId(refreshSequenceRef.current);
  }, [widgets]);

  const handleWidgetQuerySettled = useCallback(
    ({
      dashboardId: settledDashboardId,
      widgetId,
      refreshRequestId: requestId,
      manualRefresh,
      exact,
      pollingPaused,
      updatedAt,
    }) => {
      if (
        String(settledDashboardId || "") !==
        String(activeDashboardIdRef.current || "")
      ) {
        return;
      }
      const parsedUpdatedAt = updatedAt ? new Date(updatedAt) : null;
      const validUpdatedAt =
        parsedUpdatedAt && !Number.isNaN(parsedUpdatedAt.getTime())
          ? parsedUpdatedAt
          : null;

      if (!manualRefresh) {
        if (exact && validUpdatedAt) {
          setLastUpdated((current) =>
            !current || validUpdatedAt > current ? validUpdatedAt : current,
          );
        }
        return;
      }

      if (requestId !== refreshSequenceRef.current) return;
      const pending = pendingRefreshWidgetsRef.current;
      if (!pending.has(widgetId)) return;

      pending.delete(widgetId);
      if (!exact && !pollingPaused) refreshFailedRef.current = true;
      if (pollingPaused) refreshPausedRef.current = true;
      if (exact && validUpdatedAt) refreshTimesRef.current.push(validUpdatedAt);

      if (pending.size === 0) {
        setIsRefreshing(false);
        if (!refreshFailedRef.current && !refreshPausedRef.current) {
          const completedAt = refreshTimesRef.current.reduce(
            (latest, value) => (!latest || value > latest ? value : latest),
            null,
          );
          if (completedAt) setLastUpdated(completedAt);
        }
      }
    },
    [],
  );

  // --- Handlers ---

  const titleEditRef = useRef(null);

  const handleNameSave = useCallback(
    (name) => {
      if (name) updateDashboard.mutate({ id: dashboardId, data: { name } });
    },
    [dashboardId, updateDashboard],
  );

  const handleDescSave = useCallback(
    (description) => {
      updateDashboard.mutate({ id: dashboardId, data: { description } });
    },
    [dashboardId, updateDashboard],
  );

  const handleDragStart = useCallback(
    (event) => {
      const w = widgets.find((w) => w.id === event.active.id);
      setActiveWidget(w || null);
    },
    [widgets],
  );

  const handleDragEnd = useCallback(
    (event) => {
      setActiveWidget(null);
      const { active, over } = event;
      if (!over) return;

      const draggedId = active.id;
      const dropId = String(over.id);

      // Parse drop zone ID
      // Formats:
      //   "gap-r{rowIdx}-{insertIdx}"  → insert before widget at insertIdx in row
      //   "gap-r{rowIdx}-end"          → insert after last widget in row
      //   "gap-row-{rowIdx}"           → new row before row rowIdx
      //   "gap-row-end"                → new row at the end

      // Build a mutable copy of rows (excluding the dragged widget)
      const draggedWidget = widgets.find((w) => w.id === draggedId);
      if (!draggedWidget) return;

      const rowsCopy = rows
        .map((row) => row.filter((w) => w.id !== draggedId))
        .filter((row) => row.length > 0);

      let targetRowIdx;
      let insertIdx;
      let isNewRow = false;

      if (dropId.startsWith("gap-row-end")) {
        // New row at the bottom
        isNewRow = true;
        targetRowIdx = rowsCopy.length;
      } else if (dropId.startsWith("gap-row-")) {
        // New row before rowIdx
        isNewRow = true;
        targetRowIdx = parseInt(dropId.replace("gap-row-", ""), 10);
        // Adjust targetRowIdx if the dragged widget was in an earlier row that collapsed
        const origRowIdx = rows.findIndex((r) =>
          r.some((w) => w.id === draggedId),
        );
        if (origRowIdx >= 0 && origRowIdx < targetRowIdx) {
          const origRow = rows[origRowIdx];
          if (origRow.length === 1) {
            // That row will collapse, shift target down
            targetRowIdx = Math.max(0, targetRowIdx - 1);
          }
        }
      } else if (dropId.startsWith("gap-r")) {
        const match = dropId.match(/^gap-r(\d+)-(.+)$/);
        if (!match) return;
        const rawRowIdx = parseInt(match[1], 10);
        const posStr = match[2];

        // Adjust rowIdx for collapsed rows
        // Map from original row index to rowsCopy index
        let adjustedRowIdx = rawRowIdx;
        const origRowIdx = rows.findIndex((r) =>
          r.some((w) => w.id === draggedId),
        );
        if (origRowIdx >= 0 && origRowIdx < rawRowIdx) {
          const origRow = rows[origRowIdx];
          if (origRow.length === 1) {
            adjustedRowIdx = Math.max(0, rawRowIdx - 1);
          }
        }

        targetRowIdx = Math.min(adjustedRowIdx, rowsCopy.length - 1);
        if (targetRowIdx < 0) {
          isNewRow = true;
          targetRowIdx = 0;
        } else {
          insertIdx =
            posStr === "end"
              ? rowsCopy[targetRowIdx].length
              : parseInt(posStr, 10);
          // Check if row can accept another widget (max 4 per row)
          if (rowsCopy[targetRowIdx].length >= 4) {
            // Can't fit, create new row instead
            isNewRow = true;
          }
        }
      } else {
        return; // Unknown drop zone
      }

      if (isNewRow) {
        // Insert a new row with just the dragged widget at full width
        rowsCopy.splice(targetRowIdx, 0, [{ ...draggedWidget, width: 12 }]);
      } else {
        // Insert into existing row and redistribute widths
        const row = rowsCopy[targetRowIdx];
        row.splice(insertIdx, 0, draggedWidget);
        const n = row.length;
        const perWidget = Math.floor(12 / n);
        const remainder = 12 - perWidget * n;
        for (let i = 0; i < row.length; i++) {
          row[i] = {
            ...row[i],
            width: perWidget + (i < remainder ? 1 : 0),
          };
        }
      }

      // Also redistribute the source row if it lost a widget
      for (const row of rowsCopy) {
        const totalW = row.reduce((s, w) => s + (w.width || 12), 0);
        if (totalW < 12 && row.length > 0 && row.length <= 4) {
          const n = row.length;
          const perWidget = Math.floor(12 / n);
          const remainder = 12 - perWidget * n;
          for (let i = 0; i < row.length; i++) {
            row[i] = {
              ...row[i],
              width: perWidget + (i < remainder ? 1 : 0),
            };
          }
        }
      }

      // Flatten rows into a new ordered list with positions
      const newOrder = rowsCopy.flat().map((w) => ({
        id: w.id,
        width: w.width || 12,
      }));

      reorderWidgets.mutate({
        dashboardId,
        order: newOrder,
        expectedUpdatedAt: dashboard?.updated_at,
      });
    },
    [dashboardId, dashboard?.updated_at, widgets, rows, reorderWidgets],
  );

  const handleWidgetMenuOpen = useCallback((e, widget) => {
    e.stopPropagation();
    setMenuAnchor(e.currentTarget);
    setMenuWidget(widget);
  }, []);

  const handleCreateWidgetAlert = useCallback(
    (widget) => {
      if (!canCreateAlertFromWidget(widget)) return;
      navigate(buildWidgetAlertCreateUrl(widget, dashboard));
    },
    [navigate, dashboard],
  );

  const closeWidgetMenu = () => {
    setMenuAnchor(null);
    setMenuWidget(null);
    setWidthMenuAnchor(null);
  };

  const handleDeleteWidget = () => {
    setConfirmDelete({ type: "widget", target: menuWidget });
    closeWidgetMenu();
  };

  const handleDuplicateWidget = () => {
    if (menuWidget) {
      duplicateWidget.mutate({ dashboardId, widgetId: menuWidget.id });
    }
    closeWidgetMenu();
  };

  const handleWidthChange = (newWidth) => {
    if (menuWidget) {
      updateWidget.mutate({
        dashboardId,
        widgetId: menuWidget.id,
        data: { width: newWidth },
      });
    }
    closeWidgetMenu();
  };

  const handleDeleteDashboard = () => {
    setDashMenuAnchor(null);
    setConfirmDelete({ type: "dashboard" });
  };

  // Single confirm handler for both delete dialogs; branches on the key.
  // Closes only once the request settles (not synchronously mid-flight).
  const handleConfirmDelete = () => {
    if (confirmDelete?.type === "widget") {
      if (!confirmDelete.target) return;
      deleteWidget.mutate(
        { dashboardId, widgetId: confirmDelete.target.id },
        {
          onSuccess: () =>
            enqueueSnackbar("Widget deleted", { variant: "success" }),
          onSettled: () => setConfirmDelete(null),
        },
      );
    } else if (confirmDelete?.type === "dashboard") {
      deleteDashboard.mutate(dashboardId, {
        onSuccess: () => {
          enqueueSnackbar("Dashboard deleted", { variant: "success" });
          navigate(paths.dashboard.dashboards.root);
        },
        onSettled: () => setConfirmDelete(null),
      });
    }
  };

  const handleRowResize = useCallback(
    (rowWidgets, newHeight) => {
      // Update height for all widgets in the row
      rowWidgets.forEach((w) => {
        updateWidget.mutate({
          dashboardId,
          widgetId: w.id,
          data: { height: newHeight },
        });
      });
    },
    [dashboardId, updateWidget],
  );

  const handleWidthResize = useCallback(
    (leftId, leftWidth, rightId, rightWidth) => {
      // Patch only the two resized widgets so concurrent edits to other
      // widgets are not overwritten from this tab's cached layout.
      if (leftId) {
        updateWidget.mutate({
          dashboardId,
          widgetId: leftId,
          data: { width: leftWidth },
        });
      }
      if (rightId && rightId !== leftId) {
        updateWidget.mutate({
          dashboardId,
          widgetId: rightId,
          data: { width: rightWidth },
        });
      }
    },
    [dashboardId, updateWidget],
  );

  const addingToRowRef = useRef(false);
  const [isAddingRow, setIsAddingRow] = useState(false);

  const handleAddToRow = useCallback(
    async (rowIdx) => {
      if (
        addingToRowRef.current ||
        createWidget.isPending ||
        reorderWidgets.isPending
      ) {
        return;
      }
      const row = rows[rowIdx];
      if (!row || row.length >= 4) return;

      addingToRowRef.current = true;
      setIsAddingRow(true);

      // Compute new widget width — redistribute evenly
      const newCount = row.length + 1;
      const perWidget = Math.floor(12 / newCount);
      const remainder = 12 - perWidget * newCount;

      // Compute position: just after the last widget in this row
      const lastInRow = row[row.length - 1];
      const lastPos = lastInRow?.position ?? 0;

      try {
        // Create a blank widget placed into this row
        const res = await createWidget.mutateAsync({
          dashboardId,
          data: {
            name: "Untitled widget",
            query_config: {},
            chart_config: {},
            width: perWidget,
            height: row[0]?.height || DEFAULT_WIDGET_HEIGHT,
            position: lastPos + 1,
          },
        });

        const newWidgetId = res.data?.result?.id;
        if (!newWidgetId) return;

        // Build updated order: redistribute widths for this row
        const newOrder = [];
        for (let ri = 0; ri < rows.length; ri++) {
          for (let wi = 0; wi < rows[ri].length; wi++) {
            const w = rows[ri][wi];
            if (ri === rowIdx) {
              const idx = wi;
              newOrder.push({
                id: w.id,
                width: perWidget + (idx < remainder ? 1 : 0),
              });
            } else {
              newOrder.push({ id: w.id, width: w.width || 12 });
            }
          }
          // Insert new widget at end of target row
          if (ri === rowIdx) {
            newOrder.push({
              id: newWidgetId,
              width: perWidget + (row.length < remainder ? 1 : 0),
            });
          }
        }

        await reorderWidgets.mutateAsync({ dashboardId, order: newOrder });

        // Navigate to edit the new widget
        navigate(widgetEditorPath(dashboardId, newWidgetId, timeQuery));
      } catch (err) {
        // error handled silently
      } finally {
        addingToRowRef.current = false;
        setIsAddingRow(false);
      }
    },
    [dashboardId, rows, createWidget, reorderWidgets, navigate, timeQuery],
  );

  // --- Render ---

  if (isLoading) {
    return <LoadingScreen sx={{ height: "60vh" }} />;
  }

  // Looking for the dashboard in another workspace that the user belongs to.
  // isSwitching keeps this up through the workspace-switch POST until the
  // hard reload — otherwise "not found" flashes for the round-trip.
  if (isResolving || isSwitching) {
    return (
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          justifyContent: "center",
          alignItems: "center",
          height: "60vh",
          gap: 2,
        }}
      >
        <CircularProgress />
        <Typography color="text.secondary">
          Looking for this dashboard…
        </Typography>
      </Box>
    );
  }

  // A definite 404 (after the cross-workspace resolve has run) is the only
  // case rendered as "not found". Transient failures (network / 5xx) must
  // not masquerade as a missing dashboard — they surface through the global
  // error toast and a retry via refetch. This applies to the resolve call
  // itself too: a transient resolve failure retries instead of claiming the
  // dashboard doesn't exist.
  if (!dashboard) {
    if (
      (isError && error?.statusCode !== 404) ||
      resolveFailedTransiently ||
      switchFailed
    ) {
      return (
        <Box
          sx={{
            display: "flex",
            flexDirection: "column",
            justifyContent: "center",
            alignItems: "center",
            height: "60vh",
            gap: 2,
          }}
        >
          <Typography color="text.secondary">
            Something went wrong while loading this dashboard.
          </Typography>
          <Button
            variant="outlined"
            size="small"
            onClick={() => {
              refetch();
              retryResolve();
            }}
          >
            Retry
          </Button>
        </Box>
      );
    }
    return (
      <Box
        sx={{
          display: "flex",
          justifyContent: "center",
          alignItems: "center",
          height: "60vh",
        }}
      >
        <Typography color="text.secondary">
          {resolveAttempted
            ? "Dashboard not found or you may not have access to this workspace."
            : "Dashboard not found"}
        </Typography>
      </Box>
    );
  }

  const containerWidth = gridContainerRef.current?.offsetWidth || 1200;

  return (
    <Box
      sx={{
        display: "flex",
        flex: 1,
        flexDirection: "column",
        bgcolor: "background.paper",
        minHeight: "100vh",
      }}
    >
      {/* ---- Top bar: breadcrumb + actions ---- */}
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="center"
        sx={{ px: 3, pt: 2, pb: 0 }}
      >
        <Breadcrumbs
          separator={<Iconify icon="solar:alt-arrow-right-linear" width={14} />}
        >
          <Link
            underline="hover"
            color="text.secondary"
            sx={{ cursor: "pointer", fontSize: "11px" }}
            onClick={() => navigate(paths.dashboard.dashboards.root)}
          >
            Dashboards
          </Link>
          <Typography color="text.primary" fontSize="11px">
            {dashboard.name}
          </Typography>
        </Breadcrumbs>

        <Stack direction="row" spacing={0.5} alignItems="center">
          {hasWidgets && lastUpdated && (
            <Stack
              direction="row"
              spacing={0.5}
              alignItems="center"
              sx={{ mr: 0.5 }}
            >
              <Iconify
                icon="solar:clock-circle-linear"
                width={13}
                sx={{ color: "text.secondary" }}
              />
              <Typography variant="caption" color="text.secondary" noWrap>
                Last updated {format(lastUpdated, "MMM d, yyyy, h:mm a")}
              </Typography>
            </Stack>
          )}
          {hasWidgets && (
            <Button
              size="small"
              variant="outlined"
              startIcon={
                isRefreshing ? (
                  <CircularProgress size={14} color="inherit" />
                ) : (
                  <Iconify icon="solar:refresh-linear" width={14} />
                )
              }
              onClick={handleRefreshDashboard}
              disabled={isRefreshing}
            >
              {isRefreshing ? "Refreshing" : "Refresh"}
            </Button>
          )}
          <Tooltip title="Export dashboard as JSON">
            <span>
              <IconButton
                size="small"
                aria-label="Export dashboard as JSON"
                onClick={handleExportDashboard}
                disabled={exportDashboard.isPending}
                sx={{ color: "text.secondary" }}
              >
                {exportDashboard.isPending ? (
                  <CircularProgress size={16} color="inherit" />
                ) : (
                  <Iconify icon="solar:download-minimalistic-linear" width={18} />
                )}
              </IconButton>
            </span>
          </Tooltip>
          <Tooltip title="Share dashboard">
            <IconButton
              size="small"
              aria-label="Share dashboard"
              onClick={() => setShareDialogOpen(true)}
              sx={{ color: "text.secondary" }}
            >
              <Iconify icon="solar:share-linear" width={18} />
            </IconButton>
          </Tooltip>
          {!isReadOnly && (
            <Tooltip title="More options">
              <IconButton
                size="small"
                aria-label="Dashboard options"
                onClick={(e) => setDashMenuAnchor(e.currentTarget)}
              >
                <Iconify icon="solar:menu-dots-linear" width={18} />
              </IconButton>
            </Tooltip>
          )}
        </Stack>
      </Stack>

      {/* ---- Global date filter bar (hidden until the dashboard has widgets) ---- */}
      {hasWidgets && (
        <>
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.5}
            sx={{
              px: 3,
              py: 1.5,
              borderBottom: "1px solid",
              borderColor: "divider",
              flexWrap: "wrap",
              gap: 0.5,
            }}
          >
            <Chip
              ref={customDateAnchorRef}
              icon={
                <Iconify
                  icon="solar:calendar-linear"
                  width={14}
                  sx={{ color: "inherit !important" }}
                />
              }
              label={
                datePreset === "custom" && calendarDates
                  ? `${format(calendarDates[0], "MMM dd")} - ${format(getDateRangeDisplayEnd(calendarDates), "MMM dd")}`
                  : "Custom"
              }
              size="small"
              variant={datePreset === "custom" ? "filled" : "outlined"}
              color={datePreset === "custom" ? "primary" : "default"}
              onClick={() => setIsDatePickerOpen(true)}
              sx={DATE_CHIP_SX}
            />
            {DATE_PRESETS.filter((p) => p.value !== "custom").map((preset) => (
              <Chip
                key={preset.value}
                label={preset.label}
                size="small"
                variant={datePreset === preset.value ? "filled" : "outlined"}
                color={datePreset === preset.value ? "primary" : "default"}
                onClick={() =>
                  selectDatePreset(
                    datePreset === preset.value ? null : preset.value,
                  )
                }
                sx={DATE_CHIP_SX}
              />
            ))}
            <Chip
              label="Default"
              size="small"
              variant={!datePreset ? "filled" : "outlined"}
              color={!datePreset ? "primary" : "default"}
              onClick={() => selectDatePreset(null)}
              sx={DATE_CHIP_SX}
            />
          </Stack>

          <CustomDateRangePicker
            open={isDatePickerOpen}
            onClose={() => setIsDatePickerOpen(false)}
            anchorEl={customDateAnchorRef.current}
            value={customDateRange}
            displayValue={calendarDates}
            setDateFilter={(filter) => {
              // Store the bounds as given, not as Dates: an unchanged
              // selection comes back with its exact wire bounds.
              if (filter?.[0] && filter?.[1]) {
                const nextRange = [filter[0], filter[1]];
                customDateRangeRef.current = nextRange;
                setCustomDateRange(nextRange);
                if (datePresetRef.current === "custom") {
                  syncTimeSearchParams("custom", nextRange);
                }
              }
            }}
            setDateOption={applyCustomDatePreset}
          />
        </>
      )}

      {/* ---- Dashboard title & description (inline editable) ---- */}
      <Box sx={{ px: 3, pt: 2 }}>
        <InlineEdit
          ref={titleEditRef}
          value={dashboard.name}
          onSave={handleNameSave}
          placeholder="Untitled Dashboard"
          readOnly={!canUpdate}
          typographyProps={{
            variant: "h4",
            sx: {
              fontSize: "22px",
              fontWeight: 600,
              color: "text.primary",
              lineHeight: 1.3,
              wordBreak: "break-word",
            },
          }}
        />
        <InlineEdit
          value={metricDashboardDescription(dashboard.description)}
          onSave={handleDescSave}
          placeholder="+ Add description..."
          multiline
          readOnly={!canUpdate}
          typographyProps={{
            variant: "body2",
            sx: {
              color: dashboard.description ? "text.secondary" : "text.disabled",
              mt: 0.5,
              fontSize: "11px",
              whiteSpace: "pre-wrap",
              wordBreak: "break-word",
            },
          }}
        />
      </Box>

      {/* ---- Widgets grid with drag-and-drop ---- */}
      <Box
        ref={gridContainerRef}
        sx={{ px: 3, pt: 2, pb: 4, flex: 1, overflow: "visible" }}
      >
        {!hasWidgets ? (
          <Box
            sx={{
              textAlign: "center",
              py: 6,
              maxWidth: 680,
              mx: "auto",
            }}
          >
            <Box sx={{ display: "flex", flexDirection: "column", gap: 0.5 }}>
              <Typography
                variant="m1"
                fontWeight="fontWeightSemiBold"
                color="text.primary"
              >
                No widgets yet
              </Typography>
              <Typography
                variant="s1"
                fontWeight="fontWeightRegular"
                color="text.secondary"
                sx={{ mb: 3 }}
              >
                Choose how you want to start building this dashboard.
              </Typography>
            </Box>
            <Box
              sx={{
                display: "flex",
                justifyContent: "center",
                gap: 2,
                flexWrap: "wrap",
              }}
            >
              <CustomTooltip
                show={isReadOnly}
                type=""
                title="You don't have permission to add widgets."
                size="small"
                arrow
              >
                <Box
                  data-testid="empty-dashboard-custom-chart-card"
                  role={isReadOnly ? undefined : "button"}
                  aria-label={isReadOnly ? undefined : "Add widget"}
                  tabIndex={isReadOnly ? undefined : 0}
                  onKeyDown={
                    isReadOnly
                      ? undefined
                      : (e) => {
                          if (e.key === "Enter" || e.key === " ") {
                            e.preventDefault();
                            navigate(
                              widgetEditorPath(dashboardId, "new", timeQuery),
                            );
                          }
                        }
                  }
                  onClick={
                    isReadOnly
                      ? undefined
                      : () =>
                          navigate(
                            widgetEditorPath(dashboardId, "new", timeQuery),
                          )
                  }
                  sx={{
                    flex: "1 1 250px",
                    maxWidth: 320,
                    cursor: isReadOnly ? "default" : "pointer",
                  }}
                >
                  <LandingPageCard
                    title="Add custom chart"
                    description="Build a widget from scratch with your own metrics, filters, and chart type."
                    image="/assets/prompt/write-prompt.svg"
                    showAction
                    availableFeature
                    disabled={isReadOnly}
                  />
                </Box>
              </CustomTooltip>
              <Box
                data-testid="empty-dashboard-template-card"
                sx={{
                  flex: "1 1 250px",
                  maxWidth: 320,
                  cursor: "default",
                }}
              >
                <LandingPageCard
                  title="Use a template"
                  description="Start from a pre-built dashboard layout tailored to common observability views."
                  image="/assets/prompt/generate-prompt.svg"
                  showAction
                  availableFeature={false}
                  disabled
                />
              </Box>
            </Box>
          </Box>
        ) : (
          <>
            <DndContext
              sensors={sensors}
              collisionDetection={closestCenter}
              onDragStart={handleDragStart}
              onDragEnd={handleDragEnd}
            >
              {rows.map((row, rowIdx) => {
                // Compute uniform row height (max of all widgets in this row)
                const rowHeight =
                  row.length > 1
                    ? Math.max(
                        ...row.map((w) =>
                          w.height && w.height > 50
                            ? w.height
                            : DEFAULT_WIDGET_HEIGHT,
                        ),
                      )
                    : undefined;

                return (
                  <React.Fragment key={rowIdx}>
                    {/* Horizontal drop zone between rows */}
                    <DropZone
                      id={`gap-row-${rowIdx}`}
                      direction="horizontal"
                      isDragging={!!activeWidget}
                    />

                    {/* Row wrapper with "+" button on left */}
                    <Box
                      sx={{
                        display: "flex",
                        alignItems: "stretch",
                        position: "relative",
                        ml: "-28px",
                        pl: "28px",
                        "&:hover .row-add-btn": { opacity: 1 },
                      }}
                    >
                      {/* Add-to-row button */}
                      {!activeWidget && row.length < 4 && !isReadOnly && (
                        <Tooltip title="Add widget to row" placement="left">
                          <span>
                            <IconButton
                              aria-label="Add widget to row"
                              className="row-add-btn"
                              size="small"
                              disabled={Boolean(
                                isAddingRow ||
                                  createWidget.isPending ||
                                  reorderWidgets.isPending,
                              )}
                              onClick={() => handleAddToRow(rowIdx)}
                              sx={{
                              position: "absolute",
                              left: 6,
                              top: "50%",
                              transform: "translateY(-50%)",
                              width: 22,
                              minWidth: 22,
                              padding: 0,
                              opacity: 0,
                              transition: "opacity 0.15s",
                              bgcolor: "background.paper",
                              border: "1px solid",
                              borderColor: "divider",
                              "&:hover": {
                                bgcolor: "action.hover",
                              },
                            }}
                          >
                              <Iconify icon="solar:add-linear" width={13} />
                            </IconButton>
                          </span>
                        </Tooltip>
                      )}

                      {/* Row of widgets with vertical drop zones */}
                      <Box
                        sx={{
                          display: "flex",
                          alignItems: "stretch",
                          width: "100%",
                        }}
                      >
                        {row.map((widget, widgetIdx) => (
                          <React.Fragment key={widget.id}>
                            {/* Vertical drop zone before this widget */}
                            <DropZone
                              id={`gap-r${rowIdx}-${widgetIdx}`}
                              isDragging={!!activeWidget}
                            />

                            <DraggableWidgetCard
                              widget={widget}
                              dashboardId={dashboardId}
                              navigate={navigate}
                              onMenuOpen={handleWidgetMenuOpen}
                              onCreateAlert={handleCreateWidgetAlert}
                              canCreateAlerts={canCreateAlerts}
                              globalDateRange={globalDateRange}
                              isDragActive={!!activeWidget}
                              rowHeight={rowHeight}
                              timeQuery={timeQuery}
                              isReadOnly={isReadOnly}
                              refreshRequestId={refreshRequestId}
                              onQuerySettled={handleWidgetQuerySettled}
                              onRestoreSavedWindow={restoreSavedWindow}
                            />

                            {/* Resize handle between adjacent widgets */}
                            {!activeWidget &&
                              widgetIdx < row.length - 1 &&
                              !isReadOnly && (
                                <ResizeHandle
                                  leftWidget={widget}
                                  rightWidget={row[widgetIdx + 1]}
                                  containerWidth={containerWidth}
                                  onResizeEnd={handleWidthResize}
                                />
                              )}
                          </React.Fragment>
                        ))}

                        {/* Vertical drop zone after last widget in row */}
                        <DropZone
                          id={`gap-r${rowIdx}-end`}
                          isDragging={!!activeWidget}
                        />
                      </Box>
                    </Box>

                    {/* Row-level height resize handle */}
                    {!activeWidget && !isReadOnly && (
                      <RowResizeHandle
                        row={row}
                        onRowResize={handleRowResize}
                      />
                    )}
                  </React.Fragment>
                );
              })}

              {/* Horizontal drop zone at the very end */}
              <DropZone
                id="gap-row-end"
                direction="horizontal"
                isDragging={!!activeWidget}
              />

              {/* Drag overlay — follows cursor */}
              <DragOverlay dropAnimation={null}>
                {activeWidget ? (
                  <DragOverlayCard widget={activeWidget} />
                ) : null}
              </DragOverlay>
            </DndContext>

            {/* Add widget button below grid */}
            {!isReadOnly && (
              <Box sx={{ display: "flex", justifyContent: "center", mt: 3 }}>
                <Button
                  variant="outlined"
                  startIcon={<Iconify icon="solar:add-linear" />}
                  onClick={() =>
                    navigate(widgetEditorPath(dashboardId, "new", timeQuery))
                  }
                  sx={{ borderStyle: "dashed" }}
                >
                  Add Widget
                </Button>
              </Box>
            )}
          </>
        )}
      </Box>

      {/* ---- Widget context menu ---- */}
      <Menu
        anchorEl={menuAnchor}
        open={Boolean(menuAnchor)}
        onClose={() => {
          if (!widthMenuAnchor) closeWidgetMenu();
        }}
        slotProps={{ paper: { sx: { minWidth: 200 } } }}
      >
        <MenuItem
          onClick={() => {
            if (menuWidget) {
              navigate(widgetEditPath(menuWidget, dashboardId, timeQuery));
            }
            closeWidgetMenu();
          }}
        >
          <ListItemIcon>
            <Iconify icon="solar:pen-linear" width={14} />
          </ListItemIcon>
          <ListItemText>Edit</ListItemText>
        </MenuItem>
        {canCreateAlerts && canCreateAlertFromWidget(menuWidget) && (
          <MenuItem
            onClick={() => {
              if (menuWidget) {
                handleCreateWidgetAlert(menuWidget);
              }
              closeWidgetMenu();
            }}
          >
            <ListItemIcon>
              <Iconify icon="solar:bell-bing-linear" width={14} />
            </ListItemIcon>
            <ListItemText>Create alert</ListItemText>
          </MenuItem>
        )}
        <MenuItem onClick={handleDuplicateWidget}>
          <ListItemIcon>
            <Iconify icon="solar:copy-linear" width={14} />
          </ListItemIcon>
          <ListItemText>Duplicate</ListItemText>
        </MenuItem>
        <MenuItem onClick={(e) => setWidthMenuAnchor(e.currentTarget)}>
          <ListItemIcon>
            <Iconify icon="solar:scaling-linear" width={14} />
          </ListItemIcon>
          <ListItemText>Resize Width</ListItemText>
          <Iconify
            icon="solar:alt-arrow-right-linear"
            width={14}
            sx={{ ml: 1 }}
          />
        </MenuItem>
        <Divider />
        <MenuItem onClick={handleDeleteWidget}>
          <ListItemIcon>
            <Iconify icon="solar:trash-bin-trash-linear" width={14} />
          </ListItemIcon>
          <ListItemText>Delete</ListItemText>
        </MenuItem>
      </Menu>

      {/* Width submenu */}
      <Menu
        anchorEl={widthMenuAnchor}
        open={Boolean(widthMenuAnchor)}
        onClose={closeWidgetMenu}
        anchorOrigin={{ vertical: "top", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
      >
        {WIDTH_OPTIONS.map((opt) => (
          <MenuItem
            key={opt.value}
            selected={menuWidget?.width === opt.value}
            onClick={() => handleWidthChange(opt.value)}
          >
            <ListItemIcon>
              <Iconify icon={opt.icon} width={14} />
            </ListItemIcon>
            <ListItemText>{opt.label}</ListItemText>
          </MenuItem>
        ))}
      </Menu>

      {/* ---- Dashboard more menu ---- */}
      <Menu
        anchorEl={dashMenuAnchor}
        open={Boolean(dashMenuAnchor)}
        onClose={() => setDashMenuAnchor(null)}
        slotProps={{ paper: { sx: { minWidth: 200 } } }}
      >
        <MenuItem
          onClick={() => {
            setDashMenuAnchor(null);
            window.scrollTo({ top: 0, behavior: "smooth" });
            setTimeout(() => titleEditRef.current?.startEdit(), 300);
          }}
        >
          <ListItemIcon>
            <Iconify icon="solar:pen-linear" width={14} />
          </ListItemIcon>
          <ListItemText>Rename</ListItemText>
        </MenuItem>
        <MenuItem
          onClick={() => {
            setDashMenuAnchor(null);
            navigate(widgetEditorPath(dashboardId, "new", timeQuery));
          }}
        >
          <ListItemIcon>
            <Iconify icon="solar:add-linear" width={14} />
          </ListItemIcon>
          <ListItemText>Add Widget</ListItemText>
        </MenuItem>
        <Divider />
        <MenuItem onClick={handleDeleteDashboard}>
          <ListItemIcon>
            <Iconify icon="solar:trash-bin-trash-linear" width={14} />
          </ListItemIcon>
          <ListItemText>Delete Dashboard</ListItemText>
        </MenuItem>
      </Menu>

      <ShareDialog
        open={shareDialogOpen}
        onClose={() => setShareDialogOpen(false)}
        resourceType="dashboard"
        resourceId={dashboardId}
      />

      <ConfirmDialog
        open={!!confirmDelete}
        onClose={() => setConfirmDelete(null)}
        title={
          confirmDeleteView?.type === "widget"
            ? "Delete Widget"
            : "Delete Dashboard"
        }
        content={
          confirmDeleteView?.type === "widget"
            ? `Are you sure you want to delete "${confirmDeleteView.target?.name}"? This action cannot be undone.`
            : `Are you sure you want to delete "${dashboard?.name}"? This action cannot be undone.`
        }
        action={
          <Button
            variant="contained"
            color="error"
            size="small"
            onClick={handleConfirmDelete}
            disabled={deleteWidget.isPending || deleteDashboard.isPending}
          >
            Delete
          </Button>
        }
      />
    </Box>
  );
}
