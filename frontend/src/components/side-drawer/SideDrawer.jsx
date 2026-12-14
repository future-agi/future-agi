import React, { useEffect, useRef } from "react";
import PropTypes from "prop-types";
// The one shared wrapper that builds right-side drawers on MUI Drawer.
import { Drawer } from "@mui/material";
import { coveredDrawerSx, useDrawerCovered } from "src/hooks/use-drawer-stack";

/*
  Design system right-side drawer for detail and editor panels.

  Widths are the DS presets: sm 480, md 640, lg 960. Every size is capped at
  the viewport width, so a drawer never overflows a phone screen. The paper
  gets the page surface, a 1px border on the open edge and the drawer edge
  shadow for every variant (the theme only styles temporary drawers). The
  drawer joins the drawer stack (src/hooks/use-drawer-stack), so a drawer
  opened from it hides it until closed, and focus goes back to the element
  that opened it when it closes.

  Bottom sheets and left rails are not side drawers: they stay on MUI Drawer.
*/
export const SIDE_DRAWER_WIDTHS = Object.freeze({ sm: 480, md: 640, lg: 960 });

const asArray = (sx) => (Array.isArray(sx) ? sx : sx ? [sx] : []);

export default function SideDrawer({
  open,
  onClose,
  size = "sm",
  overlay = false,
  variant = "temporary",
  sx,
  PaperProps,
  ModalProps,
  children,
  ...other
}) {
  const covered = useDrawerCovered(open, { overlay });
  const openerRef = useRef(null);
  const wasOpenRef = useRef(false);

  // Remember the opener on open; give focus back to it on close. A nested
  // drawer remembers the control inside the drawer below, so closing the
  // nested one returns focus there, then on to the page control.
  useEffect(() => {
    if (open && !wasOpenRef.current) {
      const active = document.activeElement;
      openerRef.current = active && active !== document.body ? active : null;
    } else if (!open && wasOpenRef.current) {
      const opener = openerRef.current;
      openerRef.current = null;
      if (opener?.isConnected && typeof opener.focus === "function") {
        opener.focus();
      }
    }
    wasOpenRef.current = Boolean(open);
  }, [open]);

  const width = SIDE_DRAWER_WIDTHS[size] ?? SIDE_DRAWER_WIDTHS.sm;
  const modal = variant === "temporary";

  return (
    <Drawer
      {...other}
      anchor="right"
      variant={variant}
      open={open}
      onClose={onClose}
      sx={[coveredDrawerSx(covered) ?? {}, ...asArray(sx)]}
      // The page behind stays visible: side drawers have no dark scrim.
      ModalProps={{
        ...ModalProps,
        BackdropProps: {
          ...ModalProps?.BackdropProps,
          style: {
            backgroundColor: "transparent",
            ...ModalProps?.BackdropProps?.style,
          },
        },
      }}
      PaperProps={{
        ...(modal && { role: "dialog", "aria-modal": true }),
        ...PaperProps,
        "data-side-drawer-size": size,
        sx: [
          (theme) => ({
            width,
            maxWidth: "100vw",
            height: "100%",
            borderRadius: 0,
            backgroundImage: "none",
            backgroundColor: theme.palette.background.paper,
            borderLeft: `1px solid ${theme.palette.border?.default ?? theme.palette.divider}`,
            boxShadow: theme.customShadows?.drawer ?? theme.shadows[16],
          }),
          ...asArray(PaperProps?.sx),
        ],
      }}
    >
      {children}
    </Drawer>
  );
}

SideDrawer.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  size: PropTypes.oneOf(["sm", "md", "lg"]),
  overlay: PropTypes.bool,
  variant: PropTypes.oneOf(["temporary", "persistent"]),
  sx: PropTypes.oneOfType([PropTypes.object, PropTypes.array, PropTypes.func]),
  PaperProps: PropTypes.object,
  ModalProps: PropTypes.object,
  children: PropTypes.node,
};
