import React, {
  lazy,
  Suspense,
  useEffect,
  useId,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import {
  Badge,
  Box,
  Button,
  ButtonBase,
  Divider,
  ListItemIcon,
  ListSubheader,
  Menu,
  MenuItem,
  TextField,
  Tooltip,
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

// A menu entry that is a heading ({group}) or a rule ({divider}), not a
// choice.
const isChoice = (item) => !item.group && !item.divider;
const matches = (item, text) =>
  !text ||
  `${item.label} ${item.detail ?? ""}`
    .toLowerCase()
    .includes(text.trim().toLowerCase());

// The menu's entries with a search applied: headings and rules stay only
// above a choice that is still listed.
function shownEntries(options, text) {
  if (!text?.trim()) return options;
  const out = [];
  let heading = null;
  for (const item of options) {
    if (item.group) heading = item;
    else if (item.divider) heading = null;
    else if (matches(item, text)) {
      if (heading) out.push(heading);
      heading = null;
      out.push(item);
    }
  }
  return out;
}

/**
 * A toolbar select: "<label> <value> ▾" opening a menu of options. Each
 * option is {id, label} with an optional `detail` (a one-line subtitle),
 * `icon`, `count` (shown on the right) and `disabled`. `{group}` entries are
 * headings and `{divider: true}` entries rules. `caption` is a line above
 * the options saying what the control changes; `search` adds a box (its
 * placeholder) that filters the options by name.
 */
export function Choice({
  label,
  value,
  options,
  onSelect,
  icon,
  caption,
  search,
  title,
  onOpen,
  minWidth,
}) {
  const [anchor, setAnchor] = useState(null);
  const [text, setText] = useState("");
  // An option's detail line describes it; its name stays its label.
  const detailId = useId();
  const choices = options.filter(isChoice);
  const selected = choices.find((item) => item.id === value) ?? choices[0];
  const close = () => {
    setAnchor(null);
    setText("");
  };
  const entries = shownEntries(options, text);
  const button = (
    <ButtonBase
      sx={minWidth ? { ...style, minWidth } : style}
      aria-label={`${label}: ${selected?.label ?? ""}`}
      aria-haspopup="menu"
      aria-expanded={Boolean(anchor)}
      onClick={(event) => {
        setAnchor(event.currentTarget);
        onOpen?.();
      }}
    >
      {icon ? (
        <Iconify icon={icon} width={14} />
      ) : (
        <Box
          component="span"
          color="text.secondary"
          sx={{ whiteSpace: "nowrap" }}
        >
          {label}
        </Box>
      )}
      <Typography component="span" variant="s1" noWrap sx={{ fontWeight: 500 }}>
        {selected?.label}
      </Typography>
      <Iconify
        icon="solar:alt-arrow-down-linear"
        width={11}
        sx={{ color: "text.secondary", flexShrink: 0 }}
      />
    </ButtonBase>
  );
  return (
    <>
      {title ? (
        <Tooltip title={title} arrow describeChild>
          {button}
        </Tooltip>
      ) : (
        button
      )}
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={close}
        MenuListProps={{ "aria-label": label, autoFocusItem: !search }}
        slotProps={{ paper: { sx: { maxHeight: 480 } } }}
      >
        {[caption]
          .flat()
          .filter(Boolean)
          .map((line) => (
            <Typography
              key={line}
              variant="s3"
              color="text.secondary"
              component="div"
              sx={{ px: 2, pt: 0.5, pb: 0.5, maxWidth: 320 }}
            >
              {line}
            </Typography>
          ))}
        {search && (
          <Box sx={{ px: 1.5, pb: 1 }}>
            <TextField
              size="small"
              fullWidth
              autoFocus
              value={text}
              placeholder={search}
              inputProps={{ "aria-label": search }}
              onChange={(event) => setText(event.target.value)}
              // The menu reads letters as a jump to an item; the box keeps
              // them, and only Escape and the arrows leave it.
              onKeyDown={(event) => {
                if (
                  !["Escape", "ArrowDown", "ArrowUp", "Tab"].includes(event.key)
                )
                  event.stopPropagation();
              }}
            />
          </Box>
        )}
        {search && !entries.some(isChoice) && (
          <Typography
            variant="s1"
            color="text.secondary"
            component="div"
            sx={{ px: 2, py: 1 }}
          >
            {`Nothing matches “${text.trim()}”`}
          </Typography>
        )}
        {entries.map((o, index) => {
          if (o.divider) return <Divider key={`divider-${index}`} />;
          if (o.group)
            return (
              <ListSubheader
                key={`group-${o.group}`}
                disableSticky
                sx={{
                  typography: "s3",
                  color: "text.secondary",
                  lineHeight: "25px",
                  bgcolor: "transparent",
                }}
              >
                {o.group}
              </ListSubheader>
            );
          return (
            <MenuItem
              key={o.id}
              selected={o.id === selected?.id}
              disabled={o.disabled}
              title={o.hint ?? o.description}
              aria-describedby={
                o.detail ? `${detailId}-detail-${index}` : undefined
              }
              onClick={() => {
                close();
                onSelect(o.id);
              }}
            >
              {o.icon && (
                <ListItemIcon>
                  <Iconify icon={o.icon} width={14} />
                </ListItemIcon>
              )}
              <Box
                sx={{
                  maxWidth: 280,
                  whiteSpace: "normal",
                  overflowWrap: "anywhere",
                }}
              >
                {o.label}
                {o.detail && (
                  <Typography
                    id={`${detailId}-detail-${index}`}
                    aria-hidden="true"
                    variant="s3"
                    color="text.secondary"
                    component="div"
                  >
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
          );
        })}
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
  // Lines above the options saying what the control changes and what it
  // leaves alone.
  caption: PropTypes.oneOfType([
    PropTypes.string,
    PropTypes.arrayOf(PropTypes.string),
  ]),
  // The search box's placeholder; no box without it.
  search: PropTypes.string,
  // The button's tooltip.
  title: PropTypes.string,
  // Called as the menu opens (a list read only once it is wanted).
  onOpen: PropTypes.func,
  // The least width the button takes (the hub's date pill keeps one).
  minWidth: PropTypes.number,
};

// The hub's Ask AI example asks for what the project counts.
// eslint-disable-next-line react-refresh/only-export-components
export const hubAiPlaceholder = (many = "sessions") =>
  `Ask AI — e.g. 'show ${many} with errors'`;

// The panel's fields for a project: a voice project's calls (Call ID, call
// Status, Duration) on top of its trace catalog, else the unit's own.
// eslint-disable-next-line react-refresh/only-export-components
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
  // Once opened, the panel stays mounted and is closed through `open`, so
  // closing it (Esc, a click away) applies an edit still waiting for its
  // debounce instead of dropping it with the panel.
  const [opened, setOpened] = useState(false);
  const lastAnchor = useRef(null);
  if (anchor) lastAnchor.current = anchor;
  useEffect(() => {
    if (anchor) setOpened(true);
  }, [anchor]);
  const applied = rows.length;
  const icon = <Iconify icon="solar:filter-linear" width={14} />;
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
      {(anchor || opened) && (
        <Suspense fallback={null}>
          <TraceFilterPanel
            {...hubFilterConfig(unit, voice)}
            aiPlaceholder={hubAiPlaceholder(units?.many)}
            anchorEl={anchor ?? lastAnchor.current}
            open={Boolean(anchor)}
            projectId={projectId}
            currentFilters={rows}
            onClose={() => setAnchor(null)}
            onApply={(next) => onApply(next ?? [])}
            matchCount={matchCount}
            modeMemoryKey="insights-hub"
            valueListWords
            designedPicker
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

// A thumbs annotation's stored values, as its value picker names them.
const THUMBS_LABELS = { thumbs_up: "Thumbs Up", thumbs_down: "Thumbs Down" };

/**
 * The chips' value names (`{[column]: {[value]: label}}`): a thumbs
 * annotation reads "Helpful = Thumbs Up", as its picker lists the value,
 * not the stored "thumbs_up". Other values read as they are.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function annotationValueLabels(filters) {
  const labels = {};
  (filters ?? []).forEach((filter) => {
    const config = filter?.filter_config;
    if (!filter?.column_id || config?.col_type !== "ANNOTATION") return;
    const values = [config.filter_value].flat();
    if (values.some((value) => THUMBS_LABELS[value]))
      labels[filter.column_id] = THUMBS_LABELS;
  });
  return labels;
}

/**
 * The applied filters as chips, in a bordered box under the toolbar: each
 * with its tooltip and ×, a click to edit it in the panel (anchored to the
 * chip), "+" to add one and Clear. The hub keeps no Save: its filters stay
 * in this tab.
 */
export function ScopeChips({ rows, filters, onApply, onAnchor }) {
  if (!filters?.length) return null;
  const fieldLabelMap = annotationValueLabels(filters);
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
        fieldLabelMap={fieldLabelMap}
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
