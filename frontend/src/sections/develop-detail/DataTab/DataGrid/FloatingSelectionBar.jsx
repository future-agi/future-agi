import React, { useEffect, useLayoutEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { createPortal } from "react-dom";
import { Button, Menu, MenuItem, Paper, useMediaQuery } from "@mui/material";
import { useTheme } from "@mui/material/styles";

import Iconify from "src/components/iconify";

export const GRID_SHELL_ID = "fa-data-grid-shell";

// While the floating bar is shown (sm and up) it sets this on the grid shell
// to the room it covers at the bottom of the grid's scrolling body (its
// measured height, plus the gap between its bottom and the body's, if any)
// plus a margin. The shell pads that body by it, so scrolled to the end the
// last row sits fully above the bar.
export const SELECTION_BAR_SPACE = "--fa-selection-bar-space";
const BAR_MARGIN = 8;
const GRID_BODY = ".ag-body-viewport";
// AG Grid's own vertical scrollbar has a scroll range of its own; it gets
// the same room, so dragging it to the bottom also reaches the clear end.
const GRID_SCROLLBAR = ".ag-body-vertical-scroll-viewport";
export const gridEndClearOfSelectionBarSx = {
  [`& ${GRID_BODY}, & ${GRID_SCROLLBAR}`]: {
    paddingBottom: `var(${SELECTION_BAR_SPACE}, 0px)`,
  },
};

function useReserveGridEnd(barRef, host) {
  useLayoutEffect(() => {
    const bar = barRef.current;
    if (!host || !bar) return undefined;
    const update = () => {
      const body = host.querySelector(GRID_BODY);
      const covered = body
        ? body.getBoundingClientRect().bottom - bar.getBoundingClientRect().top
        : 0;
      const space = Math.ceil(Math.max(bar.offsetHeight, covered)) + BAR_MARGIN;
      host.style.setProperty(SELECTION_BAR_SPACE, `${space}px`);
    };
    update();
    const observer =
      typeof ResizeObserver === "undefined" ? null : new ResizeObserver(update);
    observer?.observe(bar);
    observer?.observe(host);
    // The body's own box changes too, e.g. when its horizontal scrollbar
    // comes or goes as columns are hidden.
    const body = host.querySelector(GRID_BODY);
    if (body) observer?.observe(body, { box: "border-box" });
    return () => {
      observer?.disconnect();
      host.style.removeProperty(SELECTION_BAR_SPACE);
    };
  }, [barRef, host]);
}

// The latest and older-version groups both start with the count and end
// with Cancel or Clear. The separate "Download all rows…" also moves.
const ROW = "& > div";
const LATEST = ".MuiStack-root";
const OLDER = '[data-testid="selection-bar-as-of"]';
const LATEST_GROUP = `${ROW} > ${LATEST}`;
const OLDER_GROUP = `${ROW} > ${OLDER}`;
const OLDER_COUNT = "div:first-of-type";
const COUNT = `${LATEST_GROUP} > .MuiTypography-root, ${OLDER_GROUP} > ${OLDER_COUNT}`;
const MOVED = [
  `${ROW} > :not(${LATEST}):not(${OLDER})`,
  `${LATEST_GROUP} > :not(.MuiTypography-root):not(:last-child)`,
  `${OLDER_GROUP} > :not(${OLDER_COUNT}):not(:last-child)`,
];
const HIDE_ACTIONS = Object.fromEntries(
  MOVED.map((selector) => [
    selector,
    {
      position: "absolute",
      top: 0,
      left: 0,
      maxWidth: "100%",
      visibility: "hidden",
      pointerEvents: "none",
    },
  ]),
);
const TRUNCATE = {
  minWidth: 0,
  overflow: "hidden",
  textOverflow: "ellipsis",
  whiteSpace: "nowrap",
};

/**
 * Below sm the bar is one line docked under the grid, in the shell's flow
 * so the grid gets less height and no row sits under it: the count, an
 * actions menu and Cancel or Clear. The menu lists the other actions and clicks the
 * original (hidden) buttons, so each keeps its label, disabled state and
 * popover.
 */
function CompactSelectionBar({ children, docked }) {
  const barRef = useRef(null);
  const [menu, setMenu] = useState(null); // { anchorEl, items }

  const openMenu = (e) => {
    const moved = barRef.current
      ? barRef.current.querySelectorAll(
          MOVED.join(", ").replaceAll("&", ":scope"),
        )
      : [];
    const buttons = Array.from(moved).flatMap((item) =>
      item.matches("button")
        ? [item]
        : Array.from(item.querySelectorAll("button")),
    );
    setMenu({
      anchorEl: e.currentTarget,
      items: buttons
        .map((button) => ({
          button,
          label: button.textContent.trim() || button.getAttribute("aria-label"),
          disabled: button.disabled,
        }))
        .filter((item) => item.label),
    });
  };

  const run = (button) => {
    setMenu(null);
    // After this menu has closed and handed focus back, so a popover the
    // action opens keeps focus.
    setTimeout(() => {
      if (button.isConnected && !button.disabled) button.click();
    }, 0);
  };

  return (
    <Paper
      ref={barRef}
      elevation={docked ? 0 : 8}
      role="region"
      aria-label="Selected rows actions"
      sx={{
        position: docked ? "relative" : "fixed",
        ...(docked
          ? { order: 1, mt: 1, flexShrink: 0 }
          : {
              left: 8,
              right: 8,
              bottom: "calc(var(--fa-fab-gutter, 0px) + 56px)",
              zIndex: 6,
            }),
        display: "flex",
        flexWrap: "nowrap",
        alignItems: "center",
        columnGap: 0.5,
        minWidth: 0,
        maxWidth: "100%",
        minHeight: 40,
        overflow: "hidden",
        px: 1,
        border: "1px solid",
        borderColor: "divider",
        // The row and the group lend their items to this one line.
        [`${ROW}, ${LATEST_GROUP}, ${OLDER_GROUP}`]: { display: "contents" },
        ...HIDE_ACTIONS,
        [COUNT]: {
          flex: "1 1 auto",
          ...TRUNCATE,
          "& > .MuiTypography-root": TRUNCATE,
        },
        [`${LATEST_GROUP} > :last-child, ${OLDER_GROUP} > :last-child`]: {
          order: 2,
          flexShrink: 0,
        },
        "& .MuiButton-root": { whiteSpace: "nowrap" },
      }}
    >
      {/* First in the DOM so the tab order matches what is seen:
          the count, this menu, then Cancel or Clear. */}
      <Button
        size="small"
        color="inherit"
        aria-label="More selection actions"
        aria-haspopup="menu"
        aria-expanded={menu ? "true" : undefined}
        endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={14} />}
        onClick={openMenu}
        sx={{ order: 1, flexShrink: 0, ml: "auto", color: "text.secondary" }}
      >
        Actions
      </Button>
      {children}
      <Menu
        anchorEl={menu?.anchorEl ?? null}
        open={Boolean(menu)}
        onClose={() => setMenu(null)}
        anchorOrigin={{ vertical: "top", horizontal: "right" }}
        transformOrigin={{ vertical: "bottom", horizontal: "right" }}
      >
        {(menu?.items ?? []).map(({ button, label, disabled }, i) => (
          <MenuItem
            key={`${i}-${label}`}
            disabled={disabled}
            onClick={() => run(button)}
          >
            {label}
          </MenuItem>
        ))}
      </Menu>
    </Paper>
  );
}

