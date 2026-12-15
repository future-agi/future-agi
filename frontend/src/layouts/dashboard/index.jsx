import React, { Suspense, useEffect, useState } from "react";
import PropTypes from "prop-types";

import Box from "@mui/material/Box";
import {
  Button,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
} from "@mui/material";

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
import NavGatewayPanel from "./NavGatewayPanel";
import NoWorkspaceAccessBanner from "src/components/no-workspace-access/NoWorkspaceAccessBanner";
import { relaxesMinWidth } from "./narrow-routes";
// GS-06 (options-truth L3 G10): the Falcon sidebar (markdown, code
// highlighting) loads the first time it opens, not on every page.
const FalconAISidebar = React.lazy(
  () => import("src/sections/falcon-ai/FalconAISidebar"),
);
import FalconAIFab from "src/sections/falcon-ai/components/FalconAIFab";
import useFalconStore from "src/sections/falcon-ai/store/useFalconStore";
import CreateWorkspaceModal from "./WorkspaceSwitcher/CreateWorkspaceModal";
import { isPrototypeMode } from "src/utils/prototype";
import TwoFactorBanner from "src/components/two-factor-enforcement/TwoFactorBanner";
import SosModeBanner from "./sos-mode-banner";
import HostUpdateNotice from "src/components/host-update-status/HostUpdateNotice";
import { useFeatureAllowed } from "src/hooks/useCapabilities";
import LegacyParamScrub from "src/sections/common/ux/oneview/LegacyParamScrub";
import OneViewStyles from "src/sections/common/ux/oneview/OneViewStyles";
import RerunWithChangesHost, {
  routeIdsOf,
} from "src/sections/common/RunSources/RerunWithChangesHost";
import { isSurfaceShown } from "src/launch/launchSwitch";
import SkipLink, { MAIN_CONTENT_START_ID } from "./SkipLink";
import GatewayNavigationFocus from "src/sections/gateway/shell/GatewayNavigationFocus";
import PaletteBoundary from "src/sections/common/CommandPalette/PaletteBoundary";
import ClosableDialog from "src/components/custom-dialog/closable-dialog";

// Always-mounted hosts that open on demand load after the shell paints, in
// their own chunks (perf #1): the page never waits for the ⌘K palette, the
// ? sheet or the run tray, and their bodies stay out of the entry chunk.
const GlobalKeyboard = React.lazy(
  () => import("src/sections/common/ux/GlobalKeyboard"),
);
const CommandPalette = React.lazy(
  () => import("src/sections/common/CommandPalette/CommandPalette"),
);
// Every page a person may open, listed in the palette's Go to.
const AppPageCommands = React.lazy(
  () => import("src/sections/common/CommandPalette/AppPageCommands"),
);
const RunTray = React.lazy(
  () => import("src/sections/develop-detail/Experiment/RunTray"),
);

// L6 launch switch (exp.rerun): the Rerun with changes host reads the
// experiment and the dataset runs of the URL in view as soon as it mounts,
// so on a hidden experiment URL it read the experiment before the route
// guard redirected. A launch build
// mounts it only where its dialog ships (never by default, flag ON or OFF);
// the host also gates its own reads.
export function RerunHostMount() {
  const { datasetId, experimentId } = routeIdsOf(usePathname());
  return isSurfaceShown("exp.rerun") && (datasetId || experimentId) ? (
    <RerunWithChangesHost />
  ) : null;
}

const COMPACT_SHELL_PREFIX = "/dashboard/settings";

export default function DashboardLayout({ children }) {
  const settings = useSettingsContext();
  const {
    allowed: falconAllowed,
    isKnown: falconKnown,
    isLoading: falconLoading,
    isError: falconError,
    isFetching: falconFetching,
    reason: falconReason,
    refetch: retryFalcon,
  } = useFeatureAllowed("falcon_ai");
  const router = useRouter();
  const pathname = usePathname();
  const falconOpen = useFalconStore((s) => s.isSidebarOpen);
  const closeFalcon = useFalconStore((s) => s.closeSidebar);
  // Mounted from its first open on (it keeps its conversation after closing).
  const [falconMounted, setFalconMounted] = useState(false);
  useEffect(() => {
    if (falconOpen) setFalconMounted(true);
  }, [falconOpen]);
  const pendingNavigation = useFalconStore((s) => s.pendingNavigation);
  const clearPendingNavigation = useFalconStore(
    (s) => s.clearPendingNavigation,
  );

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

  // One <main> for both shells, at the same place in each: crossing md swaps
  // the shell around the page, never the page, so a Settings page keeps an
  // open wizard and what was typed into it.
  // The 48px bar sits above <main> on Future AGI pages below md, so <main>
  // gives that height back instead of the 40px the shared rule assumes.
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
        // Ask AI is the one floating button on every product (INT12), not
        // a second button in this bar.
        <OmegaMobileBar onOpenNav={nav.onTrue} />
      )}
      {/* Skip to content lands here, past the 48px bar, so the next Tab
          reaches the page and not the bar's Open navigation. */}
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
      {!isPrototypeMode() && <CreateWorkspaceModal />}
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
          <NavGatewayPanel />
          {mainRegion}
          {falconAllowed && !onHub && falconMounted && (
            <Suspense fallback={null}>
              <FalconAISidebar />
            </Suspense>
          )}
        </Box>
      )}
      {/* Contextual actions open the store directly, without the launcher's
          fallback page. Keep the capability gate, but explain a blocked open
          and retain its pending question while the person retries. */}
      {falconOpen && !falconAllowed && !onHub && (
        <ClosableDialog
          open
          onClose={closeFalcon}
          aria-labelledby="falcon-availability-title"
          aria-describedby="falcon-availability-description"
          fullWidth
          maxWidth="xs"
        >
          <DialogTitle id="falcon-availability-title">Falcon AI</DialogTitle>
          <DialogContent>
            <DialogContentText id="falcon-availability-description">
              {falconLoading
                ? "Checking whether Falcon AI is available…"
                : falconError || !falconKnown
                  ? "Couldn't check whether Falcon AI is available. Try again."
                  : falconReason ||
                    "Falcon AI is not available in this workspace."}
            </DialogContentText>
          </DialogContent>
          <DialogActions>
            <Button onClick={closeFalcon} color="inherit">
              Close
            </Button>
            <Button
              onClick={() => retryFalcon()}
              disabled={falconLoading || falconFetching}
              variant="contained"
            >
              Try again
            </Button>
          </DialogActions>
        </ClosableDialog>
      )}
      {!onHub && <FalconAIFab />}
      {/* One view: legacy `ui=` links scrubbed; ⌘K, the ? sheet, the run
          tray (P3). */}
      <OneViewStyles />
      <LegacyParamScrub />
      <Suspense fallback={null}>
        <GlobalKeyboard />
        <CommandPalette />
        <RunTray />
      </Suspense>
      <PaletteBoundary>
        <Suspense fallback={null}>
          <AppPageCommands />
        </Suspense>
      </PaletteBoundary>
      {/* R4-F frozen line: the Rerun with changes host (lane Ra fills it) */}
      <RerunHostMount />
    </GatewayNavigationFocus>
  );
}

DashboardLayout.propTypes = {
  children: PropTypes.node,
};
