import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import { Box, Drawer, IconButton, Portal } from "@mui/material";
import Iconify from "src/components/iconify";
import { coveredDrawerSx, useDrawerCovered } from "src/hooks/use-drawer-stack";
import { dismissOpenTooltips } from "src/utils/dismissOpenTooltips";
import usePrefersReducedMotion from "./usePrefersReducedMotion";

/**
 * The shared right-side drawer, matching the ones in Datasets.
 *
 * The backdrop is transparent, so the page behind stays fully readable — a
 * drawer here is for acting *on* what you were just looking at, and dimming it
 * out is exactly wrong.
 *
 * The background needs a word, because it is not where it looks like it is. The
 * theme's own MuiDrawer override paints every temporary drawer's paper
 * `background.neutral` in dark mode from the drawer *root*
 * (`.root .MuiDrawer-paper`), which outranks anything passed through PaperProps.
 * `&&` lifts specificity above that rule so the paper itself is
 * `background.paper`, keeping the theme's side borders and its drawer shadow.
 *
 * `beside` leaves the page usable while the drawer is open (the builder chat next to Review changes): no backdrop, no
 * focus trap, and only the close button or Escape closes it. It gets a container of its own because a modal hides
 * everything else in its container from screen readers.
 *
 * @param {{
 *   open?: boolean | null,
 *   onClose?: ((...args: any[]) => void) | null,
 *   width?: number | string | Record<string, number | string>,
 *   keepMounted?: boolean,
 *   hideClose?: boolean,
 *   beside?: boolean,
 *   overlay?: boolean,
 *   children?: import("react").ReactNode,
 * }} props - `width` takes a breakpoint map, e.g. { xs: "100%", sm: 480 }
 */
export default function SideDrawer({
  open,
  onClose,
  width = 480,
  keepMounted = false,
  hideClose = false,
  beside = false,
  overlay = false,
  children,
}) {
  const [host, setHost] = useState(null);
  const drawerRootRef = useRef(null);
  const covered = useDrawerCovered(open, { overlay });
  const reduce = usePrefersReducedMotion();

  // Dismiss any tooltip lingering on the trigger button when a drawer opens.
  useEffect(() => {
    if (!open) return;
    dismissOpenTooltips();
  }, [open]);

  // MUI's Modal only handles Escape while focus stays inside its DOM subtree.
  // If focus drops to document.body (e.g. a button disables itself while
  // loading, or the drawer opens over a tooltipped trigger), handle Escape at
  // the document level as long as no nested modal/popover sits above this drawer.
  useEffect(() => {
    if (!open || covered) return undefined;
    const onKeyDown = (event) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      if (beside) {
        if (document.activeElement !== document.body) return;
      } else {
        // Only catch Escape when focus has actually fallen onto body/root;
        // events originating inside the drawer (or inside a nested modal that
        // unmounted synchronously on Escape) are handled by their own Modal.
        if (
          event.target !== document.body &&
          event.target !== document.documentElement
        ) {
          return;
        }
        const root = drawerRootRef.current;
        const modals = Array.from(
          document.querySelectorAll(".MuiModal-root:not(.MuiModal-hidden)"),
        );
        if (root && modals.length > 0 && modals[modals.length - 1] !== root) {
          return;
        }
        if (
          document.querySelector(
            '.MuiAutocomplete-popper, .MuiPopper-root [role="listbox"], .MuiPopper-root [role="menu"]',
          )
        ) {
          return;
        }
      }
      onClose?.(event, "escapeKeyDown");
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [beside, open, covered, onClose]);
  const drawer = (
    <Drawer
      ref={drawerRootRef}
      anchor="right"
      // Its own container first: opened before it exists, the drawer would land in the page's.
      open={Boolean(open) && (!beside || Boolean(host))}
      onClose={onClose}
      transitionDuration={reduce ? 0 : undefined}
      sx={{
        "&& .MuiDrawer-paper": {
          width,
          maxWidth: "96vw",
          height: "100vh",
          position: "fixed",
          zIndex: 9999,
          ...(beside && { pointerEvents: "auto" }),
          borderRadius: "8px",
          backgroundColor: "background.paper",
          backgroundImage: "none",
        },
        ...(beside && { pointerEvents: "none" }),
        ...coveredDrawerSx(covered),
      }}
      ModalProps={{
        keepMounted,
        BackdropProps: { style: { backgroundColor: "transparent" } },
        ...(beside && {
          container: host,
          hideBackdrop: true,
          disableEnforceFocus: true,
          disableScrollLock: true,
        }),
      }}
    >
      {/* The single close affordance for every drawer built on this shell — the
          plain line X. Drawer contents must NOT add their own close button, or
          the two stack up in the same corner. */}
      {!hideClose && (
        <IconButton
          aria-label="Close"
          onClick={onClose}
          size="small"
          sx={{
            position: "absolute",
            top: 8,
            right: 8,
            zIndex: 1,
            color: "text.subtitle",
          }}
        >
          <Iconify icon="solar:close-linear" width={18} />
        </IconButton>
      )}
      {children}
    </Drawer>
  );
  if (!beside) return drawer;
  return (
    <>
      <Portal>
        <Box ref={setHost} />
      </Portal>
      {drawer}
    </>
  );
}

SideDrawer.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  width: PropTypes.oneOfType([
    PropTypes.number,
    PropTypes.string,
    PropTypes.object,
  ]),
  keepMounted: PropTypes.bool,
  // For a drawer whose header places its own close button.
  hideClose: PropTypes.bool,
  beside: PropTypes.bool,
  // Slide over the current drawer while keeping it visible underneath.
  overlay: PropTypes.bool,
  children: PropTypes.node,
};
