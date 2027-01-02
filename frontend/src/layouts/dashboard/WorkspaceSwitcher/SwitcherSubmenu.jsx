import React, { useEffect, useRef } from "react";
import PropTypes from "prop-types";
import { Box, Popper, useMediaQuery } from "@mui/material";

import { SCREEN_GUTTER, narrowSubmenuOffset } from "./submenuOffset";

function typeInto(input, text) {
  const setValue = Object.getOwnPropertyDescriptor(
    window.HTMLInputElement.prototype,
    "value",
  ).set;
  input.focus();
  setValue.call(input, `${input.value}${text}`);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

// Keep submenus inside the parent popover's focus trap. Hover still previews
// choices; explicit activation moves focus in and closing returns to its row.
export default function SwitcherSubmenu({
  open,
  anchorEl,
  setOpen,
  autoFocus,
  openedByTouch,
  flipOnNarrow = false,
  keepOpenOnBlur = false,
  label,
  children,
}) {
  const panel = useRef(null);
  const pressing = useRef(false);
  const narrow = useMediaQuery("(max-width:639.95px)");
  useEffect(() => {
    if (open && autoFocus) {
      // A searchable list starts in its search box, so typing filters at once.
      const target =
        panel.current?.querySelector("input") ||
        panel.current?.querySelector("button:not(:disabled)") ||
        panel.current;
      target?.focus();
    }
  }, [open, autoFocus]);

  const changeOpen = (value) => {
    if (
      !value &&
      (openedByTouch || panel.current?.contains(document.activeElement))
    )
      anchorEl?.focus();
    setOpen(value);
  };

  return (
    // Portaled to the page at every width. Below 640px the sidebar is a drawer
    // that sits under the menu, so a list rendered inside it is hidden too,
    // whatever its z-index.
    <Popper
      open={open}
      anchorEl={anchorEl}
      placement={narrow ? "bottom-start" : "right-start"}
      modifiers={[
        {
          name: "offset",
          options: {
            offset: narrow ? narrowSubmenuOffset(anchorEl) : [0, 8],
          },
        },
        {
          name: "flip",
          enabled: !narrow || flipOnNarrow,
          options:
            narrow && flipOnNarrow
              ? {
                  // Flip vertically without changing the horizontal gutter.
                  altAxis: false,
                  boundary: [],
                  rootBoundary: "viewport",
                  fallbackPlacements: ["top-start"],
                  padding: 8,
                }
              : undefined,
        },
      ]}
      style={{ zIndex: 1301 }}
    >
      <Box
        ref={panel}
        role="group"
        aria-label={label}
        tabIndex={-1}
        style={
          narrow ? { width: `calc(100vw - ${SCREEN_GUTTER * 2}px)` } : undefined
        }
        onMouseDown={() => {
          pressing.current = true;
          document.addEventListener(
            "mouseup",
            () => {
              pressing.current = false;
            },
            { once: true },
          );
        }}
        onBlur={(event) => {
          if (pressing.current) return;
          if (
            typeof keepOpenOnBlur === "function"
              ? keepOpenOnBlur()
              : keepOpenOnBlur
          ) {
            return;
          }
          const next = event.relatedTarget;
          // A second tap on the anchor can move focus before it clicks. Let
          // the click toggle the panel instead of closing here and reopening.
          if (openedByTouch && anchorEl?.contains(next)) return;
          if (next && !event.currentTarget.contains(next)) setOpen(false);
        }}
        onKeyDown={(event) => {
          // A search box keeps its own caret keys; only Escape and ArrowDown
          // (into the list) leave it.
          const inField = event.target?.tagName === "INPUT";
          const search = event.currentTarget.querySelector("input");
          if (
            search &&
            !inField &&
            event.key.length === 1 &&
            event.key !== " " &&
            !event.ctrlKey &&
            !event.metaKey &&
            !event.altKey
          ) {
            // Typing on a row goes to the search box, as in a menu with
            // type-ahead.
            event.preventDefault();
            typeInto(search, event.key);
            return;
          }
          if (
            event.key === "Escape" ||
            (event.key === "ArrowLeft" && !inField)
          ) {
            event.preventDefault();
            event.stopPropagation();
            anchorEl?.focus();
            setOpen(false);
          } else if (
            event.key === "ArrowDown" ||
            (event.key === "ArrowUp" && !inField) ||
            (!inField && (event.key === "Home" || event.key === "End"))
          ) {
            event.preventDefault();
            const buttons = Array.from(
              event.currentTarget.querySelectorAll("button:not(:disabled)"),
            );
            const index = buttons.indexOf(document.activeElement);
            let next;
            if (event.key === "Home") next = 0;
            else if (event.key === "End") next = buttons.length - 1;
            else
              next =
                (index +
                  (event.key === "ArrowDown" ? 1 : -1) +
                  buttons.length) %
                buttons.length;
            buttons[next]?.focus();
          }
        }}
      >
        {children(changeOpen)}
      </Box>
    </Popper>
  );
}

SwitcherSubmenu.propTypes = {
  open: PropTypes.bool,
  anchorEl: PropTypes.object,
  setOpen: PropTypes.func.isRequired,
  autoFocus: PropTypes.bool,
  openedByTouch: PropTypes.bool,
  flipOnNarrow: PropTypes.bool,
  keepOpenOnBlur: PropTypes.oneOfType([PropTypes.bool, PropTypes.func]),
  label: PropTypes.string.isRequired,
  children: PropTypes.func.isRequired,
};
