import React, { useEffect, useId, useMemo, useRef, useState } from "react";
import {
  Box,
  Button,
  Checkbox,
  Divider,
  IconButton,
  InputAdornment,
  Menu,
  MenuItem,
  OutlinedInput,
  Popover,
  Select,
  Stack,
  Tab,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import SelectionBar from "src/components/selection-bar";
import { FilterButton } from "src/components/filter";
import { SegmentedTabs } from "src/components/tabs/tabs";
import {
  MAX_PROJECT_FILTER_IDS,
  useUpdateErrorFeedIssue,
} from "src/api/errorFeed/error-feed";
import { useErrorFeedStore } from "../store";
import PropTypes from "prop-types";

const STATUS_OPTIONS = [
  { value: "", label: "All Statuses" },
  { value: "escalating", label: "Escalating" },
  { value: "reopened", label: "Reopened" },
  { value: "acknowledged", label: "Acknowledged" },
  { value: "for_review", label: "For review" },
  { value: "resolved", label: "Resolved" },
];

const SEVERITY_OPTIONS = [
  { value: "", label: "All Severities" },
  { value: "critical", label: "Critical" },
  { value: "high", label: "High" },
  { value: "medium", label: "Medium" },
  { value: "low", label: "Low" },
];

const SOURCE_OPTIONS = [
  { value: "", label: "All Sources" },
  { value: "scanner", label: "Scanner" },
  { value: "eval", label: "Eval" },
];

const TIME_RANGE_OPTIONS = [
  { value: "1", label: "Last 24 hours" },
  { value: "7", label: "Last 7 days" },
  { value: "14", label: "Last 14 days" },
  { value: "30", label: "Last 30 days" },
  { value: "90", label: "Last 90 days" },
  { value: "", label: "All time" },
];

export const FIX_LAYER_OPTIONS = [
  { value: "", label: "All Fix Layers" },
  { value: "Prompt", label: "Prompt" },
  { value: "Tools", label: "Tools" },
  { value: "Orchestration", label: "Orchestration" },
  { value: "Guardrails", label: "Guardrails" },
  { value: "Data", label: "Data" },
  { value: "Memory", label: "Memory" },
];

// Filter panel fields. Each maps to one store value (a single selection), so
// the panel rows and the store stay interchangeable.
const withoutAll = (options) => options.filter((opt) => opt.value !== "");

const buildFilterFields = () => [
  {
    id: "status",
    label: "Status",
    type: "enum",
    options: withoutAll(STATUS_OPTIONS),
    operators: ["equals"],
  },
  {
    id: "severity",
    label: "Severity",
    type: "enum",
    options: withoutAll(SEVERITY_OPTIONS),
    operators: ["equals"],
  },
  {
    id: "fix_layer",
    label: "Fix layer",
    type: "enum",
    options: withoutAll(FIX_LAYER_OPTIONS),
    operators: ["equals"],
  },
  {
    id: "source",
    label: "Source",
    type: "enum",
    options: withoutAll(SOURCE_OPTIONS),
    operators: ["equals"],
  },
];

// ── searchable multi-select project picker with checkboxes ─────────────────
function ProjectMultiSelect({ selectedValues, onChange, options }) {
  const [anchorEl, setAnchorEl] = useState(null);
  const [query, setQuery] = useState("");
  const [capHint, setCapHint] = useState(false);
  const listboxId = useId();
  const open = Boolean(anchorEl);

  const closePopover = () => {
    setAnchorEl(null);
    setQuery("");
    setCapHint(false);
  };

  const projectItems = useMemo(
    () => options.filter((opt) => opt.value !== ""),
    [options],
  );
  const filteredItems = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return projectItems;
    return projectItems.filter((opt) =>
      String(opt.label || "").toLowerCase().includes(q),
    );
  }, [projectItems, query]);

  const latestSelectedRef = useRef(selectedValues);
  useEffect(() => {
    latestSelectedRef.current = selectedValues;
  }, [selectedValues]);

  const allSelected = selectedValues.length === 0;
  const trimmedQuery = query.trim();
  const capMessage = `Narrow to ${MAX_PROJECT_FILTER_IDS} projects or fewer, or keep All Projects.`;

  const normalise = (next) => {
    if (projectItems.length === 0) return next;
    const picked = new Set(next);
    return projectItems.every((opt) => picked.has(opt.value)) ? [] : next;
  };
  const overCap = (normalised) => normalised.length > MAX_PROJECT_FILTER_IDS;

  const commitSelection = (next) => {
    const normalised = normalise(next);
    if (overCap(normalised)) {
      setCapHint(true);
      return false;
    }
    setCapHint(false);
    latestSelectedRef.current = normalised;
    onChange(normalised);
    return true;
  };

  const toggleProject = (val) => {
    const current = latestSelectedRef.current;
    const next = current.includes(val)
      ? current.filter((v) => v !== val)
      : [...current, val];
    return commitSelection(next);
  };

  const selectAllIds = filteredItems.map((opt) => opt.value);
  const selectAllOverCap = Boolean(trimmedQuery) && overCap(normalise(selectAllIds));
  const selectAllDisabled =
    (allSelected && !trimmedQuery) ||
    filteredItems.length === 0 ||
    selectAllOverCap;
  const hasDisabledRow =
    !allSelected &&
    filteredItems.some(
      (opt) =>
        !selectedValues.includes(opt.value) &&
        overCap(normalise([...selectedValues, opt.value])),
    );
  const showCapHint = capHint || hasDisabledRow;

  const buttonLabel = useMemo(() => {
    if (selectedValues.length === 0) return "All Projects";
    if (selectedValues.length === 1) {
      return (
        projectItems.find((p) => p.value === selectedValues[0])?.label ||
        "1 project"
      );
    }
    return `${selectedValues.length} projects`;
  }, [selectedValues, projectItems]);

  return (
    <>
      <Box
        component="button"
        type="button"
        role="combobox"
        aria-label={buttonLabel}
        onClick={(e) => setAnchorEl(e.currentTarget)}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={open ? listboxId : undefined}
        sx={{
          display: "inline-flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 1,
          height: 32,
          minWidth: 170,
          maxWidth: 230,
          px: 1.25,
          borderRadius: "6px",
          border: "1px solid",
          borderColor:
            selectedValues.length > 0 || open ? "primary.main" : "divider",
          bgcolor:
            selectedValues.length > 0 ? "action.selected" : "background.paper",
          color: "text.primary",
          fontSize: "12px",
          fontFamily: "inherit",
          cursor: "pointer",
          transition: "border-color 120ms, background-color 120ms",
          "&:hover": {
            borderColor:
              selectedValues.length > 0 ? "primary.main" : "text.secondary",
          },
        }}
      >
        <Typography
          component="span"
          noWrap
          sx={{
            fontSize: "12px",
            fontWeight: selectedValues.length > 0 ? 500 : 400,
            color: "text.primary",
          }}
        >
          {buttonLabel}
        </Typography>
        <Iconify
          icon="solar:alt-arrow-down-linear"
          width={13}
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
      </Box>

      <Popover
        open={open}
        anchorEl={anchorEl}
        onClose={closePopover}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        PaperProps={{
          elevation: 3,
          sx: {
            mt: 0.5,
            width: 276,
            borderRadius: "8px",
            border: "1px solid",
            borderColor: "divider",
            overflow: "hidden",
          },
        }}
      >
        {/* Search box */}
        <Box sx={{ p: 1, borderBottom: "1px solid", borderColor: "divider" }}>
          <OutlinedInput
            autoFocus
            fullWidth
            size="small"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Search projects..."
            startAdornment={
              <InputAdornment position="start">
                <Iconify
                  icon="solar:magnifier-linear"
                  width={13}
                  sx={{ color: "text.secondary" }}
                />
              </InputAdornment>
            }
            endAdornment={
              query ? (
                <InputAdornment position="end">
                  <IconButton
                    size="small"
                    aria-label="Clear project search"
                    onClick={() => setQuery("")}
                    edge="end"
                  >
                    <Iconify icon="solar:close-linear" width={12} />
                  </IconButton>
                </InputAdornment>
              ) : null
            }
            sx={{
              height: 30,
              fontSize: "12px",
              borderRadius: "6px",
              "& .MuiOutlinedInput-notchedOutline": { borderColor: "divider" },
            }}
            notched={false}
          />
        </Box>

        {/* Quick actions row */}
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          sx={{
            px: 1.25,
            py: 0.6,
            borderBottom: "1px solid",
            borderColor: "divider",
            bgcolor: "action.hover",
          }}
        >
          <Typography typography="s3" color="text.secondary">
            {allSelected
              ? `All ${projectItems.length} projects`
              : `${selectedValues.length} selected`}
          </Typography>
          <Stack direction="row" gap={0.75}>
            <Button
              size="small"
              variant="text"
              disabled={selectAllDisabled}
              title={selectAllOverCap ? capMessage : undefined}
              onClick={() => commitSelection(selectAllIds)}
              sx={{ minWidth: 0, px: 0.5, py: 0, color: "primary.main" }}
            >
              Select all
            </Button>
            {selectedValues.length > 0 && (
              <Button
                size="small"
                variant="text"
                onClick={() => commitSelection([])}
                sx={{ minWidth: 0, px: 0.5, py: 0, color: "text.secondary" }}
              >
                Clear
              </Button>
            )}
          </Stack>
        </Stack>

        {showCapHint && (
          <Typography
            typography="s3"
            color="text.secondary"
            sx={{
              px: 1.25,
              py: 0.5,
              borderBottom: "1px solid",
              borderColor: "divider",
            }}
          >
            {capMessage}
          </Typography>
        )}

        {/* Scrollable checkbox list */}
        <Box
          id={listboxId}
          role="listbox"
          aria-multiselectable="true"
          sx={{ maxHeight: 260, overflowY: "auto", py: 0.5 }}
        >
          {!trimmedQuery && (
            <MenuItem
              role="option"
              aria-selected={allSelected}
              dense
              onClick={() => {
                commitSelection([]);
                closePopover();
              }}
              sx={{ px: 1, py: 0.45, gap: 0.5 }}
            >
              <Checkbox
                size="small"
                checked={allSelected}
                sx={{ p: 0.35 }}
                tabIndex={-1}
                disableRipple
                inputProps={{ "aria-hidden": true, tabIndex: -1 }}
                onClick={(e) => {
                  e.stopPropagation();
                  commitSelection([]);
                  closePopover();
                }}
              />
              <Typography
                typography="s2"
                color="text.primary"
                noWrap
                sx={{ flex: 1, minWidth: 0 }}
              >
                All projects
              </Typography>
            </MenuItem>
          )}
          {filteredItems.length === 0 ? (
            <Typography
              typography="s3"
              color="text.secondary"
              sx={{ px: 1.5, py: 2, textAlign: "center" }}
            >
              No matching projects
            </Typography>
          ) : (
            filteredItems.map((opt) => {
              const checked = selectedValues.includes(opt.value);
              const rowDisabled =
                !allSelected &&
                !checked &&
                overCap(normalise([...selectedValues, opt.value]));
              return (
                <MenuItem
                  key={opt.value}
                  role="option"
                  aria-selected={checked}
                  disabled={rowDisabled}
                  dense
                  onClick={() => {
                    if (toggleProject(opt.value)) closePopover();
                  }}
                  sx={{ px: 1, py: 0.45, gap: 0.5 }}
                >
                  <Checkbox
                    size="small"
                    checked={checked}
                    disabled={rowDisabled}
                    sx={{ p: 0.35 }}
                    tabIndex={-1}
                    disableRipple
                    inputProps={{ "aria-hidden": true, tabIndex: -1 }}
                    onClick={(e) => {
                      e.stopPropagation();
                      toggleProject(opt.value);
                    }}
                  />
                  <Typography
                    typography="s2"
                    color="text.primary"
                    noWrap
                    sx={{ flex: 1, minWidth: 0 }}
                  >
                    {opt.label}
                  </Typography>
                </MenuItem>
              );
            })
          )}
        </Box>
      </Popover>
    </>
  );
}
ProjectMultiSelect.propTypes = {
  selectedValues: PropTypes.arrayOf(PropTypes.string).isRequired,
  onChange: PropTypes.func.isRequired,
  options: PropTypes.arrayOf(
    PropTypes.shape({ value: PropTypes.string, label: PropTypes.string }),
  ).isRequired,
};

