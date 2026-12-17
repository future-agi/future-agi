import React, { lazy, Suspense, useId, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  ButtonBase,
  Divider,
  ListItemIcon,
  ListSubheader,
  Menu,
  MenuItem,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { filterConfigFor } from "src/sections/projects/observeFilterConfig";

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
      sx={style}
      aria-label={`${label}: ${selected?.label ?? ""}`}
      aria-haspopup="menu"
      aria-expanded={Boolean(anchor)}
      onClick={(event) => {
        setAnchor(event.currentTarget);
        onOpen?.();
      }}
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
      <Typography component="span" variant="s1" noWrap sx={{ fontWeight: 500 }}>
        {selected?.label}
      </Typography>
      <Iconify
        icon="solar:alt-arrow-down-linear"
        width={12}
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
                  lineHeight: "28px",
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
                  <Iconify icon={o.icon} width={16} />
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
};

export function ScopeFilter({ projectId, rows, onApply, unit = "sessions" }) {
  const [anchor, setAnchor] = useState(null);
  return (
    <Stack direction="row" alignItems="center" gap={0.5}>
      <ButtonBase
        sx={style}
        onClick={(event) => setAnchor(event.currentTarget)}
        aria-expanded={Boolean(anchor)}
      >
        <Iconify icon="solar:filter-linear" width={16} /> Filter
        {rows.length ? ` · ${rows.length}` : ""}
      </ButtonBase>
      {rows.length > 0 && (
        <ButtonBase
          aria-label="Clear filters"
          onClick={() => onApply([])}
          sx={{ p: 0.5 }}
        >
          <Iconify icon="solar:close-linear" width={14} />
        </ButtonBase>
      )}
      {anchor && (
        <Suspense fallback={null}>
          <TraceFilterPanel
            {...filterConfigFor(unit)}
            anchorEl={anchor}
            open
            projectId={projectId}
            currentFilters={rows}
            onClose={() => setAnchor(null)}
            onApply={(next) => onApply(next ?? [])}
          />
        </Suspense>
      )}
    </Stack>
  );
}
ScopeFilter.propTypes = {
  unit: PropTypes.string,
  projectId: PropTypes.string.isRequired,
  rows: PropTypes.array.isRequired,
  onApply: PropTypes.func.isRequired,
};
