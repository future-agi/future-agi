import React, { lazy, Suspense, useState } from "react";
import PropTypes from "prop-types";
import {
  Badge,
  Box,
  Button,
  ButtonBase,
  Menu,
  MenuItem,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import EmptyState from "src/components/empty-state";
import FilterChips from "src/sections/projects/LLMTracing/FilterChips";
import {
  VOICE_FILTER_CONFIG,
  filterConfigFor,
} from "src/sections/projects/observeFilterConfig";

const TraceFilterPanel = lazy(
  () => import("src/sections/projects/LLMTracing/TraceFilterPanel"),
);
const style = {
  border: "1px solid",
  borderColor: "divider",
  borderRadius: "6px",
  minHeight: 28,
  gap: 0.75,
  px: 1,
  maxWidth: "100%",
  typography: "s1",
  "&:hover": { bgcolor: "action.hover" },
  "&.Mui-focusVisible": { outline: "2px solid", outlineColor: "border.focus" },
};

export function Choice({ label, value, options, onSelect, icon }) {
  const [anchor, setAnchor] = useState(null);
  const selected = options.find((item) => item.id === value) ?? options[0];
  return (
    <>
      <ButtonBase
        sx={style}
        aria-label={`${label}: ${selected.label}`}
        aria-haspopup="menu"
        aria-expanded={Boolean(anchor)}
        onClick={(event) => setAnchor(event.currentTarget)}
      >
        {icon ? (
          <Iconify icon={icon} width={15} />
        ) : (
          <Box
            component="span"
            color="text.secondary"
            sx={{ whiteSpace: "nowrap" }}
          >
            {label}
          </Box>
        )}
        <Typography
          component="span"
          variant="s1"
          noWrap
          sx={{ fontWeight: 500 }}
        >
          {selected.label}
        </Typography>
        <Iconify
          icon="solar:alt-arrow-down-linear"
          width={12}
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
      </ButtonBase>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        MenuListProps={{ "aria-label": label }}
      >
        {options.map((o) => (
          <MenuItem
            key={o.id}
            selected={o.id === selected.id}
            disabled={o.disabled}
            title={o.hint ?? o.description}
            onClick={() => {
              setAnchor(null);
              onSelect(o.id);
            }}
          >
            <Box
              sx={{
                maxWidth: 280,
                whiteSpace: "normal",
                overflowWrap: "anywhere",
              }}
            >
              {o.label}
              {o.detail && (
                <Typography variant="s3" color="text.secondary" component="div">
                  {o.detail}
                </Typography>
              )}
            </Box>
            {o.count != null && (
              <Box
                sx={{
                  ml: "auto",
                  pl: 3,
                  color: "text.secondary",
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {o.count}
              </Box>
            )}
          </MenuItem>
        ))}
      </Menu>
    </>
  );
}
Choice.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string,
  options: PropTypes.array.isRequired,
  onSelect: PropTypes.func.isRequired,
  icon: PropTypes.string,
};

// The hub's Ask AI example asks for what the project counts.
export const hubAiPlaceholder = (many = "sessions") =>
  `Ask AI — e.g. 'show ${many} with errors'`;

// The panel's fields for a project: a voice project's calls (Call ID, call
// Status, Duration) on top of its trace catalog, else the unit's own.
export function hubFilterConfig(unit, voice = false) {
  if (!voice) return filterConfigFor(unit);
  return { ...filterConfigFor("traces"), ...VOICE_FILTER_CONFIG };
}

/**
 * The Topics Filter pill and its panel. The pill shows a red dot while any
 * filter is applied and the open-state fill while the panel shows. The
 * panel opens at the pill, or (with `anchor` and `onAnchor`, which the
 * applied-filter chips share) at a chip or the chips' "+".
 */
export function ScopeFilter({
  projectId,
  rows,
  onApply,
  unit = "sessions",
  units,
  voice = false,
  anchor: sharedAnchor,
  onAnchor,
  matchCount,
}) {
  const [ownAnchor, setOwnAnchor] = useState(null);
  const shared = typeof onAnchor === "function";
  const anchor = shared ? sharedAnchor ?? null : ownAnchor;
  const setAnchor = shared ? onAnchor : setOwnAnchor;
  const applied = rows.length;
  const icon = <Iconify icon="solar:filter-linear" width={16} />;
  return (
    <>
      <ButtonBase
        sx={{ ...style, ...(anchor && { bgcolor: "action.hover" }) }}
        onClick={(event) => setAnchor(event.currentTarget)}
        aria-label={applied ? `Filter · ${applied} applied` : "Filter"}
        aria-haspopup="dialog"
        aria-expanded={Boolean(anchor)}
      >
        {applied ? (
          <Badge
            variant="dot"
            color="error"
            overlap="circular"
            data-testid="filter-dot"
          >
            {icon}
          </Badge>
        ) : (
          icon
        )}
        Filter
      </ButtonBase>
      {anchor && (
        <Suspense fallback={null}>
          <TraceFilterPanel
            {...hubFilterConfig(unit, voice)}
            aiPlaceholder={hubAiPlaceholder(units?.many)}
            anchorEl={anchor}
            open
            projectId={projectId}
            currentFilters={rows}
            onClose={() => setAnchor(null)}
            onApply={(next) => onApply(next ?? [])}
            matchCount={matchCount}
            modeMemoryKey="insights-hub"
            valueListWords
          />
        </Suspense>
      )}
    </>
  );
}
ScopeFilter.propTypes = {
  unit: PropTypes.string,
  /** What the project counts: {one, many}. */
  units: PropTypes.object,
  /** A voice project: its calls' own fields lead the panel. */
  voice: PropTypes.bool,
  projectId: PropTypes.string.isRequired,
  rows: PropTypes.array.isRequired,
  onApply: PropTypes.func.isRequired,
  /** Where the panel shows, shared with the chips; null while closed. */
  anchor: PropTypes.object,
  onAnchor: PropTypes.func,
  /** The live match count the panel's footer shows. */
  matchCount: PropTypes.object,
};

/**
 * The applied filters as chips, in a bordered box under the toolbar: each
 * with its tooltip and ×, a click to edit it in the panel (anchored to the
 * chip), "+" to add one and Clear. The hub keeps no Save: its filters stay
 * in this tab.
 */
export function ScopeChips({ rows, filters, onApply, onAnchor }) {
  if (!filters?.length) return null;
  return (
    <Box
      data-testid="topics-filter-chips"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "6px",
        overflow: "hidden",
        "& > div": { borderBottom: 0, px: 1 },
      }}
    >
      <FilterChips
        extraFilters={filters}
        onRemoveFilter={(index) => {
          // Chips are keyed by index: a removal closes a chip's panel.
          onAnchor(null);
          onApply(rows.filter((_, i) => i !== index));
        }}
        onClearAll={() => {
          onAnchor(null);
          onApply([]);
        }}
        onAddFilter={(anchorEl) => onAnchor(anchorEl)}
        onChipClick={(_index, anchorEl) => onAnchor(anchorEl)}
      />
    </Box>
  );
}
/**
 * Filters that leave nothing: a card with a filter icon and "No matching
 * sessions" (the filters in words on hover), Edit filters (opens the panel
 * at the button) and Clear filters.
 */
