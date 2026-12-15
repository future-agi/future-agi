import {
  isEditableShortcutTarget,
  registerFalconCommandKOwner,
} from "src/sections/common/CommandPalette/shortcutOwner";
import React, { useCallback, useEffect } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import Fab from "@mui/material/Fab";
import { paths } from "src/routes/paths";
import CustomTooltip from "src/components/tooltip";
import FalconIcon from "src/components/falcon-icon";
import useFalconStore from "../store/useFalconStore";
import { useFeatureAllowed } from "src/hooks/useCapabilities";
import { useHasOpenDrawer } from "src/hooks/use-drawer-stack";

export { FalconIcon };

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
  const { allowed: falconAllowed } = useFeatureAllowed("falcon_ai");
  const skillsRoot = paths.dashboard.skills.root;
  const inSkills = pathname === skillsRoot || pathname.startsWith(`${skillsRoot}/`);
  const isSidebarOpen = useFalconStore((s) => s.isSidebarOpen);
  const hasOpenDrawer = useHasOpenDrawer();
  const openFalconAI = useOpenFalconAI();

  // Global keyboard shortcut: Cmd+K (Mac) / Ctrl+K (Windows) — only intercept
  // when Falcon AI is licensed so unlicensed self-hosted deployments keep
  // Cmd/Ctrl+K free for the command palette instead of routing to an upsell.
  useEffect(() => {
    if (!falconAllowed) return undefined;
    const unregisterOwner = registerFalconCommandKOwner("falcon-ai-fab");

    const handleKeyDown = (e) => {
      if (
        (e.metaKey || e.ctrlKey) &&
        !e.shiftKey &&
        !e.altKey &&
        e.key.toLowerCase() === "k"
      ) {
        if (isEditableShortcutTarget(e.target)) return;
        e.preventDefault();
        e.stopPropagation();
        openFalconAI();
      }
    };

    window.addEventListener("keydown", handleKeyDown, true);
    return () => {
      unregisterOwner();
      window.removeEventListener("keydown", handleKeyDown, true);
    };
  }, [falconAllowed, openFalconAI]);

  // Hide FAB when Falcon AI is not licensed for this deployment
  if (!falconAllowed) return null;

  // Hide FAB on Falcon AI full-page view
  if (pathname.startsWith("/dashboard/falcon-ai")) return null;

  // Hide FAB when sidebar or any right-side drawer is open (Cmd+K stays mounted)
  if (isSidebarOpen || hasOpenDrawer) return null;

  // Skills, at every width: no floating button, so nothing ever floats over
  // body text, tables or footers. The same action sits in the Skills
  // navigation row (SkillsWorkspaceLayout); Cmd+K above stays mounted.
  if (inSkills) return null;

  return (
    <CustomTooltip title="Chat (⌘K)" show={true} placement="left" arrow>
      <Fab
        data-testid="falcon-ai-fab"
        onClick={openFalconAI}
        aria-label="Chat (⌘K)"
        size="medium"
        sx={{
          display: { xs: "none", sm: "inline-flex" },
          position: "fixed",
          bottom: 84,
          right: 16,
          zIndex: 1200,
          bgcolor: "primary.main",
          color: "primary.contrastText",
          width: 40,
          height: 40,
          minHeight: 40,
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
