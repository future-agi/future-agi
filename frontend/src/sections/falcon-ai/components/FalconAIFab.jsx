import React, { useCallback, useEffect, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import Fab from "@mui/material/Fab";
import { paths } from "src/routes/paths";
import CustomTooltip from "src/components/tooltip";
import FalconIcon from "src/components/falcon-icon";
import { useHasOpenDrawer } from "src/hooks/use-drawer-stack";
import useFalconStore from "../store/useFalconStore";
import { useFeatureAllowed } from "src/hooks/useCapabilities";

export { FalconIcon };

// Catches any MUI Dialog or right-anchored temporary Drawer that does not
// register through `useDrawerCovered`, without matching the left nav sidebar.
const DOM_OVERLAY_SELECTOR =
  ".MuiDialog-root:not(.MuiModal-hidden), .MuiDrawer-modal:not(.MuiModal-hidden) .MuiDrawer-paperAnchorRight";

function hasVisibleDomOverlay() {
  if (typeof document === "undefined") return false;
  return Boolean(document.querySelector(DOM_OVERLAY_SELECTOR));
}

function useHasDomOverlay() {
  const [open, setOpen] = useState(hasVisibleDomOverlay);

  useEffect(() => {
    if (typeof document === "undefined" || !document.body) return undefined;
    let rafId = null;
    const modalAttrObservers = new Map();
    const scheduleSync = () => {
      if (rafId != null) return;
      if (typeof requestAnimationFrame === "function") {
        rafId = requestAnimationFrame(() => {
          rafId = null;
          setOpen(hasVisibleDomOverlay());
        });
      } else {
        setOpen(hasVisibleDomOverlay());
      }
    };
    const watchModalChildren = () => {
      const currentModals = new Set(
        Array.from(document.body.children).filter(
          (el) =>
            el.classList?.contains("MuiModal-root") ||
            el.classList?.contains("MuiDialog-root") ||
            el.classList?.contains("MuiDrawer-modal"),
        ),
      );
      modalAttrObservers.forEach((obs, node) => {
        if (!currentModals.has(node)) {
          obs.disconnect();
          modalAttrObservers.delete(node);
        }
      });
      currentModals.forEach((node) => {
        if (modalAttrObservers.has(node)) return;
        const attrObs = new MutationObserver(scheduleSync);
        attrObs.observe(node, {
          attributes: true,
          attributeFilter: ["class", "aria-hidden"],
        });
        modalAttrObservers.set(node, attrObs);
      });
    };

    setOpen(hasVisibleDomOverlay());
    if (typeof MutationObserver === "undefined") return undefined;
    watchModalChildren();
    // MUI Dialog/Drawer portals mount as direct children of document.body; avoid
    // subtree observation so app-wide ripples/playheads/tokens never fire this.
    const bodyObserver = new MutationObserver(() => {
      watchModalChildren();
      scheduleSync();
    });
    bodyObserver.observe(document.body, { childList: true });
    return () => {
      bodyObserver.disconnect();
      modalAttrObservers.forEach((obs) => obs.disconnect());
      modalAttrObservers.clear();
      if (rafId != null && typeof cancelAnimationFrame === "function") {
        cancelAnimationFrame(rafId);
      }
    };
  }, []);

  return open;
}

/**
 * Opens Falcon AI the way the floating button and Cmd+K do: the sidebar when
 * the deployment allows it, otherwise the full page with its upsell. Skills
 * uses it for the assistant button in its navigation row.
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
  const hasOpenDrawer = useHasOpenDrawer();
  const hasDomOverlay = useHasDomOverlay();
  const openFalconAI = useOpenFalconAI();

  // Global keyboard shortcut: Cmd+K (Mac) / Ctrl+K (Windows)
  useEffect(() => {
    const handleKeyDown = (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key === "k") {
        e.preventDefault();
        e.stopPropagation();
        openFalconAI();
      }
    };

    window.addEventListener("keydown", handleKeyDown, true);
    return () => window.removeEventListener("keydown", handleKeyDown, true);
  }, [openFalconAI]);

  // Hide FAB on Falcon AI full-page view
  if (pathname.startsWith("/dashboard/falcon-ai")) return null;

  // Hide FAB when sidebar is open
  if (isSidebarOpen) return null;

  // Hide FAB whenever a right-hand drawer or modal dialog is open so it never
  // overlaps drawer inputs (e.g. Run Plan credit cap) or modal actions; Cmd+K
  // stays mounted above.
  if (hasOpenDrawer || hasDomOverlay) return null;

  // Skills, at every width: no floating button, so nothing ever floats over
  // body text, tables or footers. The same action sits in the Skills
  // navigation row (SkillsWorkspaceLayout); Cmd+K above stays mounted.
  if (inSkills) return null;

  return (
    <CustomTooltip title="Chat (⌘K)" show={true} placement="left" arrow>
      <Fab
        onClick={openFalconAI}
        size="small"
        aria-label="Open Falcon AI chat"
        sx={{
          position: "fixed",
          bottom: 72,
          right: 12,
          zIndex: 100,
          bgcolor: "primary.main",
          color: "primary.contrastText",
          width: 36,
          height: 36,
          minHeight: 36,
          // eslint-disable-next-line no-restricted-syntax -- ds: brand (Falcon button glow)
          boxShadow: "0 3px 12px 0 rgba(120, 87, 252, 0.4)",
          "&:hover": {
            bgcolor: "primary.dark",
            // eslint-disable-next-line no-restricted-syntax -- ds: brand (Falcon button glow)
            boxShadow: "0 4px 18px 0 rgba(120, 87, 252, 0.55)",
            transform: "scale(1.08)",
          },
          transition:
            "box-shadow 0.2s ease, background-color 0.2s ease, transform 0.15s ease",
          "@media (prefers-reduced-motion: reduce)": { transition: "none" },
        }}
      >
        <FalconIcon sx={{ fontSize: 20 }} />
      </Fab>
    </CustomTooltip>
  );
}
