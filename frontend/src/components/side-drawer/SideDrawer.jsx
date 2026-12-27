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

export default function SideDrawer({
  open,
  onClose,
  anchor = "right",
  size = "sm",
  overlay = false,
  sx,
  PaperProps,
  children,
  ...other
}) {
  const covered = useDrawerCovered(open, { overlay });
  const openerRef = useRef(null);
  const wasOpenRef = useRef(false);

  useEffect(() => {
    if (open && !wasOpenRef.current) {
      const active =
        typeof document !== "undefined" ? document.activeElement : null;
      openerRef.current =
        active && active !== document.body ? active : null;
    } else if (!open && wasOpenRef.current) {
      const opener = openerRef.current;
      openerRef.current = null;
      if (
        opener &&
        typeof opener.focus === "function" &&
        typeof document !== "undefined" &&
        document.contains(opener)
      ) {
        opener.focus();
        // A drawer this one covered shows again only after this, and what is
        // hidden takes no focus: then it is given once more, unless something
        // else took it meanwhile.
        const held = document.activeElement;
        if (held !== opener) {
          setTimeout(() => {
            const now = document.activeElement;
            if (now === held || now === document.body)
              opener.focus({ preventScroll: true });
          });
        }
      }
    }
    wasOpenRef.current = Boolean(open);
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
  children: PropTypes.node,
};
