import React, { useState } from "react";
import PropTypes from "prop-types";
import { useParams } from "react-router";
import {
  Box,
  ButtonBase,
  Checkbox,
  Divider,
  FormControlLabel,
  ListItemButton,
  ListItemText,
  MenuItem,
  Popover,
  Tab,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { SegmentedTabs } from "src/components/tabs/tabs";

const GROUP_OPTIONS = [
  { key: "trace", label: "Trace" },
  { key: "span", label: "Span" },
  { key: "users", label: "Users" },
  { key: "sessions", label: "Sessions" },
];

const ROW_HEIGHT_OPTIONS = ["Short", "Medium", "Large", "Extra Large"];

// Shown on "Share with project" when a view neither shares its view nor
// says why (setDefaultDisabledReason).
const NOT_IN_RELEASE = "Not available in this release";

const SectionHeader = ({ children }) => (
  <Typography
    variant="overline"
    sx={{
      fontSize: 11,
      fontWeight: 600,
      color: "text.disabled",
      letterSpacing: 0,
      px: 2,
      pt: 1.5,
      pb: 0.5,
      display: "block",
    }}
  >
    {children}
  </Typography>
);

SectionHeader.propTypes = { children: PropTypes.node };

// `icon` is intentionally ignored — the row-level icons were removed
// from the Display panel because they added visual noise without extra
// information. Kept in the prop signature so existing call sites don't
// need to change.
const PanelRow = ({ label, value, onClick, hasMenu = false }) => (
  <ListItemButton onClick={onClick} dense sx={{ px: 2, py: 0.5 }}>
    <ListItemText
      primary={label}
      primaryTypographyProps={{ variant: "body2", fontSize: 11 }}
    />
    {value && (
      <Typography variant="body2" sx={{ fontSize: 11, color: "text.disabled" }}>
        {value}
      </Typography>
    )}
    {hasMenu && (
      <Iconify
        icon="solar:alt-arrow-right-linear"
        width={14}
        color="text.disabled"
        sx={{ ml: 0.5 }}
      />
    )}
  </ListItemButton>
);

PanelRow.propTypes = {
  icon: PropTypes.string,
  label: PropTypes.string.isRequired,
  value: PropTypes.string,
  onClick: PropTypes.func,
  hasMenu: PropTypes.bool,
};

// `icon` is intentionally ignored — see PanelRow comment above.
// With `disabledReason` the box stays unchecked, takes no input and explains
// why on hover and on keyboard focus (aria-disabled keeps it focusable).
const PanelCheck = ({ label, checked, onChange, disabledReason }) => {
  const row = (
    <Box
      sx={{
        px: 2,
        py: 0.25,
        ...(disabledReason && { cursor: "not-allowed" }),
      }}
    >
      <FormControlLabel
        control={
          disabledReason ? (
            <Checkbox
              size="small"
              checked={false}
              disableRipple
              inputProps={{ "aria-disabled": true }}
              sx={{ p: 0.5, opacity: 0.5, cursor: "not-allowed" }}
            />
          ) : (
            <Checkbox
              size="small"
              checked={checked}
              onChange={onChange}
              sx={{ p: 0.5 }}
            />
          )
        }
        label={
          <Typography
            variant="body2"
            sx={{
              fontSize: 11,
              ...(disabledReason && { color: "text.disabled" }),
            }}
          >
            {label}
          </Typography>
        }
        sx={{ ml: 0, ...(disabledReason && { cursor: "not-allowed" }) }}
      />
    </Box>
  );

  if (!disabledReason) return row;
  return (
    <CustomTooltip
      show
      describeChild
      title={disabledReason}
      size="small"
      arrow
      placement="left"
    >
      {row}
    </CustomTooltip>
  );
};

PanelCheck.propTypes = {
  icon: PropTypes.string,
  label: PropTypes.string.isRequired,
  checked: PropTypes.bool,
  onChange: PropTypes.func,
  disabledReason: PropTypes.string,
};

// ---------------------------------------------------------------------------
// View mode tab button (Graph View / Agent Graph / Agent Path)
// ---------------------------------------------------------------------------
// Labels only: with an icon, "Agent Graph" doesn't fit a third of the 320px panel.
const VIEW_MODES = [
  { key: "graph", label: "Graph View" },
  { key: "agentGraph", label: "Agent Graph" },
  { key: "agentPath", label: "Agent Path" },
];

// ---------------------------------------------------------------------------
// DisplayPanel
// ---------------------------------------------------------------------------
const DisplayPanel = ({
  anchorEl,
  open,
  onClose,
  // Mode: "traces" (default) | "sessions" | "users"
  mode = "traces",
  // View mode
  viewMode,
  onViewModeChange,
  agentGraphEnabled = true,
  // Rows
  cellHeight,
  setCellHeight,
  // Columns
  columns,
  onColumnVisibilityChange,
  onAutoSize,
  autoSizeAllCols,
  onAddCustomColumn,
  // Metrics
  hasEvalFilter,
  onToggleEvalFilter,
  showEvalToggle,
  // Metrics
  showErrors,
  onToggleErrors,
  showNonAnnotated,
  onToggleNonAnnotated,
  // Group
  groupBy,
  onGroupByChange,
  hiddenGroupByOptions = [],
  // Graph
  onCompareToggle,
  isCompareActive,
  // Set when the view draws no graphs: the box stays listed but disabled.
  compareDisabledReason,
  onResetView,
  onSetDefaultView,
  // Set when the view cannot share its view (e.g. no project to share with):
  // "Share with project" stays listed but disabled, with this reason.
  setDefaultDisabledReason,
  // The action's label, for a caller whose action saves without sharing.
  setDefaultLabel = "Share with project",
  onSaveAsNewView,
  // Voice / Simulator
  isSimulator,
  excludeSimulationCalls,
  onToggleSimulationCalls,
}) => {
  const isTraces = mode === "traces";
  const isUsers = mode === "users";
  const isSessions = mode === "sessions";
  // Standalone users page: /dashboard/users (no observeId in params).
  // Users tab inside observe: /dashboard/observe/:observeId/users — keep
  // Group visible there so users can switch groupings.
  const { observeId } = useParams();
  const isStandaloneUsersPage = isUsers && !observeId;
  const hiddenCount = columns?.filter((c) => !c.isVisible)?.length || 0;
  // Dedupe by id so the count matches the dialog's checked-set size
  // (which is keyed by id). Without this, any duplicate custom-column
  // entry in state would show "N+1 added" relative to what the dialog
  // can manage. See TH-4139.
  const customColumnCount = new Set(
    (columns || [])
      .filter((c) => c.groupBy === "Custom Columns")
      .map((c) => c.id),
  ).size;
  const [groupAnchor, setGroupAnchor] = useState(null);
  const [rowHeightAnchor, setRowHeightAnchor] = useState(null);
  const activeGroup = GROUP_OPTIONS.find((o) => o.key === groupBy);

  return (
    <Popover
      open={open}
      anchorEl={anchorEl}
      onClose={onClose}
      anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
      transformOrigin={{ vertical: "top", horizontal: "right" }}
      slotProps={{
        paper: {
          sx: { width: 320, maxHeight: "calc(100vh - 120px)", mt: 0.5 },
        },
      }}
    >
      {/* View mode tabs — traces only */}
      {isTraces && (
        <>
          <Box sx={{ px: 1.5, pt: 1, pb: 0.5 }}>
            <SegmentedTabs
              value={viewMode}
              onChange={(_, key) => onViewModeChange?.(key)}
              sx={{
                width: "100%",
                "& .MuiTab-root": { flex: 1, whiteSpace: "nowrap" },
              }}
            >
              {VIEW_MODES.map((vm) => {
                const isDisabled =
                  vm.key !== "graph" && (isSimulator || !agentGraphEnabled);
                const tab = (
                  <Tab
                    key={vm.key}
                    value={vm.key}
                    label={vm.label}
                    disabled={isDisabled}
                  />
                );
                if (!isDisabled) return tab;
                // A disabled tab gets no pointer events, so the tooltip wraps it.
                return (
                  <CustomTooltip
                    key={vm.key}
                    show
                    size="small"
                    arrow
                    placement="top"
                    title={
                      isSimulator
                        ? "Not available for voice projects"
                        : "Select a project filter to use agent visualizations"
                    }
                  >
                    <Box sx={{ flex: 1, display: "flex" }}>{tab}</Box>
                  </CustomTooltip>
                );
              })}
            </SegmentedTabs>
          </Box>
          <Divider sx={{ my: 0.5 }} />
        </>
      )}

      {/* ROWS section */}
      <SectionHeader>ROWS</SectionHeader>
      <PanelRow
        icon="solar:branching-paths-up-linear"
        label="Row height"
        value={cellHeight || "Short"}
        hasMenu
        onClick={(e) => setRowHeightAnchor(e.currentTarget)}
      />
      <Popover
        open={Boolean(rowHeightAnchor)}
        anchorEl={rowHeightAnchor}
        onClose={() => setRowHeightAnchor(null)}
        anchorOrigin={{ vertical: "top", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        slotProps={{ paper: { sx: { minWidth: 200, ml: 0.5 } } }}
      >
        {ROW_HEIGHT_OPTIONS.map((opt) => {
          const isSelected = opt === (cellHeight || "Short");
          return (
            <MenuItem
              key={opt}
              selected={isSelected}
              onClick={() => {
                setRowHeightAnchor(null);
                setCellHeight?.(opt);
              }}
              sx={{
                py: 0.75,
                display: "flex",
                alignItems: "center",
                gap: 1,
              }}
            >
              {isSelected ? (
                <Iconify icon="solar:check-linear" width={13} />
              ) : (
                <Box sx={{ width: 14 }} />
              )}
              {opt}
            </MenuItem>
          );
        })}
      </Popover>

      <Divider sx={{ my: 0.5 }} />

      {/* COLUMNS section */}
      <SectionHeader>COLUMNS</SectionHeader>
      <PanelRow
        icon="solar:eye-linear"
        label="View columns"
        value={hiddenCount > 0 ? `${hiddenCount} hidden` : undefined}
        hasMenu
        onClick={(e) => {
          onColumnVisibilityChange?.(e);
        }}
      />
      <PanelRow
        icon="mdi:arrow-expand-horizontal"
        label={autoSizeAllCols ? "Reset columns" : "Autosize columns"}
        onClick={onAutoSize}
      />
      <PanelRow
        icon="solar:add-linear"
        label="Add custom columns"
        value={customColumnCount > 0 ? `${customColumnCount} added` : undefined}
        hasMenu
        onClick={onAddCustomColumn}
      />

      {/* METRICS — trace-specific checkboxes; hidden on users and sessions
       * (sessions view has no consumer for these filters). */}
      {!isUsers && !isSessions && (
        <>
          <Divider sx={{ my: 0.5 }} />

          <SectionHeader>METRICS</SectionHeader>
          {isSimulator && (
            <PanelCheck
              icon="solar:phone-linear"
              label="Show simulated calls"
              checked={!excludeSimulationCalls}
              onChange={onToggleSimulationCalls}
            />
          )}
          {showEvalToggle && (
            <PanelCheck
              icon="solar:check-circle-linear"
              label="Show traces with evals"
              checked={hasEvalFilter}
              onChange={onToggleEvalFilter}
            />
          )}
          <PanelCheck
            icon="solar:danger-circle-linear"
            label="Errors"
            checked={!!showErrors}
            onChange={onToggleErrors}
          />
          <PanelCheck
            icon="solar:chat-round-linear"
            label="Non annotated"
            checked={!!showNonAnnotated}
            onChange={onToggleNonAnnotated}
          />
        </>
      )}

      {/* GROUP — hidden only on the standalone users page; project users
       * can still switch to trace/span/sessions groupings. */}
      {!isStandaloneUsersPage && (
        <>
          <Divider sx={{ my: 0.5 }} />

          {/* GROUP section */}
          <SectionHeader>GROUP</SectionHeader>
          <PanelRow
            icon="solar:users-group-rounded-linear"
            label="Group traces by"
            value={activeGroup?.label}
            hasMenu
            onClick={(e) => setGroupAnchor(e.currentTarget)}
          />
          <Popover
            open={Boolean(groupAnchor)}
            anchorEl={groupAnchor}
            onClose={() => setGroupAnchor(null)}
            anchorOrigin={{ vertical: "top", horizontal: "right" }}
            transformOrigin={{ vertical: "top", horizontal: "left" }}
            slotProps={{ paper: { sx: { minWidth: 200, ml: 0.5 } } }}
          >
            {GROUP_OPTIONS.filter(
              (opt) => !hiddenGroupByOptions.includes(opt.key),
            ).map((opt) => {
              const isSelected = opt.key === groupBy;
              return (
                <MenuItem
                  key={opt.key}
                  selected={isSelected}
                  onClick={() => {
                    setGroupAnchor(null);
                    onGroupByChange?.(opt.key);
                  }}
                  sx={{
                    py: 0.75,
                    display: "flex",
                    alignItems: "center",
                    gap: 1,
                  }}
                >
                  {isSelected ? (
                    <Iconify icon="solar:check-linear" width={13} />
                  ) : (
                    <Box sx={{ width: 14 }} />
                  )}
                  {opt.label}
                </MenuItem>
              );
            })}
          </Popover>
        </>
      )}

      {/* GRAPH section — hidden only on the standalone users page, like
       * GROUP. Traces, sessions and project users draw a Compare graph with
       * its own date/filters; a view that draws no graphs passes
       * compareDisabledReason and the box stays visible but disabled. */}
      {!isStandaloneUsersPage && (
        <>
          <Divider sx={{ my: 0.5 }} />

          <SectionHeader>GRAPH</SectionHeader>
          <PanelCheck
            icon="solar:graph-up-linear"
            label="Compare graph"
            checked={isCompareActive}
            onChange={onCompareToggle}
            disabledReason={compareDisabledReason}
          />
        </>
      )}

      <Divider sx={{ my: 0.5 }} />

      {/* SETTINGS */}
      <SectionHeader>SETTINGS</SectionHeader>
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          px: 2,
          pt: 0.5,
          pb: 1,
        }}
      >
        <ButtonBase
          onClick={() => {
            onResetView?.();
            onClose();
          }}
          sx={{
            fontSize: 11,
            fontFamily: "'IBM Plex Sans', sans-serif",
            color: "text.primary",
            py: 0.5,
          }}
        >
          Reset view
        </ButtonBase>
        {onSaveAsNewView && (
          <ButtonBase
            onClick={() => {
              onSaveAsNewView();
              onClose();
            }}
            sx={{
              fontSize: 11,
              fontFamily: "'IBM Plex Sans', sans-serif",
              color: "text.link",
              py: 0.5,
            }}
          >
            Save as new view…
          </ButtonBase>
        )}
        {!onSaveAsNewView && onSetDefaultView && (
          <ButtonBase
            onClick={() => {
              onSetDefaultView?.();
              onClose();
            }}
            sx={{
              fontSize: 11,
              fontFamily: "'IBM Plex Sans', sans-serif",
              color: "text.link",
              py: 0.5,
            }}
          >
            {setDefaultLabel}
          </ButtonBase>
        )}
        {/* A view that cannot share its view (Traces or Sessions on a user's
            page, the standalone users page) is kept visible but disabled,
            with its reason and no click path. Traces shows it only with a
            reason: its other mounts without a handler offer no sharing. */}
        {!onSaveAsNewView &&
          !onSetDefaultView &&
          (!isTraces || setDefaultDisabledReason) && (
            <CustomTooltip
              show
              describeChild
              title={setDefaultDisabledReason || NOT_IN_RELEASE}
              size="small"
              arrow
              placement="top"
            >
              <ButtonBase
                aria-disabled
                disableRipple
                sx={{
                  fontSize: 11,
                  fontFamily: "'IBM Plex Sans', sans-serif",
                  color: "text.disabled",
                  py: 0.5,
                  cursor: "not-allowed",
                }}
              >
                {setDefaultLabel}
              </ButtonBase>
            </CustomTooltip>
          )}
      </Box>
    </Popover>
  );
};

DisplayPanel.propTypes = {
  anchorEl: PropTypes.any,
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  mode: PropTypes.oneOf(["traces", "sessions", "users"]),
  viewMode: PropTypes.string,
  onViewModeChange: PropTypes.func,
  agentGraphEnabled: PropTypes.bool,
  cellHeight: PropTypes.string,
  setCellHeight: PropTypes.func,
  columns: PropTypes.array,
  onColumnVisibilityChange: PropTypes.func,
  onAutoSize: PropTypes.func,
  autoSizeAllCols: PropTypes.bool,
  onAddCustomColumn: PropTypes.func,
  hasEvalFilter: PropTypes.bool,
  onToggleEvalFilter: PropTypes.func,
  showEvalToggle: PropTypes.bool,
  showErrors: PropTypes.bool,
  onToggleErrors: PropTypes.func,
  showNonAnnotated: PropTypes.bool,
  onToggleNonAnnotated: PropTypes.func,
  groupBy: PropTypes.string,
  onGroupByChange: PropTypes.func,
  hiddenGroupByOptions: PropTypes.arrayOf(PropTypes.string),
  onCompareToggle: PropTypes.func,
  isCompareActive: PropTypes.bool,
  compareDisabledReason: PropTypes.string,
  onResetView: PropTypes.func,
  onSetDefaultView: PropTypes.func,
  setDefaultDisabledReason: PropTypes.string,
  setDefaultLabel: PropTypes.string,
  onSaveAsNewView: PropTypes.func,
  isSimulator: PropTypes.bool,
  excludeSimulationCalls: PropTypes.bool,
  onToggleSimulationCalls: PropTypes.func,
};

export default React.memo(DisplayPanel);