// ── compact select ─────────────────────────────────────────────────────────
function CompactSelect({ value, onChange, options, minWidth = 130 }) {
  return (
    <Select
      value={value}
      onChange={(e) => onChange(e.target.value)}
      size="small"
      displayEmpty
      SelectDisplayProps={{
        style: {
          fontSize: "12px",
          lineHeight: "29px",
          padding: "0 28px 0 10px",
          minHeight: "unset",
        },
      }}
      sx={{
        height: 32,
        fontSize: "12px",
        minWidth,
        borderRadius: "6px",
        "& .MuiOutlinedInput-notchedOutline": { borderColor: "divider" },
        "&:hover .MuiOutlinedInput-notchedOutline": {
          borderColor: "text.disabled",
        },
        "&.Mui-focused .MuiOutlinedInput-notchedOutline": {
          borderColor: "primary.main",
          borderWidth: "1px",
        },
        "& .MuiSelect-select": {
          fontSize: "13px !important",
          padding: "0 28px 0 10px !important",
          lineHeight: "29px",
        },
        "& .MuiSelect-icon": { right: 6 },
      }}
      MenuProps={{
        PaperProps: {
          elevation: 3,
          sx: {
            borderRadius: 1,
            border: "1px solid",
            borderColor: "divider",
            mt: 0.5,
            "& .MuiMenuItem-root": {
              fontSize: "12px",
              minHeight: 32,
              py: 0.75,
            },
          },
        },
      }}
    >
      {options.map((opt) => (
        <MenuItem key={opt.value} value={opt.value}>
          {opt.label}
        </MenuItem>
      ))}
    </Select>
  );
}
CompactSelect.propTypes = {
  value: PropTypes.string,
  onChange: PropTypes.func,
  options: PropTypes.array,
  minWidth: PropTypes.number,
};

