import React, { useEffect, useId, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Divider,
  IconButton,
  InputAdornment,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Tooltip,
  Typography,
} from "@mui/material";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import Iconify from "src/components/iconify";
import { TOPIC_SORTS } from "./topicsSort";

// The Topics overview's tools, right of the lens switch: sort, find a topic
// and the ⋯ menu. Icon-only, so each one's name is its tooltip.

const FIND_LABEL = "Find a topic by name";

const MENU_ORIGIN = {
  anchorOrigin: { vertical: "bottom", horizontal: "right" },
  transformOrigin: { vertical: "top", horizontal: "right" },
};

/**
 * The sort in use is the button's name; the outcome orders need outcomes.
 * `locked` is a view that keeps its own order: the button is greyed and its
 * tooltip says which order and why.
 */
export function SortButton({
  sort,
  measured,
  onSort,
  options = TOPIC_SORTS,
  locked,
}) {
  const [anchor, setAnchor] = useState(null);
  // An order's line describes it; its name stays its label.
  const detailId = useId();
  const label = `Sort: ${locked?.label ?? sort.label}`;
  return (
    <>
      <Tooltip title={locked?.tip ?? label} arrow>
        {/* A disabled button gets no hover, so the tooltip sits on a span. */}
        <span>
          <IconButton
            size="small"
            aria-label={label}
            aria-haspopup="menu"
            aria-expanded={Boolean(anchor)}
            disabled={Boolean(locked)}
            onClick={(event) => setAnchor(event.currentTarget)}
          >
            <Iconify icon="solar:sort-vertical-linear" width={16} />
          </IconButton>
        </span>
      </Tooltip>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        {...MENU_ORIGIN}
      >
        {options.map((option) => (
          <MenuItem
            key={option.id}
            selected={option.id === sort.id}
            disabled={option.disabled || (option.needsOutcomes && !measured)}
            aria-describedby={
              option.detail ? `${detailId}-${option.id}` : undefined
            }
            onClick={() => {
              setAnchor(null);
              onSort(option.id);
            }}
          >
            <ListItemText
              primary={option.label}
              secondary={option.detail}
              primaryTypographyProps={{ variant: "s1" }}
              secondaryTypographyProps={{
                variant: "s3",
                id: `${detailId}-${option.id}`,
                "aria-hidden": true,
              }}
            />
          </MenuItem>
        ))}
      </Menu>
    </>
  );
}

SortButton.propTypes = {
  options: PropTypes.array,
  sort: PropTypes.object.isRequired,
  measured: PropTypes.bool,
  onSort: PropTypes.func.isRequired,
  // {label, tip}: the order a view keeps, with the button greyed.
  locked: PropTypes.shape({ label: PropTypes.string, tip: PropTypes.string }),
};

/**
 * A magnifier that opens "Find a topic by name". Rows filter as you type;
 * Escape or × clears the search and closes the box.
 */
export function FindTopic({ open, query, onOpen, onQuery, onClear }) {
  const magnifier = useRef(null);
  const wasOpen = useRef(open);
  // Only a click on the magnifier moves focus into the box; a box that
  // reopens with its text, as the tools come back, leaves focus where it is.
  const [focusBox, setFocusBox] = useState(false);
  useEffect(() => {
    // Closing the box hands focus back to the magnifier.
    if (wasOpen.current && !open) {
      setFocusBox(false);
      magnifier.current?.focus();
    }
    wasOpen.current = open;
  }, [open]);

  if (!open) {
    return (
      <Tooltip title={FIND_LABEL} arrow>
        <IconButton
          ref={magnifier}
          size="small"
          aria-label={FIND_LABEL}
          onClick={() => {
            setFocusBox(true);
            onOpen();
          }}
        >
          <Iconify icon="solar:magnifer-linear" width={16} />
        </IconButton>
      </Tooltip>
    );
  }
  return (
    <FormSearchField
      autoFocus={focusBox}
      searchQuery={query}
      placeholder={FIND_LABEL}
      onChange={(event) => onQuery(event.target.value)}
      onKeyDown={(event) => {
        if (event.key === "Escape") onClear();
      }}
      inputProps={{ "aria-label": FIND_LABEL }}
      InputProps={{
        endAdornment: (
          <InputAdornment position="end">
            <IconButton
              size="small"
              aria-label="Clear search"
              onClick={onClear}
            >
              <Iconify icon="solar:close-linear" width={13} />
            </IconButton>
          </InputAdornment>
        ),
      }}
      // As tall as the toolbar's 28px controls, so the row keeps its height
      // and the page does not move as the box opens.
      sx={{
        width: 220,
        "& .MuiInputBase-root": { height: 28, minHeight: 28 },
        "& .MuiInputBase-input": { py: 0 },
      }}
    />
  );
}

FindTopic.propTypes = {
  open: PropTypes.bool,
  query: PropTypes.string,
  onOpen: PropTypes.func.isRequired,
  onQuery: PropTypes.func.isRequired,
  onClear: PropTypes.func.isRequired,
};

/**
 * The ⋯ menu. With no `items` it holds Export CSV only, calling `onExport`.
 * `items` replaces that list: each has a label, a 16px icon, an optional
 * count shown on the right, and an optional divider above it. A disabled
 * item stays in the list, greyed out.
 */
export function MoreMenu({ onExport, items }) {
  const [anchor, setAnchor] = useState(null);
  // An item's line describes it; its name stays its label.
  const detailId = useId();
  const entries = items ?? [
    {
      id: "export",
      label: "Export CSV",
      icon: "solar:download-linear",
      onClick: onExport,
    },
  ];
  // A flat list: the menu does not accept fragments as children.
  const children = [];
  entries.forEach((item, index) => {
    if (item.divider && index > 0)
      children.push(<Divider key={`${item.id}-divider`} />);
    children.push(
      <MenuItem
        key={item.id}
        // The item is named by its label; the line under it describes it.
        aria-label={item.detail ? item.label : undefined}
        disabled={item.disabled || !item.onClick}
        aria-describedby={
          item.detail ? `${detailId}-detail-${index}` : undefined
        }
        onClick={() => {
          setAnchor(null);
          item.onClick();
        }}
      >
        <ListItemIcon>
          <Iconify icon={item.icon} width={14} />
        </ListItemIcon>
        <ListItemText
          primary={item.label}
          secondary={item.detail}
          secondaryTypographyProps={{
            variant: "s3",
            id: `${detailId}-detail-${index}`,
            "aria-hidden": true,
          }}
        />
        {item.count != null && (
          <Typography
            variant="s1"
            color="text.secondary"
            sx={{ ml: 3, fontVariantNumeric: "tabular-nums" }}
          >
            {item.count}
          </Typography>
        )}
      </MenuItem>,
    );
  });
  return (
    <>
      <Tooltip title="More" arrow>
        <IconButton
          size="small"
          aria-label="More topic actions"
          aria-haspopup="menu"
          aria-expanded={Boolean(anchor)}
          onClick={(event) => setAnchor(event.currentTarget)}
        >
          <Iconify icon="solar:menu-dots-bold" width={16} />
        </IconButton>
      </Tooltip>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        {...MENU_ORIGIN}
      >
        {children}
      </Menu>
    </>
  );
}

MoreMenu.propTypes = {
  onExport: PropTypes.func,
  items: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string.isRequired,
      label: PropTypes.string.isRequired,
      icon: PropTypes.string.isRequired,
      onClick: PropTypes.func,
      disabled: PropTypes.bool,
      count: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
      // A line under the label saying what the item does or opens.
      detail: PropTypes.string,
      divider: PropTypes.bool,
    }),
  ),
};
