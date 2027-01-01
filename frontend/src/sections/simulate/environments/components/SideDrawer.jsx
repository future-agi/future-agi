import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import { Box, Drawer, IconButton, Portal } from "@mui/material";
import Iconify from "src/components/iconify";
import { coveredDrawerSx, useDrawerCovered } from "src/hooks/use-drawer-stack";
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
 *   closeDisabled?: boolean,
 *   beside?: boolean,
 *   overlay?: boolean,
 *   label?: string,
 *   children?: import("react").ReactNode,
 * }} props - `width` takes a breakpoint map, e.g. { xs: "100%", sm: 480 }
 */
export default function SideDrawer({
  open,
  onClose,
  width = 480,
  maxWidth = "96vw",
  keepMounted = false,
  hideClose = false,
  closeDisabled = false,
  onExited,
  beside = false,
  overlay = false,
  label,
  children,
}) {
  const [host, setHost] = useState(null);
  const covered = useDrawerCovered(open, { overlay });
  const reduce = usePrefersReducedMotion();
  // Nothing keeps focus in a drawer beside the page: a button that disables itself when pressed drops it to the body,
  // where the drawer's own Escape never fires.
  useEffect(() => {
    if (!beside || !open || covered) return undefined;
    const onKeyDown = (event) => {
      if (event.key !== "Escape" || document.activeElement !== document.body)
        return;
      onClose?.(event);
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [beside, open, covered, onClose]);
  const drawer = (
    <Drawer
      anchor="right"
      // Its own container first: opened before it exists, the drawer would land in the page's.
      open={Boolean(open) && (!beside || Boolean(host))}
      onClose={onClose}
      transitionDuration={reduce ? 0 : undefined}
      SlideProps={onExited ? { onExited } : undefined}
      PaperProps={
        label
          ? { role: "dialog", "aria-modal": !beside, "aria-label": label }
          : undefined
      }
      sx={{
        "&& .MuiDrawer-paper": {
          width,
          maxWidth,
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
          disabled={closeDisabled}
          size="small"
          sx={{
            position: "absolute",
            top: 8,
            right: 8,
            zIndex: 1,
            color: "text.subtitle",
          }}
        >
          <Iconify icon="solar:close-linear" width={16} />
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
  // Caps the paper; a drawer that is full width on a phone passes { xs: "100vw", ... }.
  maxWidth: PropTypes.oneOfType([
    PropTypes.number,
    PropTypes.string,
    PropTypes.object,
  ]),
  keepMounted: PropTypes.bool,
  // For a drawer whose header places its own close button.
  hideClose: PropTypes.bool,
  // Greys the close button while work in the drawer can't be left; the caller still ignores Escape.
  closeDisabled: PropTypes.bool,
  onExited: PropTypes.func,
  beside: PropTypes.bool,
  // Slide over the current drawer while keeping it visible underneath.
  overlay: PropTypes.bool,
  label: PropTypes.string,
  children: PropTypes.node,
};
