import React, { useEffect, useId, useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Tooltip,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { PROPERTY_CATALOG_SEARCH_PAGE_SIZE } from "src/config/runtime_limits";
import { usePropertyCatalog } from "src/hooks/useDashboards";
import { isAccessRefusal, segmentWord, splitOptions } from "./whyApi";

// "Split by: Auto ▾" on Where it dropped. Auto is the split the explanation
// saved; the menu lists the service and the project's span attributes from
// the property catalog, a page at a time. The key Auto draws is listed once,
// as Auto, not again under its own name.

const AUTO = "Auto";
const primary = { variant: "s1", noWrap: true };
const secondary = { variant: "s3", noWrap: true };

// The open menu. It is mounted only while open, so the catalog is read only
// once someone opens it.
function SplitMenu({
  id,
  anchorEl,
  labelledBy,
  projectId,
  value,
  autoWord,
  drawnKey,
  onPick,
  onRefused,
  onClose,
}) {
  const catalog = usePropertyCatalog({
    category: "custom_attribute",
    source: "traces",
    projectIds: [projectId],
    pageSize: PROPERTY_CATALOG_SEARCH_PAGE_SIZE,
  });
  // A read refused outright (no access, no licence, no project) ends the
  // picker: the section drops it and the names read before.
  const refused = isAccessRefusal(catalog.error);
  useEffect(() => {
    if (refused) onRefused(catalog.catalogKey);
  }, [refused, onRefused, catalog.catalogKey]);
  const options = useMemo(() => {
    const all = splitOptions(catalog.metrics);
    return all.filter((option) => option.key !== drawnKey);
  }, [catalog.metrics, drawnKey]);
  const choose = (key) => {
    onClose();
    onPick(key);
  };
  const loading = catalog.isLoading || catalog.isFetchingNextPage;
  const failed = catalog.isError || catalog.cursorChainStopped;
  // Show more stays in place while the next page loads, so focus stays too.
  const more = catalog.hasNextPage && !failed;
  // A page after the first that failed is read again from where it stopped;
  // a first page that failed, or paging that stopped part way, from the top.
  const retry = () =>
    catalog.isFetchNextPageError && !catalog.cursorChainStopped
      ? catalog.fetchNextPage()
      : catalog.refetch();
  // Not one name read before a refusal is shown, even for a moment.
  if (refused) return null;
  return (
    <Menu
      id={id}
      open
      anchorEl={anchorEl}
      onClose={onClose}
      anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
      transformOrigin={{ vertical: "top", horizontal: "right" }}
      MenuListProps={{ "aria-labelledby": labelledBy, dense: true }}
      slotProps={{
        paper: {
          sx: { mt: 0.5, maxHeight: 320, minWidth: 200, maxWidth: 320 },
        },
      }}
    >
      <MenuItem selected={value === null} onClick={() => choose(null)}>
        <ListItemText
          primary={AUTO}
          secondary={autoWord || undefined}
          primaryTypographyProps={primary}
          secondaryTypographyProps={secondary}
        />
      </MenuItem>
      {options.map((option) => (
        <MenuItem
          key={option.key}
          selected={value === option.key}
          onClick={() => choose(option.key)}
        >
          <ListItemText
            primary={option.label}
            primaryTypographyProps={primary}
          />
        </MenuItem>
      ))}
      {loading && (
        <MenuItem disabled data-testid="why-where-split-loading">
          <ListItemText
            primary="Loading attributes"
            primaryTypographyProps={primary}
          />
        </MenuItem>
      )}
      {failed && (
        <MenuItem disabled={catalog.isFetching} onClick={retry}>
          <ListItemIcon>
            <Iconify icon="solar:refresh-linear" width={14} />
          </ListItemIcon>
          <ListItemText
            primary="Retry"
            secondary="Could not load attributes"
            primaryTypographyProps={primary}
            secondaryTypographyProps={secondary}
          />
        </MenuItem>
      )}
      {more && (
        <MenuItem
          disabled={catalog.isFetchingNextPage}
          onClick={() => catalog.fetchNextPage()}
        >
          <ListItemText primary="Show more" primaryTypographyProps={primary} />
        </MenuItem>
      )}
    </Menu>
  );
}

SplitMenu.propTypes = {
  id: PropTypes.string.isRequired,
  anchorEl: PropTypes.object.isRequired,
  labelledBy: PropTypes.string.isRequired,
  projectId: PropTypes.string.isRequired,
  value: PropTypes.string,
  autoWord: PropTypes.string,
  drawnKey: PropTypes.string,
  onPick: PropTypes.func.isRequired,
  onRefused: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
};

const IGNORE_REFUSAL = () => {};

export default function SplitPicker({
  projectId,
  value = null,
  autoWord = "",
  drawnKey = null,
  onPick,
  onRefused = IGNORE_REFUSAL,
}) {
  const [anchor, setAnchor] = useState(null);
  // The tooltip is held here, above the button: it never shows while the
  // menu is open. A hover just before the click, or while the menu is open,
  // can still ask for it, and the pointer leaving is not heard while it is
  // hidden, so opening and closing the menu both put it away; otherwise it
  // would come back over the first row once the menu closes.
  const [tipOpen, setTipOpen] = useState(false);
  const closeMenu = () => {
    setAnchor(null);
    setTipOpen(false);
  };
  const id = useId();
  const buttonId = `${id}-button`;
  const menuId = `${id}-menu`;
  const open = Boolean(anchor);
  const word = value === null ? AUTO : segmentWord(value) || value;
  // Auto names the key it splits by; a picked key may be cut short.
  let tip = word;
  if (value === null) tip = autoWord ? `Auto: by ${autoWord}` : "";
  return (
    <>
      <Tooltip
        title={tip}
        describeChild
        open={Boolean(tip) && tipOpen && !open}
        onOpen={() => setTipOpen(true)}
        onClose={() => setTipOpen(false)}
        disableHoverListener={!tip}
        disableFocusListener={!tip}
        placement="top"
        arrow
      >
        <Button
          id={buttonId}
          size="small"
          color="inherit"
          aria-label={`Split by: ${word}`}
          aria-haspopup="menu"
          aria-expanded={open ? "true" : undefined}
          aria-controls={open ? menuId : undefined}
          endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={13} />}
          onClick={(event) => {
            setTipOpen(false);
            setAnchor(event.currentTarget);
          }}
          data-testid="why-where-split"
          sx={{
            typography: "s1",
            minWidth: 0,
            maxWidth: 240,
            ...(open && { bgcolor: "action.hover" }),
            "& .MuiButton-endIcon": { ml: 0.5 },
            "&:focus-visible": {
              outline: "2px solid",
              outlineColor: "border.focus",
              outlineOffset: 1,
            },
          }}
        >
          <Box
            component="span"
            sx={{ color: "text.tertiary", mr: 0.5, flexShrink: 0 }}
          >
            Split by:
          </Box>
          <Box
            component="span"
            sx={{
              minWidth: 0,
              overflow: "hidden",
              textOverflow: "ellipsis",
              whiteSpace: "nowrap",
            }}
          >
            {word}
          </Box>
        </Button>
      </Tooltip>
      {open && (
        <SplitMenu
          id={menuId}
          anchorEl={anchor}
          labelledBy={buttonId}
          projectId={projectId}
          value={value}
          autoWord={autoWord}
          drawnKey={drawnKey}
          onPick={onPick}
          onRefused={onRefused}
          onClose={closeMenu}
        />
      )}
    </>
  );
}

SplitPicker.propTypes = {
  /** The project whose span attributes the menu lists. */
  projectId: PropTypes.string.isRequired,
  /** The picked segment key, or null for Auto, the saved split. */
  value: PropTypes.string,
  /** The saved split's key in words, e.g. "service". */
  autoWord: PropTypes.string,
  /** The key Auto draws, left out of the list: Auto already names it. */
  drawnKey: PropTypes.string,
  /** Called with the key picked, or null for Auto. */
  onPick: PropTypes.func.isRequired,
  /**
   * Called with the catalog read's cache key when that read is refused
   * outright, so the section can drop the picker and what it read.
   */
  onRefused: PropTypes.func,
};