// ── bulk action menu ───────────────────────────────────────────────────────
function BulkActionMenu({ count, selected, onClear }) {
  const [anchorEl, setAnchorEl] = useState(null);
  const updateIssue = useUpdateErrorFeedIssue();

  const actions = [
    {
      label: "Mark as Resolved",
      icon: "solar:check-circle-bold",
      status: "resolved",
    },
    {
      label: "Mark as Acknowledged",
      icon: "solar:check-circle-linear",
      status: "acknowledged",
    },
    {
      label: "Mark as For Review",
      icon: "solar:eye-linear",
      status: "for_review",
    },
    {
      label: "Mark as Escalating",
      icon: "solar:graph-up-linear",
      status: "escalating",
    },
  ];

  const handleBulkStatus = (status) => {
    selected.forEach((clusterId) => {
      updateIssue.mutate({ clusterId, status });
    });
    setAnchorEl(null);
    onClear();
  };

  if (count === 0) return null;

  return (
    <>
      <SelectionBar
        count={count}
        noun="issue"
        onCancel={onClear}
        actions={[
          {
            label: "Bulk actions",
            node: (
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                endIcon={
                  <Iconify icon="solar:alt-arrow-down-linear" width={14} />
                }
                onClick={(e) => setAnchorEl(e.currentTarget)}
                sx={{
                  color: "text.secondary",
                  "&:hover": { color: "text.primary" },
                }}
              >
                Bulk actions
              </Button>
            ),
          },
        ]}
      />
      <Menu
        anchorEl={anchorEl}
        open={Boolean(anchorEl)}
        onClose={() => setAnchorEl(null)}
        PaperProps={{
          elevation: 3,
          sx: {
            borderRadius: 1,
            border: "1px solid",
            borderColor: "divider",
            minWidth: 180,
          },
        }}
      >
        {actions.map((a) => (
          <MenuItem
            key={a.status}
            onClick={() => handleBulkStatus(a.status)}
            sx={{ gap: 1 }}
          >
            <Iconify
              icon={a.icon}
              width={14}
              sx={{ color: "text.secondary" }}
            />
            {a.label}
          </MenuItem>
        ))}
      </Menu>
    </>
  );
}
BulkActionMenu.propTypes = {
  count: PropTypes.number,
  selected: PropTypes.array,
  onClear: PropTypes.func,
};

