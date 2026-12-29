import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import {
  Box,
  Drawer,
  IconButton,
  Stack,
  Typography,
  useMediaQuery,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { useDrawerCovered } from "src/hooks/use-drawer-stack";
import { RUN_PLAN_COPY as COPY } from "./readiness/readiness.constants";

// The design system's 640 drawer, never wider than the screen less room for the edge tab.
const PANEL_WIDTH = "min(640px, calc(100vw - 40px))";
const OVERLAY_SELECTOR =
  '.MuiModal-root:not(.MuiModal-hidden), [role="dialog"], [role="alertdialog"]';
const MUI_FOCUS_TRAP_START = "sentinelStart";

const isHiddenByStyle = (el) => {
  const style = window.getComputedStyle(el);
  return (
    style.display === "none" ||
    style.visibility === "hidden" ||
    style.pointerEvents === "none"
  );
};

const isClosingModal = (modal) =>
  Array.from(modal.children).some(
    (child) =>
      child.getAttribute("data-testid") === MUI_FOCUS_TRAP_START &&
      child.getAttribute("tabindex") === "-1",
  );

const toElement = (node) =>
  node instanceof Element ? node : node?.parentElement ?? null;

const isInsideOverlay = (node, isInside) => {
  const el = toElement(node);
  if (!el || isInside(el)) return false;
  return Boolean(el.closest(OVERLAY_SELECTOR));
};

const isOpenOverlay = (el, isInside) => {
  if (isInside(el) || el.getAttribute("aria-hidden") === "true") return false;
  const modal = el.closest(".MuiModal-root");
  if (
    modal &&
    (modal.classList.contains("MuiModal-hidden") ||
      isClosingModal(modal) ||
      isHiddenByStyle(modal))
  ) {
    return false;
  }
  return !isHiddenByStyle(el);
};

const hasOpenOverlay = (isInside) =>
  Array.from(document.querySelectorAll(OVERLAY_SELECTOR)).some((el) =>
    isOpenOverlay(el, isInside),
  );

/**
 * The run plan's drawer: over the right of the page and not modal, so the builder chat stays usable beside it.
 * Opening, closing and collapsing all slide its width; collapsed, only its edge tab shows.
 */
export default function RunPlanDrawer({
  open,
  request,
  heading,
  title,
  subtitle,
  banner = null,
  footer,
  busy = false,
  locked = false,
  collapsed = false,
  onCollapsedChange,
  overBeside = false,
  onClose,
  children,
}) {
  const theme = useTheme();
  const still = useMediaQuery("(prefers-reduced-motion: reduce)");
  const slideMs = still ? 0 : theme.transitions.duration.standard;
  const [entered, setEntered] = useState(false);
  const [leaving, setLeaving] = useState(false);
  const closing = useRef(null);
  const drawerRef = useRef(null);
  const bodyRef = useRef(null);
  const lastActionOnPageRef = useRef(false);
  // Another drawer opened over the plan folds it to its tab until that one closes. Collapsed, it leaves the one drawer
  // on screen to the others.
  const folded = useDrawerCovered(open && !collapsed) || collapsed;
  // Keyboard focus starts in the plan; closing it gives focus back.
  const opener = useRef(null);
  useEffect(() => {
    opener.current = document.activeElement;
    const frame = requestAnimationFrame(() => {
      setEntered(true);
      bodyRef.current?.focus({ preventScroll: true });
    });
    return () => {
      cancelAnimationFrame(frame);
      clearTimeout(closing.current);
    };
  }, []);
  // Asked for again while it was sliding shut, it stays.
  useEffect(() => {
    clearTimeout(closing.current);
    setLeaving(false);
    lastActionOnPageRef.current = false;
  }, [request]);
  const close = () => {
    const body = bodyRef.current;
    if (body?.contains(document.activeElement)) opener.current?.focus?.();
    setLeaving(true);
    closing.current = setTimeout(onClose, slideMs);
  };
  // Escape closes it from inside, or when a button of its own that disabled itself left focus nowhere; never from the
  // rest of the page.
  const closeRef = useRef(null);
  closeRef.current = folded || locked || leaving ? null : close;
  const lastInsideRef = useRef(true);
  const wasFoldedRef = useRef(folded);
  useEffect(() => {
    const wasFolded = wasFoldedRef.current;
    wasFoldedRef.current = folded;
    if (!wasFolded || folded || !open || leaving) return undefined;
    if (lastActionOnPageRef.current) return undefined;
    lastInsideRef.current = true;
    const focusBody = () => {
      if (
        lastInsideRef.current &&
        !bodyRef.current?.contains(document.activeElement)
      ) {
        bodyRef.current?.focus({ preventScroll: true });
      }
    };
    focusBody();
    const frame = requestAnimationFrame(focusBody);
    return () => cancelAnimationFrame(frame);
  }, [folded, open, leaving]);
  useEffect(() => {
    let ownedEscapeEvent = null;
    const isInside = (node) => Boolean(bodyRef.current?.contains(node));
    const onReach = (event) => {
      if (isInside(event.target)) {
        lastInsideRef.current = true;
      } else if (!isInsideOverlay(event.target, isInside)) {
        lastInsideRef.current = false;
      }
    };
    const onAction = (event) => {
      lastActionOnPageRef.current =
        !drawerRef.current?.contains(event.target) &&
        !isInsideOverlay(event.target, isInside);
    };
    const onKeyDownCapture = (event) => {
      if (event.key !== "Escape") return;
      ownedEscapeEvent = hasOpenOverlay(isInside) ? event : null;
    };
    const onKeyDown = (event) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      if (ownedEscapeEvent === event) {
        ownedEscapeEvent = null;
        return;
      }
      const at = document.activeElement;
      if (isInside(at) || (at === document.body && lastInsideRef.current))
        closeRef.current?.();
    };
    document.addEventListener("focusin", onReach);
    document.addEventListener("pointerdown", onReach);
    document.addEventListener("pointerdown", onAction, true);
    document.addEventListener("keydown", onAction, true);
    document.addEventListener("keydown", onKeyDownCapture, true);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("focusin", onReach);
      document.removeEventListener("pointerdown", onReach);
      document.removeEventListener("pointerdown", onAction, true);
      document.removeEventListener("keydown", onAction, true);
      document.removeEventListener("keydown", onKeyDownCapture, true);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, []);

  const toggleLabel = folded ? COPY.expand : COPY.collapse;
  // Starts at zero width and slides open like expanding; closing slides shut like collapsing, then unmounts.
  const narrow = folded || !entered || leaving;

  return (
    <Drawer
      ref={drawerRef}
      data-scenario-run-dialog=""
      open={open}
      anchor="right"
      variant="persistent"
      hideBackdrop
      PaperProps={{
        component: "aside",
        "aria-label": COPY.title,
        sx: {
          height: "100vh",
          position: "fixed",
          // A drawer beside the page leaves the tab in reach, so it sits above that one; below the modal ones.
          zIndex: overBeside ? theme.zIndex.drawer + 1 : 110,
          boxShadow: "none",
          borderRadius: 0,
          borderLeft: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
          display: "flex",
          overflow: "visible",
          minWidth: narrow ? 0 : PANEL_WIDTH,
          maxWidth: narrow ? 0 : PANEL_WIDTH,
          transition: theme.transitions.create(["min-width", "max-width"], {
            duration: slideMs,
          }),
        },
      }}
    >
      {/* The tab on the drawer's left edge; the only part left when collapsed. */}
      <CustomTooltip
        show
        size="small"
        arrow
        placement="left"
        title={toggleLabel}
      >
        <IconButton
          size="small"
          aria-label={toggleLabel}
          aria-expanded={!folded}
          onClick={() => onCollapsedChange?.(!folded)}
          // right: 100% puts its right edge on the paper's padding edge, so it covers the paper's 1px left border and
          // the two read as one.
          sx={{
            position: "absolute",
            top: "48px",
            right: "100%",
            zIndex: 1,
            bgcolor: "background.paper",
            border: "1px solid",
            borderColor: "divider",
            borderRight: 0,
            borderTopRightRadius: 0,
            borderBottomRightRadius: 0,
            "&:hover": { bgcolor: "background.default" },
          }}
        >
          <Iconify
            icon="solar:alt-arrow-right-linear"
            width={14}
            sx={{
              color: "text.tertiary",
              transform: folded ? "rotate(180deg)" : "rotate(0deg)",
              transition: theme.transitions.create("transform", {
                duration: still ? 0 : theme.transitions.duration.shorter,
              }),
            }}
          />
          {busy && folded && (
            <Box
              data-testid="run-plan-busy"
              sx={{
                position: "absolute",
                top: 2,
                right: 2,
                width: 7,
                height: 7,
                borderRadius: "50%",
                bgcolor: "status.info.solid",
                border: "1.5px solid",
                borderColor: "background.paper",
              }}
            />
          )}
        </IconButton>
      </CustomTooltip>
      {/* Hidden, not unmounted, while collapsed: picks, queries and a fix's polling carry on, and nothing hidden takes
          focus. Its width stays fixed while the drawer slides, so it is revealed, not reflowed. */}
      <Stack
        ref={bodyRef}
        tabIndex={-1}
        sx={{
          // The paper's width less its 1px left border.
          width: `calc(${PANEL_WIDTH} - 1px)`,
          flexShrink: 0,
          height: "100%",
          overflow: "hidden",
          outline: "none",
          visibility: folded || leaving ? "hidden" : "visible",
        }}
      >
        <Stack
          direction="row"
          spacing={0.5}
          alignItems="flex-start"
          sx={{ px: 3, pt: 2.5, pb: 1 }}
        >
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Typography
              component="h2"
              sx={{ typography: "m2", fontWeight: "fontWeightSemiBold" }}
            >
              {heading || title || COPY.title}
            </Typography>
            {subtitle && (
              <Typography
                noWrap
                sx={{ typography: "s2", color: "text.tertiary" }}
              >
                {subtitle}
              </Typography>
            )}
          </Box>
          <CustomTooltip show={!locked} size="small" arrow title={COPY.close}>
            <IconButton
              aria-label={COPY.close}
              onClick={close}
              disabled={locked}
              size="small"
              sx={{
                color: "text.subtitle",
                "&:hover": { color: "text.primary" },
              }}
            >
              <Iconify icon="solar:close-linear" width={14} />
            </IconButton>
          </CustomTooltip>
        </Stack>
        <Stack
          spacing={2}
          sx={{ flex: 1, minHeight: 0, overflowY: "auto", px: 3, pt: 1, pb: 2 }}
        >
          {children(close)}
        </Stack>
        {banner && (
          <Box
            data-testid="run-plan-drawer-banner"
            sx={{
              pl: 2,
              // Clear of the app's floating assistant button at bottom-right.
              pr: 9,
              py: 1.5,
              flexShrink: 0,
              borderTop: "1px solid",
              borderColor: "divider",
              bgcolor: "background.paper",
            }}
          >
            {banner}
          </Box>
        )}
        <Stack
          direction="row"
          spacing={1}
          justifyContent="flex-end"
          data-testid="run-plan-drawer-footer"
          sx={{
            pl: 3,
            // Clear of the app's floating assistant button at bottom-right.
            pr: 9,
            py: 1.5,
            flexShrink: 0,
            borderTop: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
          }}
        >
          {footer(close)}
        </Stack>
      </Stack>
    </Drawer>
  );
}

RunPlanDrawer.propTypes = {
  open: PropTypes.bool,
  // Changes each time the plan is asked for.
  request: PropTypes.number,
  // The visible title; the drawer's accessible name stays "Run plan".
  heading: PropTypes.string,
  title: PropTypes.string,
  subtitle: PropTypes.string,
  banner: PropTypes.node,
  // (close) -> the buttons, and the body; close slides it shut first.
  footer: PropTypes.func.isRequired,
  // Work goes on while it is collapsed, e.g. a fix.
  busy: PropTypes.bool,
  // Can't be closed, e.g. while a run is being started.
  locked: PropTypes.bool,
  collapsed: PropTypes.bool,
  onCollapsedChange: PropTypes.func,
  // A drawer that leaves the page usable (Review changes) is open too.
  overBeside: PropTypes.bool,
  onClose: PropTypes.func,
  children: PropTypes.func.isRequired,
};