CompactSelectionBar.propTypes = {
  children: PropTypes.node,
  docked: PropTypes.bool,
};

/**
 * The grid's bulk bar floats bottom-centre over the grid, above the status
 * bar and clear of the Falcon bubble (DG#4, MUST 4): the toolbar keeps its
 * height. Portals into the grid shell (`#fa-data-grid-shell`).
 */
export default function FloatingSelectionBar({ children }) {
  const [host, setHost] = useState(null);
  const floatingRef = useRef(null);
  const theme = useTheme();
  const compact = useMediaQuery(theme.breakpoints.down("sm"), {
    noSsr: true,
  });
  useEffect(() => {
    setHost(document.getElementById(GRID_SHELL_ID));
  }, []);
  // Docked below sm, the bar takes its own room under the grid.
  useReserveGridEnd(floatingRef, compact ? null : host);
  if (compact) {
    const bar = (
      <CompactSelectionBar docked={Boolean(host)}>
        {children}
      </CompactSelectionBar>
    );
    return host ? createPortal(bar, host) : bar;
  }
  const bar = (
    <Paper
      ref={floatingRef}
      elevation={8}
      role="region"
      aria-label="Selected rows actions"
      sx={{
        position: host ? "absolute" : "fixed",
        // Centred by left/right 0 + auto margins, not left 50% + translate:
        // an absolute box at left 50% only gets half the shell to lay out
        // in, so its actions overflowed long before the shell was full.
        left: 0,
        right: 0,
        mx: "auto",
        width: "fit-content",
        bottom: host ? 52 : "calc(var(--fa-fab-gutter, 0px) + 56px)",
        zIndex: 6,
        maxWidth: { xs: "calc(100% - 16px)", sm: "calc(100% - 64px)" },
        px: 1,
        py: 0.5,
        border: "1px solid",
        borderColor: "divider",
        "& > *": { border: "0 !important", m: "0 !important" },
        // Every action stays whole: the row and the action group inside it
        // wrap onto more lines cleanly without overlapping at 1280px.
        "& > div": {
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          columnGap: 0.5,
          rowGap: 0.5,
          minWidth: 0,
          maxWidth: "100%",
        },
        // The action group takes the room left beside "Download all rows…"
        // and wraps inside it, never narrower than its widest action.
        "& > div > .MuiStack-root": {
          flex: "1 1 auto",
          minWidth: "min-content",
          maxWidth: "100%",
          flexWrap: "wrap",
          gap: 0.5,
          rowGap: 0.5,
          py: 0.25,
          "& > *": { marginLeft: "0 !important" },
          "& .MuiDivider-vertical": { alignSelf: "center", height: 18 },
        },
        "& .MuiButton-root": {
          whiteSpace: "nowrap",
          flexShrink: 0,
          px: 0.75,
          minWidth: "auto",
        },
      }}
    >
      {children}
    </Paper>
  );
  return host ? createPortal(bar, host) : bar;
}

FloatingSelectionBar.propTypes = { children: PropTypes.node };
