import React, { useEffect, useRef } from "react";
import PropTypes from "prop-types";
import { Drawer } from "@mui/material";
import { coveredDrawerSx, useDrawerCovered } from "src/hooks/use-drawer-stack";

/**
 * Future AGI Design System right-side drawer.
 *
 * Standard DS widths:
 *   - sm: 480px
 *   - md: 640px
 *   - lg: 960px
 *
 * All variants clamp to `maxWidth: "100vw"` so narrow viewports (e.g. 390px)
 * never overflow, apply the standard open-edge divider border, rely on the
 * theme's MuiDrawer shadow (`customShadows.drawer`), participate in the
 * drawer stack, and restore focus to the opener element when closing
 * (including across nested drawers).
 */
export const SIDE_DRAWER_WIDTHS = {
  sm: 480,
  md: 640,
  lg: 960,
};

// How often, and how many times, a closed drawer looks whether the focus is
// back. It is counted in looks, for a page that is busy looks later.
const LOOK_MS = 50;
const LOOKS = 20;

/**
 * Gives what `find()` answers the focus until it holds. What a drawer covered
 * shows again only after that one is closed, and what is hidden takes no focus;
 * it may also be drawn anew meanwhile. Whoever takes the focus elsewhere,
 * presses a key or the mouse in the meantime is left alone. Answers the
 * function that ends it.
 */
function giveFocusBack(find) {
  const leaving = document.activeElement?.closest?.(".MuiDrawer-root");
  let looks = 0;
  let timer = null;
  const end = () => {
    clearTimeout(timer);
    window.removeEventListener("keydown", end, true);
    window.removeEventListener("pointerdown", end, true);
  };
  const look = () => {
    const now = document.activeElement;
    const target = find();
    const isFree =
      !now ||
      now === document.body ||
      (leaving?.contains(now) && !leaving.contains(target));
    if (now !== target) {
      if (!isFree) {
        end();
        return;
      }
      target?.focus?.({ preventScroll: true });
    }
    looks += 1;
    if (looks < LOOKS) timer = setTimeout(look, looks > 1 ? LOOK_MS : 0);
    else end();
  };
  window.addEventListener("keydown", end, true);
  window.addEventListener("pointerdown", end, true);
  timer = setTimeout(look);
  return end;
}

/** `focusBack`: where the focus goes on closing when what had it at opening is
 * gone, or when nothing had it; a function that answers an element. */
export default function SideDrawer({
  open,
  onClose,
  anchor = "right",
  size = "sm",
  overlay = false,
  sx,
  PaperProps,
  focusBack,
  children,
  ...other
}) {
  const covered = useDrawerCovered(open, { overlay });
  const openerRef = useRef(null);
  const wasOpenRef = useRef(false);
  const focusBackRef = useRef(focusBack);
  focusBackRef.current = focusBack;

  useEffect(() => {
    let stop;
    if (open && !wasOpenRef.current) {
      const active =
        typeof document !== "undefined" ? document.activeElement : null;
      openerRef.current =
        active && active !== document.body ? active : null;
    } else if (!open && wasOpenRef.current) {
      const opener = openerRef.current;
      openerRef.current = null;
      const find = () =>
        opener && document.contains(opener)
          ? opener
          : (focusBackRef.current?.() ?? null);
      const target = typeof document === "undefined" ? null : find();
      if (typeof target?.focus === "function") {
        target.focus();
        if (document.activeElement !== target) stop = giveFocusBack(find);
      }
    }
    wasOpenRef.current = Boolean(open);
    return stop;
  }, [open]);

  const width = SIDE_DRAWER_WIDTHS[size] ?? SIDE_DRAWER_WIDTHS.sm;
  const edgeBorder =
    anchor === "left"
      ? { borderRight: 1, borderColor: "divider" }
      : { borderLeft: 1, borderColor: "divider" };

  const rootSx = [
    coveredDrawerSx(covered),
    ...(Array.isArray(sx) ? sx : sx ? [sx] : []),
  ];

  const paperSx = [
    {
      width,
      maxWidth: "100vw",
      bgcolor: "background.paper",
      backgroundImage: "none",
      ...edgeBorder,
    },
    ...(Array.isArray(PaperProps?.sx)
      ? PaperProps.sx
      : PaperProps?.sx
        ? [PaperProps.sx]
        : []),
  ];

  return (
    <Drawer
      anchor={anchor}
      open={open}
      onClose={onClose}
      sx={rootSx}
      PaperProps={{
        role:
          other.variant === "persistent"
            ? PaperProps?.role
            : (PaperProps?.role ?? "dialog"),
        ...(other.variant === "persistent"
          ? {}
          : { "aria-modal": PaperProps?.["aria-modal"] ?? true }),
        ...PaperProps,
        sx: paperSx,
      }}
      {...other}
    >
      {children}
    </Drawer>
  );
}

SideDrawer.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  anchor: PropTypes.oneOf(["left", "right", "top", "bottom"]),
  size: PropTypes.oneOf(["sm", "md", "lg"]),
  overlay: PropTypes.bool,
  sx: PropTypes.oneOfType([PropTypes.object, PropTypes.array, PropTypes.func]),
  PaperProps: PropTypes.object,
  focusBack: PropTypes.func,
  children: PropTypes.node,
};