const DEFAULT_PROJECT_OPTIONS = [{ value: "", label: "All Projects" }];

// ── main filter bar ────────────────────────────────────────────────────────
// The project options come from the page (TH-8209): the view owns the single
// Observe catalog subscription so the picker and the empty-state decision
// never disagree about freshness.
export default function ErrorFeedFilters({
  selected = [],
  onClearSelection,
  projectOptions = DEFAULT_PROJECT_OPTIONS,
  stats = null,
  canTriage = true,
}) {
  const {
    searchQuery,
    setSearchQuery,
    selectedProject,
    setSelectedProject,

    selectedStatus,
    setSelectedStatus,
    selectedSeverity,
    setSelectedSeverity,
    selectedSource,
    setSelectedSource,
    selectedFixLayer,
    setSelectedFixLayer,
    timeRange,
    setTimeRange,
    filtersClearedCount,
  } = useErrorFeedStore();

  const [searchInput, setSearchInput] = useState(searchQuery);
  const searchTimerRef = useRef(null);

  // Sync when searchQuery changes externally or clearFilters() runs before
  // a pending debounced keystroke has been committed to the store.
  useEffect(() => {
    if (searchTimerRef.current) {
      clearTimeout(searchTimerRef.current);
      searchTimerRef.current = null;
    }
    setSearchInput(searchQuery);
  }, [searchQuery, filtersClearedCount]);

  useEffect(
    () => () => {
      if (searchTimerRef.current) {
        clearTimeout(searchTimerRef.current);
      }
    },
    [],
  );

  const handleSearchChange = (value) => {
    setSearchInput(value);
    if (searchTimerRef.current) {
      clearTimeout(searchTimerRef.current);
    }
    searchTimerRef.current = setTimeout(() => {
      searchTimerRef.current = null;
      setSearchQuery(value);
    }, 300);
  };

  const handleSearchClear = () => {
    if (searchTimerRef.current) {
      clearTimeout(searchTimerRef.current);
      searchTimerRef.current = null;
    }
    setSearchInput("");
    setSearchQuery("");
  };

  const selectedProjectIds = useMemo(
    () =>
      selectedProject
        ? String(selectedProject)
            .split(",")
            .map((s) => s.trim())
            .filter(Boolean)
        : [],
    [selectedProject],
  );
  const handleProjectsChange = (ids) => {
    setSelectedProject(ids.join(","));
  };

  const filterFields = useMemo(() => buildFilterFields(), []);
  const filterValue = useMemo(
    () =>
      [
        ["status", selectedStatus ? [selectedStatus] : []],
        ["severity", selectedSeverity ? [selectedSeverity] : []],
        ["fix_layer", selectedFixLayer ? [selectedFixLayer] : []],
        ["source", selectedSource ? [selectedSource] : []],
      ]
        .filter(([, vals]) => vals.length > 0)
        .map(([field, vals]) => ({
          field,
          fieldType: "categorical",
          operator: "equals",
          value: vals,
        })),
    [selectedStatus, selectedSeverity, selectedFixLayer, selectedSource],
  );
  const handleFilterChange = (rows) => {
    const valueOf = (field) =>
      (rows || []).find((row) => row.field === field)?.value?.[0] ?? "";
    setSelectedStatus(valueOf("status"));
    setSelectedSeverity(valueOf("severity"));
    setSelectedFixLayer(valueOf("fix_layer"));
    setSelectedSource(valueOf("source"));
  };

  const quickViews = useMemo(
    () => [
      { value: "", label: "All", count: stats?.total_errors ?? null },
      { value: "escalating", label: "Escalating", count: stats?.escalating ?? null },
      { value: "for_review", label: "For review", count: stats?.for_review ?? null },
      { value: "resolved", label: "Resolved", count: stats?.resolved ?? null },
    ],
    [stats],
  );
  const segmentedValue = quickViews.some((q) => q.value === (selectedStatus || ""))
    ? selectedStatus || ""
    : false;

  return (
    <Stack gap={1.25}>
      {/* Unified single toolbar: Search + Filters on left, native SegmentedTabs queue switch (or Bulk actions) on right */}
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        gap={1.5}
        flexWrap="wrap"
      >
        <Stack direction="row" alignItems="center" gap={1} flexWrap="wrap">
          {/* Search */}
          <OutlinedInput
            value={searchInput}
            onChange={(e) => handleSearchChange(e.target.value)}
            placeholder="Search errors"
            size="small"
            startAdornment={
              <InputAdornment position="start">
                <Iconify
                  icon="solar:magnifier-linear"
                  width={14}
                  sx={{ color: "text.secondary" }}
                />
              </InputAdornment>
            }
            endAdornment={
              searchInput ? (
                <InputAdornment position="end">
                  <IconButton
                    size="small"
                    onClick={handleSearchClear}
                    edge="end"
                  >
                    <Iconify icon="solar:close-linear" width={13} />
                  </IconButton>
                </InputAdornment>
              ) : null
            }
            sx={{
              height: 32,
              width: 240,
              fontSize: "12px",
              borderRadius: "6px",
              "& .MuiOutlinedInput-notchedOutline": { borderColor: "divider" },
            }}
            notched={false}
          />

          <Divider
            orientation="vertical"
            flexItem
            sx={{ mx: 0.25, height: 20, alignSelf: "center" }}
          />

          {/* Quick selects */}
          {projectOptions.length > 1 && (
            <ProjectMultiSelect
              selectedValues={selectedProjectIds}
              onChange={handleProjectsChange}
              options={projectOptions}
            />
          )}
          <CompactSelect
            value={timeRange}
            onChange={setTimeRange}
            options={TIME_RANGE_OPTIONS}
            minWidth={132}
          />
          <FilterButton
            fields={filterFields}
            value={filterValue}
            onChange={handleFilterChange}
          />
        </Stack>

        {/* Right: bulk actions when rows selected; otherwise native Future AGI SegmentedTabs queue switch */}
        <Stack direction="row" alignItems="center" gap={1}>
          {canTriage && selected.length > 0 ? (
            <BulkActionMenu
              count={selected.length}
              selected={selected}
              onClear={onClearSelection}
            />
          ) : (
            <SegmentedTabs
              value={segmentedValue}
              onChange={(_, val) => setSelectedStatus(val)}
            >
              {quickViews.map((item) => (
                <Tab
                  key={item.value || "all"}
                  value={item.value}
                  label={
                    <Stack direction="row" alignItems="center" gap={0.6}>
                      <span>{item.label}</span>
                      {item.count != null && (
                        <Typography
                          component="span"
                          typography="s3"
                          color={
                            item.value === "escalating" && item.count > 0
                              ? "status.danger.fg"
                              : "text.tertiary"
                          }
                          sx={{ fontVariantNumeric: "tabular-nums" }}
                        >
                          {item.count.toLocaleString()}
                        </Typography>
                      )}
                    </Stack>
                  }
                />
              ))}
            </SegmentedTabs>
          )}
        </Stack>
      </Stack>
    </Stack>
  );
}

ErrorFeedFilters.propTypes = {
  selected: PropTypes.array,
  onClearSelection: PropTypes.func,
  projectOptions: PropTypes.arrayOf(
    PropTypes.shape({ value: PropTypes.string, label: PropTypes.string }),
  ),
  stats: PropTypes.shape({
    total_errors: PropTypes.number,
    escalating: PropTypes.number,
    for_review: PropTypes.number,
    acknowledged: PropTypes.number,
    resolved: PropTypes.number,
  }),
  canTriage: PropTypes.bool,
};