export function NoMatches({ many = "sessions", note, onEdit, onClear }) {
  return (
    <Box
      role="status"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        bgcolor: "background.paper",
      }}
    >
      <EmptyState
        variant="no-results"
        icon="solar:filter-linear"
        title={
          <Box component="span" title={note || undefined}>
            {`No matching ${many}`}
          </Box>
        }
        action={
          <Button
            size="small"
            variant="outlined"
            onClick={(event) => onEdit(event.currentTarget)}
          >
            Edit filters
          </Button>
        }
        secondaryAction={
          <Button size="small" onClick={onClear}>
            Clear filters
          </Button>
        }
      />
    </Box>
  );
}
NoMatches.propTypes = {
  /** What the project counts, plural. */
  many: PropTypes.string,
  /** The filters in words. */
  note: PropTypes.string,
  /** Opens the filter panel at the element given. */
  onEdit: PropTypes.func.isRequired,
  onClear: PropTypes.func.isRequired,
};

ScopeChips.propTypes = {
  /** The panel rows, in the same order as `filters`. */
  rows: PropTypes.array.isRequired,
  /** The applied filters as the API reads them (with display names). */
  filters: PropTypes.array,
  onApply: PropTypes.func.isRequired,
  onAnchor: PropTypes.func.isRequired,
};
