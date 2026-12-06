import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Stack,
  Button,
  TextField,
  Menu,
  MenuItem,
  ListItemIcon,
  ListItemText,
  Tooltip,
} from "@mui/material";

import Iconify from "src/components/iconify";
import { FilterPanel } from "src/components/filter-panel";
import {
  SCENARIOS_COPY,
  SCENARIO_TOOLBAR_COMPACT,
  scenarioToolbarButtonSx,
} from "./scenarios.constants";
import {
  groupingIcon,
  groupingLabel,
  orderGroupings,
} from "./scenarioGroupingUtils";
import DisplayPanel from "./DisplayPanel";

const SEARCH_OWN_ROW = "@container (max-width: 599px)";
const SINGLE_ROW_TOOLBAR = "@container (min-width: 720px)";

export default function ScenarioToolbar({
  query,
  onQueryChange,
  view,
  onViewChange,
  groupBy,
  onGroupByChange,
  groupings = [],
  filterFields,
  filters,
  onApplyFilters,
  filterCount,
  rowHeight = "Short",
  onRowHeightChange,
  actions,
  rightAction,
}) {
  const [filterAnchor, setFilterAnchor] = useState(null);
  const [groupAnchor, setGroupAnchor] = useState(null);
  const [displayAnchor, setDisplayAnchor] = useState(null);

  const orderedGroupings = orderGroupings(groupings);
  const activeGrouping =
    orderedGroupings.find((item) => item.value === groupBy) ||
    orderedGroupings[0];
  const activeGroupLabel = groupingLabel(activeGrouping);

  return (
    <>
      <Box sx={{ containerType: "inline-size" }}>
        <Stack
          role="toolbar"
          aria-label="Scenarios"
          direction="row"
          alignItems="center"
          columnGap={0.75}
          rowGap={1}
          flexWrap="wrap"
          sx={{
            pb: 1.5,
            [SINGLE_ROW_TOOLBAR]: { flexWrap: "nowrap" },
            [SCENARIO_TOOLBAR_COMPACT]: { columnGap: 0.5 },
          }}
        >
          <TextField
            size="small"
            value={query}
            onChange={(e) => onQueryChange(e.target.value)}
            placeholder={SCENARIOS_COPY.searchPlaceholder}
            InputProps={{
              startAdornment: (
                <Box
                  sx={{
                    pr: 0.75,
                    pl: 0.25,
                    display: "flex",
                    color: "text.subtitle",
                  }}
                >
                  <Iconify icon="solar:magnifer-linear" width={14} />
                </Box>
              ),
            }}
            sx={{
              flex: "1 1 110px",
              minWidth: 96,
              maxWidth: 220,
              [SEARCH_OWN_ROW]: {
                flexBasis: "100%",
                width: "100%",
                maxWidth: "none",
              },
            }}
          />

          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={(e) => setFilterAnchor(e.currentTarget)}
            startIcon={<Iconify icon="solar:filter-linear" width={14} />}
            endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={12} />}
            sx={{
              ...scenarioToolbarButtonSx,
              [SCENARIO_TOOLBAR_COMPACT]: { px: 0.75 },
            }}
          >
            {SCENARIOS_COPY.filterLabel}
            {filterCount > 0 && (
              <Box
                component="span"
                sx={{
                  ml: 0.5,
                  px: 0.5,
                  borderRadius: "4px",
                  bgcolor: "action.selected",
                  typography: "s3",
                  fontWeight: 600,
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {filterCount}
              </Box>
            )}
          </Button>

          {orderedGroupings.length > 0 && (
            <>
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                aria-label={`${SCENARIOS_COPY.groupByLabel} ${activeGroupLabel}`}
                aria-haspopup="menu"
                aria-expanded={Boolean(groupAnchor)}
                onClick={(e) => setGroupAnchor(e.currentTarget)}
                startIcon={
                  <Iconify
                    icon={groupingIcon(activeGrouping?.value)}
                    width={14}
                  />
                }
                endIcon={
                  <Iconify icon="solar:alt-arrow-down-linear" width={12} />
                }
                sx={{
                  ...scenarioToolbarButtonSx,
                  [SCENARIO_TOOLBAR_COMPACT]: { px: 0.75 },
                }}
              >
                <Box
                  component="span"
                  sx={{
                    color: "text.secondary",
                    [SCENARIO_TOOLBAR_COMPACT]: { display: "none" },
                  }}
                >
                  {SCENARIOS_COPY.groupByLabel}
                </Box>
                <Box
                  component="span"
                  sx={{
                    ml: 0.5,
                    color: "text.primary",
                    fontWeight: "fontWeightMedium",
                    [SCENARIO_TOOLBAR_COMPACT]: { ml: 0 },
                  }}
                >
                  {activeGroupLabel}
                </Box>
              </Button>
              <Menu
                open={Boolean(groupAnchor)}
                anchorEl={groupAnchor}
                onClose={() => setGroupAnchor(null)}
                transitionDuration={0}
                anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
                transformOrigin={{ vertical: "top", horizontal: "left" }}
                slotProps={{
                  paper: {
                    sx: {
                      mt: 0.5,
                      minWidth: 184,
                      maxHeight: 440,
                      bgcolor: (theme) =>
                        theme.palette.mode === "dark"
                          ? theme.palette.grey[900]
                          : theme.palette.common.white,
                      backgroundImage: "none",
                      backdropFilter: "none",
                      WebkitBackdropFilter: "none",
                      "& .MuiMenuItem-root": {
                        minHeight: 32,
                        typography: "s1",
                        gap: 0.5,
                      },
                      "& .MuiMenuItem-root .MuiListItemIcon-root": {
                        minWidth: 24,
                      },
                    },
                  },
                }}
              >
                {orderedGroupings.map((grouping) => {
                  const isSelected =
                    grouping.value === (activeGrouping?.value ?? "");
                  const label = groupingLabel(grouping);
                  return (
                    <MenuItem
                      key={grouping.value}
                      role="menuitemradio"
                      aria-checked={isSelected}
                      onClick={() => {
                        onGroupByChange?.(grouping.value);
                        setGroupAnchor(null);
                      }}
                      sx={
                        isSelected
                          ? {
                              bgcolor: "primary.lighter",
                              "&:hover": { bgcolor: "primary.lighter" },
                            }
                          : undefined
                      }
                    >
                      <ListItemIcon
                        sx={{
                          color: isSelected ? "primary.main" : "text.subtitle",
                        }}
                      >
                        <Iconify
                          icon={groupingIcon(grouping.value)}
                          width={14}
                        />
                      </ListItemIcon>
                      <ListItemText primary={label} />
                      {isSelected && (
                        <Iconify
                          icon="eva:checkmark-fill"
                          width={15}
                          sx={{ color: "primary.main", flexShrink: 0, ml: 1 }}
                        />
                      )}
                    </MenuItem>
                  );
                })}
              </Menu>
            </>
          )}

          {actions}

          <Tooltip arrow title={SCENARIOS_COPY.displayLabel}>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              aria-label={SCENARIOS_COPY.displayLabel}
              aria-haspopup="dialog"
              aria-expanded={Boolean(displayAnchor)}
              onClick={(e) => setDisplayAnchor(e.currentTarget)}
              sx={{
                ...scenarioToolbarButtonSx,
                minWidth: 28,
                px: 0,
                ...(displayAnchor
                  ? {
                      borderColor: "text.primary",
                      bgcolor: "action.selected",
                      color: "text.primary",
                    }
                  : { color: "text.secondary" }),
              }}
            >
              <Iconify icon="solar:tuning-2-linear" width={15} />
            </Button>
          </Tooltip>
          <DisplayPanel
            anchorEl={displayAnchor}
            onClose={() => setDisplayAnchor(null)}
            view={view}
            onViewChange={onViewChange}
            rowHeight={rowHeight}
            onRowHeightChange={onRowHeightChange}
          />

          {rightAction && (
            <Stack
              direction="row"
              alignItems="center"
              spacing={1}
              sx={{ ml: "auto" }}
            >
              {rightAction}
            </Stack>
          )}
        </Stack>
      </Box>

      <FilterPanel
        anchorEl={filterAnchor}
        open={Boolean(filterAnchor)}
        onClose={() => setFilterAnchor(null)}
        filterFields={filterFields}
        preserveTextOperators
        currentFilters={filters}
        onApply={onApplyFilters}
        placement="bottom-start"
        operatorKeys
        showAiFilter={false}
        width={560}
        compact
      />
    </>
  );
}

ScenarioToolbar.propTypes = {
  query: PropTypes.string.isRequired,
  onQueryChange: PropTypes.func.isRequired,
  view: PropTypes.string.isRequired,
  onViewChange: PropTypes.func.isRequired,
  groupBy: PropTypes.string,
  onGroupByChange: PropTypes.func,
  groupings: PropTypes.arrayOf(
    PropTypes.shape({ value: PropTypes.string, label: PropTypes.string }),
  ),
  filterFields: PropTypes.array,
  filters: PropTypes.object,
  onApplyFilters: PropTypes.func,
  filterCount: PropTypes.number,
  rowHeight: PropTypes.string,
  onRowHeightChange: PropTypes.func,
  actions: PropTypes.node,
  rightAction: PropTypes.node,
};
