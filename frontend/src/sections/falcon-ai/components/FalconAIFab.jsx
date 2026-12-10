import React, { useCallback, useEffect, useRef, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import Fab from "@mui/material/Fab";
import SvgIcon from "@mui/material/SvgIcon";
import { paths } from "src/routes/paths";
import CustomTooltip from "src/components/tooltip";
import FalconIcon from "src/components/falcon-icon";
import { primary as brandPrimary } from "src/theme/palette";
import useFabGutter, {
  fabHiddenOnRoute,
  useOverlayOpen,
} from "src/sections/common/ux/useFabGutter";
import useFalconStore from "../store/useFalconStore";
import { useFeatureAllowed } from "src/hooks/useCapabilities";

export { FalconIcon };

export const FAB_SIZE_PX = 40;
export const FAB_EDGE_PX = 16;
export const FAB_EXTENDED_WIDTH_PX = 96;

const FAB_INSET_VAR = "--fa-fab-inset";
const PHONE_QUERY = "(max-width: 899.95px)";
const REDUCED_MOTION_QUERY = "(prefers-reduced-motion: reduce)";
const SCROLL_IDLE_SHOW_MS = 1500;

function readMediaMatch(query) {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") {
    return false;
  }
  return Boolean(window.matchMedia(query)?.matches);
}

function useMediaFlag(query) {
  const [matches, setMatches] = useState(() => readMediaMatch(query));

  useEffect(() => {
    if (
      typeof window === "undefined" ||
      typeof window.matchMedia !== "function"
    ) {
      return undefined;
    }
    const mql = window.matchMedia(query);
    if (!mql) return undefined;
    setMatches(Boolean(mql.matches));
    const onChange = (event) => setMatches(Boolean(event.matches));
    if (typeof mql.addEventListener === "function") {
      mql.addEventListener("change", onChange);
      return () => mql.removeEventListener("change", onChange);
    }
    if (typeof mql.addListener === "function") {
      mql.addListener(onChange);
      return () => mql.removeListener(onChange);
    }
    return undefined;
  }, [query]);

  return matches;
}

/**
 * Opens Falcon AI the way the floating Ask AI button does: the sidebar when
 * the deployment allows it, otherwise the full page with its upsell. Skills
 * uses it for the assistant button in its navigation row. Cmd/Ctrl+K belongs
 * solely to the global command palette.
 */
// eslint-disable-next-line react-refresh/only-export-components -- the hook belongs with the button it mirrors
export function useOpenFalconAI() {
  const navigate = useNavigate();
  const { allowed: falconAllowed } = useFeatureAllowed("falcon_ai");
  const toggleSidebar = useFalconStore((s) => s.toggleSidebar);
  return useCallback(() => {
    if (!falconAllowed) {
      // Full page shows the capability upsell for unlicensed deployments.
      navigate("/dashboard/falcon-ai");
      return;
    }
    toggleSidebar();
  }, [falconAllowed, navigate, toggleSidebar]);
}

