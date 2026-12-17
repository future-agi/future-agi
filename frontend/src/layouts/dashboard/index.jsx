import React, { Suspense, lazy, useEffect } from "react";
import PropTypes from "prop-types";
import "src/utils/apexchartsCompat";
import "quill/dist/quill.snow.css";

import Box from "@mui/material/Box";
import { LocalizationProvider } from "src/locales";

import { useBoolean } from "src/hooks/use-boolean";
import { useResponsive } from "src/hooks/use-responsive";

import { useSettingsContext } from "src/components/settings";
import { usePathname, useRouter } from "src/routes/hooks";
import { paths } from "src/routes/paths";

import Main from "./main";
import { dashboardFrameSx, PHONE_BAR_HEIGHT } from "./frame";
import NavMini from "./nav-mini";
import NavVertical from "./nav-vertical";
import NavHorizontal from "./nav-horizontal";
import { relaxesMinWidth } from "./narrow-routes";
import {
  isGatewayPath,
  rememberHostPath,
} from "src/sections/omega/shell/products";
import GatewayNavigationFocus from "src/sections/gateway/shell/GatewayNavigationFocus";
import FalconAIFab from "src/sections/falcon-ai/components/FalconAIFab";
import useFalconStore from "src/sections/falcon-ai/store/useFalconStore";
import CreateWorkspaceModal from "./WorkspaceSwitcher/CreateWorkspaceModal";
import TwoFactorBanner from "src/components/two-factor-enforcement/TwoFactorBanner";
import NoWorkspaceAccessBanner from "src/components/no-workspace-access/NoWorkspaceAccessBanner";
import HostUpdateNotice from "src/components/host-update-status/HostUpdateNotice";
import OmegaMobileBar from "src/sections/omega/shell/OmegaMobileBar";
import { Typography } from "@mui/material";
import { ShowComponent } from "../../components/show";
import { useFeatureAllowed } from "src/hooks/useCapabilities";

// Falcon AI (chat, Markdown, code highlighting) is a large chunk; load it after
// the page instead of before the first paint.
const FalconAISidebar = lazy(
  () => import("src/sections/falcon-ai/FalconAISidebar"),
);
// ----------------------------------------------------------------------

export default function DashboardLayout({ children }) {
  const settings = useSettingsContext();
  const isSOSMode = localStorage.getItem("sosMode");
  const { allowed: falconAllowed } = useFeatureAllowed("falcon_ai");
  const router = useRouter();
  const pendingNavigation = useFalconStore((s) => s.pendingNavigation);
  const clearPendingNavigation = useFalconStore(
    (s) => s.clearPendingNavigation,
  );

  // Handle navigation requests from Falcon AI agent
  useEffect(() => {
    if (pendingNavigation) {
      router.push(pendingNavigation);
      clearPendingNavigation();
    }
  }, [pendingNavigation, router, clearPendingNavigation]);

  const lgUp = useResponsive("up", "md");

  const pathname = usePathname();
  const nav = useBoolean();
  const { onFalse: closeNav } = nav;

  useEffect(() => {
    if (lgUp) closeNav();
  }, [lgUp, closeNav]);

  useEffect(() => {
    rememberHostPath(pathname);
  }, [pathname]);

  const narrow = relaxesMinWidth(pathname) && !lgUp;
  // Override the rendered layout on gateway pages; horizontal nav has no gateway destinations.
  const isHorizontal =
    settings.themeLayout === "horizontal" && !isGatewayPath(pathname);

  const isMini = settings.themeLayout === "mini";

  let navComponent;
  if (narrow) {
    navComponent = (
      <NavVertical temporary openNav={nav.value} onCloseNav={nav.onFalse} />
    );
  } else if (isHorizontal) {
    navComponent = lgUp ? (
      <NavHorizontal />
    ) : (
      <NavVertical openNav={nav.value} onCloseNav={nav.onFalse} />
    );
  } else if (isMini) {
    navComponent = lgUp ? (
      <NavMini />
    ) : (
      <NavVertical openNav={nav.value} onCloseNav={nav.onFalse} />
    );
  } else {
    navComponent = <NavVertical openNav={nav.value} onCloseNav={nav.onFalse} />;
  }

  // Skills pages also contain and clip absolutely positioned content, so it
  // can never scroll the shell (see dashboardFrameSx).
  const skillsRoot = paths.dashboard.skills.root;
  const inSkills =
    pathname === skillsRoot || pathname.startsWith(`${skillsRoot}/`);
  const boxStyles = dashboardFrameSx({
    horizontal: isHorizontal,
    mini: isMini,
    phone: !lgUp,
    contain: inSkills,
  });

  return (
    <LocalizationProvider>
      <GatewayNavigationFocus pathname={pathname}>
        {/* Below md the sidebar is a drawer with the product switcher beside the menu button. */}
        {!lgUp && <OmegaMobileBar onOpenNav={nav.onTrue} navOpen={nav.value} />}
        <TwoFactorBanner />
        <NoWorkspaceAccessBanner />
        <CreateWorkspaceModal />
        <ShowComponent condition={isSOSMode}>
          <Box
            sx={{
              position: "absolute",
              top: 0,
              left: "50%",
              transform: "translateX(-50%)",
              background: "status.warning.solid",
              padding: 0.5,
              borderRadius: "4px",
              zIndex: 1000,
            }}
          >
            <Typography
              fontSize={12}
              fontWeight="fontWeightSemiBold"
              color="status.warning.onSolid"
            >
              🚨 You are in SOS Mode, and have access to user account please be
              careful and avoid making any drastic changes 🚨
            </Typography>
          </Box>
        </ShowComponent>
        <Box sx={boxStyles}>
          {navComponent}
          {/* The phone bar sits above the scrolling panel; the panel fills the frame under it. */}
          <Main
            id="main-content"
            tabIndex={-1}
            sx={
              lgUp
                ? undefined
                : { height: `calc(100vh - ${PHONE_BAR_HEIGHT}px)` }
            }
          >
            <HostUpdateNotice />
            {children}
          </Main>
          {falconAllowed && (
            <Suspense fallback={null}>
              <FalconAISidebar />
            </Suspense>
          )}
        </Box>
        <FalconAIFab />
      </GatewayNavigationFocus>
    </LocalizationProvider>
  );
}

DashboardLayout.propTypes = {
  children: PropTypes.node,
};
