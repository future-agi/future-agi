import React, { Suspense, useEffect, useState } from "react";
import PropTypes from "prop-types";

import Box from "@mui/material/Box";

import { useBoolean } from "src/hooks/use-boolean";
import { useResponsive } from "src/hooks/use-responsive";

import { useSettingsContext } from "src/components/settings";
import { usePathname, useRouter } from "src/routes/hooks";
import { useOmegaConsole } from "src/sections/omega/shell/useOmegaConsole";
import {
  isAgentInfrastructurePath,
  isGatewayPath,
  rememberHostPath,
} from "src/sections/omega/shell/products";
import OmegaMobileBar from "src/sections/omega/shell/OmegaMobileBar";

import Main from "./main";
import NavMini from "./nav-mini";
import NavVertical from "./nav-vertical";
import NavHorizontal from "./nav-horizontal";
import { relaxesMinWidth } from "./narrow-routes";
import FalconAIFab from "src/sections/falcon-ai/components/FalconAIFab";
import useFalconStore from "src/sections/falcon-ai/store/useFalconStore";
import CreateWorkspaceModal from "./WorkspaceSwitcher/CreateWorkspaceModal";
import TwoFactorBanner from "src/components/two-factor-enforcement/TwoFactorBanner";
import NoWorkspaceAccessBanner from "src/components/no-workspace-access/NoWorkspaceAccessBanner";
import SosModeBanner from "./sos-mode-banner";
import HostUpdateNotice from "src/components/host-update-status/HostUpdateNotice";
import { useFeatureAllowed } from "src/hooks/useCapabilities";
import SkipLink, { MAIN_CONTENT_START_ID } from "./SkipLink";
import GatewayNavigationFocus from "src/sections/gateway/shell/GatewayNavigationFocus";
import PaletteBoundary from "src/sections/common/CommandPalette/PaletteBoundary";

// Falcon AI (chat, Markdown, code highlighting) is a large chunk; load it after
// the page instead of before the first paint.
const FalconAISidebar = React.lazy(
  () => import("src/sections/falcon-ai/FalconAISidebar"),
);
const GlobalKeyboard = React.lazy(
  () => import("src/sections/common/ux/GlobalKeyboard"),
);
const CommandPalette = React.lazy(
  () => import("src/sections/common/CommandPalette/CommandPalette"),
);
const AppPageCommands = React.lazy(
  () => import("src/sections/common/CommandPalette/AppPageCommands"),
);

const COMPACT_SHELL_PREFIX = "/dashboard/settings";

// ----------------------------------------------------------------------

export default function DashboardLayout({ children }) {
  const settings = useSettingsContext();
  const { allowed: falconAllowed } = useFeatureAllowed("falcon_ai");
  const router = useRouter();
  const pathname = usePathname();
  const falconOpen = useFalconStore((s) => s.isSidebarOpen);
  const [falconMounted, setFalconMounted] = useState(false);
  useEffect(() => {
    if (falconOpen) setFalconMounted(true);
  }, [falconOpen]);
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

  const mdUp = useResponsive("up", "md");
  const mdDown = useResponsive("down", "md");

  const nav = useBoolean();
  const { onFalse: closeNav } = nav;

  useEffect(() => {
    if (mdUp) closeNav();
  }, [mdUp, closeNav]);

  // Keep the gateway/infrastructure shell and compact Settings shell.
  const { enabled: omegaEnabled } = useOmegaConsole();
  const relaxWidth =
    relaxesMinWidth(pathname) ||
    (omegaEnabled && isAgentInfrastructurePath(pathname));
  const narrow = relaxWidth && mdDown;
  const onHub = /^\/dashboard\/hub(\/|$)/.test(pathname);
  // The host-only horizontal bar has no gateway destinations or page finder.
  // Override the rendered layout, not the user's saved preference.
  const isHorizontal =
    settings.themeLayout === "horizontal" && !isGatewayPath(pathname);
  const isMini = settings.themeLayout === "mini";
  const compactShell =
    mdDown &&
    !isHorizontal &&
    pathname.startsWith(COMPACT_SHELL_PREFIX) &&
    !(omegaEnabled && isAgentInfrastructurePath(pathname));

  useEffect(() => {
    rememberHostPath(pathname);
  }, [pathname]);

  let navComponent;
  if (narrow || compactShell) {
    navComponent = (
      <NavVertical temporary openNav={nav.value} onCloseNav={nav.onFalse} />
    );
  } else if (isHorizontal) {
    navComponent = mdUp ? (
      <NavHorizontal />
    ) : (
      <NavVertical openNav={nav.value} onCloseNav={nav.onFalse} />
    );
  } else if (isMini) {
    navComponent = mdUp ? (
      <NavMini />
    ) : (
      <NavVertical openNav={nav.value} onCloseNav={nav.onFalse} />
    );
  } else {
    navComponent = <NavVertical openNav={nav.value} onCloseNav={nav.onFalse} />;
  }

  const boxStyles = {
    minHeight: "100dvh",
    minWidth: 0,
    width: 1,
    display: "flex",
    flexDirection: { xs: "column", md: isHorizontal ? "column" : "row" },
    backgroundColor: "background.default",
  };

  let mainSx;
  if (compactShell) mainSx = { flex: 1, height: "auto", minWidth: 0 };
  else if (!mdUp && !narrow)
    mainSx = {
      height: {
        xs: "calc(100dvh - 48px - var(--fa-proto-label-h, 0px))",
        md: "calc(100dvh - var(--fa-proto-label-h, 0px))",
      },
    };
  const mainRegion = (
    <Main id="main-content" tabIndex={-1} sx={mainSx}>
      {narrow && !compactShell && (
        <OmegaMobileBar onOpenNav={nav.onTrue} />
      )}
      <Box
        id={MAIN_CONTENT_START_ID}
        tabIndex={-1}
        sx={{ height: 0, flexShrink: 0, outline: "none" }}
      />
      <HostUpdateNotice />
      {children}
    </Main>
  );

  return (
    <GatewayNavigationFocus pathname={pathname}>
      <SkipLink />
      <TwoFactorBanner />
      <NoWorkspaceAccessBanner />
      <CreateWorkspaceModal />
      <SosModeBanner />
      {compactShell ? (
        <Box
          data-shell="compact"
          sx={{
            display: "flex",
            flexDirection: "column",
            height: "100vh",
            minWidth: 0,
            backgroundColor: "background.paper",
          }}
        >
          <OmegaMobileBar
            onOpenNav={nav.onTrue}
            navOpen={nav.value}
            navControls="dashboard-navigation"
          />
          {navComponent}
          {mainRegion}
          {falconAllowed && falconMounted && (
            <Suspense fallback={null}>
              <FalconAISidebar variant="overlay" />
            </Suspense>
          )}
        </Box>
      ) : (
        <Box sx={boxStyles}>
          {!mdUp && !narrow && (
            <OmegaMobileBar
              onOpenNav={nav.onTrue}
              navOpen={nav.value}
              navControls="dashboard-navigation"
            />
          )}
          {navComponent}
          {mainRegion}
          {falconAllowed && !onHub && falconMounted && (
            <Suspense fallback={null}>
              <FalconAISidebar />
            </Suspense>
          )}
        </Box>
      )}
      {!onHub && <FalconAIFab />}
      <PaletteBoundary>
        <Suspense fallback={null}>
          <GlobalKeyboard />
          <AppPageCommands />
          <CommandPalette host="app" />
        </Suspense>
      </PaletteBoundary>
    </GatewayNavigationFocus>
  );
}

DashboardLayout.propTypes = {
  children: PropTypes.node,
};