export default function FalconAIFab() {
  const { pathname } = useLocation();
  const skillsRoot = paths.dashboard.skills.root;
  const inSkills =
    pathname === skillsRoot || pathname.startsWith(`${skillsRoot}/`);
  const isSidebarOpen = useFalconStore((s) => s.isSidebarOpen);
  const overlayOpen = useOverlayOpen();
  const openFalconAI = useOpenFalconAI();
  const phone = useMediaFlag(PHONE_QUERY);
  const reducedMotion = useMediaFlag(REDUCED_MOTION_QUERY);
  const fabRef = useRef(null);
  const [scrollHidden, setScrollHidden] = useState(false);

  const visible =
    !fabHiddenOnRoute(pathname) && !isSidebarOpen && !inSkills && !overlayOpen;

  useFabGutter(visible);

  // Publish horizontal clearance for phone cards/lists while the floating button
  // is drawn, growing if the rendered button exceeds its default width.
  useEffect(() => {
    const updateInset = () => {
      if (!visible || !phone) {
        document.body.style.setProperty(FAB_INSET_VAR, "0px");
        return;
      }
      const measured = fabRef.current?.offsetWidth || 0;
      const width = Math.max(FAB_EXTENDED_WIDTH_PX, measured);
      document.body.style.setProperty(FAB_INSET_VAR, `${width + FAB_EDGE_PX}px`);
    };

    updateInset();
    if (!visible || !phone || typeof ResizeObserver === "undefined") {
      return undefined;
    }
    const el = fabRef.current;
    if (!el) return undefined;
    const ro = new ResizeObserver(updateInset);
    ro.observe(el);
    return () => ro.disconnect();
  }, [visible, phone]);

  useEffect(
    () => () => document.body.style.setProperty(FAB_INSET_VAR, "0px"),
    [],
  );

  // On phones, fade the floating button out while scrolling down and restore
  // it on scroll up or after a short idle pause.
  useEffect(() => {
    if (!visible || !phone) {
      setScrollHidden(false);
      return undefined;
    }
    const lastTop = new WeakMap();
    let idleTimer = null;

    const clearIdle = () => {
      if (idleTimer !== null) {
        window.clearTimeout(idleTimer);
        idleTimer = null;
      }
    };

    const onScroll = (event) => {
      const target = event.target;
      const el =
        target === document || target === window
          ? document.scrollingElement || document.documentElement
          : target;
      if (!el || typeof el.scrollTop !== "number") return;
      const top = el.scrollTop;
      const prev = lastTop.get(el);
      lastTop.set(el, top);
      if (prev === undefined) return;
      if (top > prev) {
        setScrollHidden(true);
        clearIdle();
        idleTimer = window.setTimeout(() => {
          idleTimer = null;
          setScrollHidden(false);
        }, SCROLL_IDLE_SHOW_MS);
      } else if (top < prev) {
        clearIdle();
        setScrollHidden(false);
      }
    };

    document.addEventListener("scroll", onScroll, true);
    return () => {
      clearIdle();
      document.removeEventListener("scroll", onScroll, true);
    };
  }, [visible, phone]);

  if (!visible) return null;

  const isScrollHidden = phone && scrollHidden;

  return (
    <CustomTooltip
      title="Ask AI"
      show={!isScrollHidden}
      placement="left"
      arrow
    >
      <Fab
        ref={fabRef}
        variant="extended"
        onClick={openFalconAI}
        size="medium"
        aria-label="Ask AI assistant"
        aria-hidden={isScrollHidden ? "true" : undefined}
        tabIndex={isScrollHidden ? -1 : undefined}
        sx={{
          position: "fixed",
          bottom: FAB_EDGE_PX,
          right: 12,
          zIndex: 1200,
          bgcolor: brandPrimary.main,
          color: brandPrimary.contrastText,
          height: FAB_SIZE_PX,
          minHeight: FAB_SIZE_PX,
          minWidth: FAB_EXTENDED_WIDTH_PX,
          px: 1.5,
          gap: 0.75,
          textTransform: "none",
          whiteSpace: "nowrap",
          fontWeight: 500,
          boxShadow: (theme) => theme.customShadows?.primary ?? theme.shadows[4],
          opacity: isScrollHidden ? 0 : 1,
          pointerEvents: isScrollHidden ? "none" : "auto",
          transform:
            isScrollHidden && !reducedMotion ? "translateY(12px)" : "none",
          "&:hover": {
            bgcolor: brandPrimary.dark,
          },
          "&.Mui-focusVisible": {
            outline: (theme) =>
              `2px solid ${
                theme.palette.mode === "dark"
                  ? theme.palette.common.white
                  : brandPrimary.dark
              }`,
            outlineOffset: "2px",
          },
          transition: reducedMotion
            ? "none"
            : "opacity 180ms ease, transform 180ms ease, background-color 180ms ease",
          "@media (prefers-reduced-motion: reduce)": { transition: "none" },
        }}
      >
        <SvgIcon
          data-testid="falcon-launcher-icon"
          viewBox="0 0 24 24"
          aria-hidden="true"
          sx={{ width: 16, height: 16, flexShrink: 0 }}
        >
          <path
            fill="currentColor"
            d="M12 2l2.2 6.8L21 11l-6.8 2.2L12 20l-2.2-6.8L3 11l6.8-2.2L12 2zm7 13l1.1 3.4L23.5 19.5l-3.4 1.1L19 24l-1.1-3.4-3.4-1.1 3.4-1.1L19 15z"
          />
        </SvgIcon>
        <span>Ask AI</span>
      </Fab>
    </CustomTooltip>
  );
}
