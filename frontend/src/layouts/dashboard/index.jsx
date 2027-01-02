import React, { Suspense, lazy, useEffect, useState } from "react";
import PropTypes from "prop-types";
import "src/utils/apexchartsCompat";
import "quill/dist/quill.snow.css";

import Box from "@mui/material/Box";
import {
  Button,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  IconButton,
  Typography,
} from "@mui/material";
import { LocalizationProvider } from "src/locales";

import { useBoolean } from "src/hooks/use-boolean";
import { useResponsive } from "src/hooks/use-responsive";

import { useAuthContext } from "src/auth/hooks";
import { useSettingsContext } from "src/components/settings";
import { usePathname, useRouter } from "src/routes/hooks";
import { paths } from "src/routes/paths";
import { useOmegaConsole } from "src/sections/omega/shell/useOmegaConsole";
import {
  isAgentInfrastructurePath,
  isGatewayPath,
  isOmegaShellPath,
  rememberHostPath,
  rememberLastProductForPath,
} from "src/sections/omega/shell/products";

import Main from "./main";
import { dashboardFrameSx, PHONE_BAR_HEIGHT } from "./frame";
import NavMini from "./nav-mini";
import NavVertical from "./nav-vertical";
import NavHorizontal from "./nav-horizontal";
import { relaxesMinWidth } from "./narrow-routes";
import GatewayNavigationFocus from "src/sections/gateway/shell/GatewayNavigationFocus";
import FalconIcon from "src/components/falcon-icon";
import FalconAIFab from "src/sections/falcon-ai/components/FalconAIFab";
import useFalconStore from "src/sections/falcon-ai/store/useFalconStore";
import { useRefreshShownData } from "src/sections/falcon-ai/helpers/falconChanges";
import CreateWorkspaceModal from "./WorkspaceSwitcher/CreateWorkspaceModal";
import { isPrototypeMode } from "src/utils/prototype";
import TwoFactorBanner from "src/components/two-factor-enforcement/TwoFactorBanner";
import NoWorkspaceAccessBanner from "src/components/no-workspace-access/NoWorkspaceAccessBanner";
import HostUpdateNotice from "src/components/host-update-status/HostUpdateNotice";
import PaymentNotice from "src/components/payment-notice/PaymentNotice";
import OmegaMobileBar from "src/sections/omega/shell/OmegaMobileBar";
import { ShowComponent } from "../../components/show";
import { useFeatureAllowed } from "src/hooks/useCapabilities";
import LegacyParamScrub from "src/sections/common/ux/oneview/LegacyParamScrub";
import OneViewStyles from "src/sections/common/ux/oneview/OneViewStyles";
import AddDataSheetHost from "src/sections/common/AddData/AddDataSheetHost";
import RerunWithChangesHost, {
  routeIdsOf,
} from "src/sections/common/RunSources/RerunWithChangesHost";
import { isSurfaceShown } from "src/launch/launchSwitch";
import SkipLink, { MAIN_CONTENT_START_ID } from "./SkipLink";
import { defersHosts, useHostsReady } from "./deferredHosts";
import PaletteBoundary from "src/sections/common/CommandPalette/PaletteBoundary";
import { ClosableDialog } from "src/components/custom-dialog";

// Falcon AI (chat, Markdown, code highlighting) is a large chunk; load it after
// the page instead of before the first paint.
const FalconAISidebar = lazy(
  () => import("src/sections/falcon-ai/FalconAISidebar"),
);

// Always-mounted hosts that open on demand load after the shell paints (and
// on a link straight to a change explanation, after the page has had its
// turn: useHostsReady), in their own chunks: the page never waits for the
// ⌘K palette, the ? sheet or the run tray, and their bodies stay out of the
// entry chunk.
const GlobalKeyboard = lazy(
  () => import("src/sections/common/ux/GlobalKeyboard"),
);
const CommandPalette = lazy(
  () => import("src/sections/common/CommandPalette/CommandPalette"),
);
const AppPageCommands = lazy(
  () => import("src/sections/common/CommandPalette/AppPageCommands"),
);
const RunTray = lazy(
  () => import("src/sections/develop-detail/Experiment/RunTray"),
);

export function RerunHostMount() {
  const { datasetId, experimentId } = routeIdsOf(usePathname());
  return isSurfaceShown("exp.rerun") && (datasetId || experimentId) ? (
    <RerunWithChangesHost />
  ) : null;
}

const COMPACT_SHELL_PREFIX = "/dashboard/settings";

// ----------------------------------------------------------------------

export default function DashboardLayout({ children }) {
  const { user } = useAuthContext() || {};
  const settings = useSettingsContext();
  const isSOSMode = localStorage.getItem("sosMode");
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
  const toggleFalcon = useFalconStore((s) => s.toggleSidebar);
  const [falconMounted, setFalconMounted] = useState(false);
  // The Chat page is Falcon itself: a sidebar behind it would follow the same chat on
  // a connection of its own. It takes the answer over when the page is left.
  const onChatPage = pathname.startsWith("/dashboard/falcon-ai");
  useEffect(() => {
    if (!falconOpen) return;
    if (onChatPage) closeFalcon();
    else setFalconMounted(true);
  }, [falconOpen, onChatPage, closeFalcon]);
  // The on-demand hosts below load after the page's own code and reads
  // when the app opens straight on a change explanation.
  const hostsReady = useHostsReady(defersHosts(pathname));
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

  useRefreshShownData();

  const lgUp = useResponsive("up", "md");
  const nav = useBoolean();
  const { onFalse: closeNav } = nav;

  useEffect(() => {
    if (lgUp) closeNav();
  }, [lgUp, closeNav]);

  useEffect(() => {
    rememberHostPath(pathname, user?.id);
    rememberLastProductForPath(user?.id, pathname);
  }, [pathname, user?.id]);

  const { enabled: omegaEnabled } = useOmegaConsole();
  const relaxWidth =
    relaxesMinWidth(pathname) || (omegaEnabled && isOmegaShellPath(pathname));
  const narrow = relaxWidth && !lgUp;
  const onHub = /^\/dashboard\/hub(\/|$)/.test(pathname);
  // Override the rendered layout on gateway pages; horizontal nav has no gateway destinations.
  const isHorizontal =
    settings.themeLayout === "horizontal" && !isGatewayPath(pathname);

  const isMini = settings.themeLayout === "mini";
  const compactShell =
    !lgUp &&
    !isHorizontal &&
    pathname.startsWith(COMPACT_SHELL_PREFIX) &&
    !(omegaEnabled && isAgentInfrastructurePath(pathname));

  let navComponent;
  if (narrow || compactShell) {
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

  const mainRegion = (
    <Main
      id="main-content"
      tabIndex={-1}
      sx={
        compactShell
          ? { flex: 1, height: "auto", minWidth: 0 }
          : lgUp
            ? undefined
            : { height: `calc(100vh - ${PHONE_BAR_HEIGHT}px)` }
      }
    >
      {/* Skip to content lands here, past the 48px bar, so the next Tab
          reaches the page and not the bar's Open navigation. */}
      <Box
        id={MAIN_CONTENT_START_ID}
        tabIndex={-1}
        sx={{ height: 0, flexShrink: 0, outline: "none" }}
      />
      {/* Notices scroll with the page: above this region, whose height is the
          window's, they would push its end out of reach. */}
      <TwoFactorBanner />
      <HostUpdateNotice />
      <PaymentNotice />
      {children}
    </Main>
  );

  return (
    <LocalizationProvider>
      <GatewayNavigationFocus pathname={pathname}>
        <SkipLink />
        {/* Below md the sidebar is a drawer with the product switcher beside the menu button.
            On phone widths (< sm) where FalconAIFab is hidden so it never overlaps footer
            actions, the Chat launcher moves into the header's end slot. */}
        {!lgUp && (
          <OmegaMobileBar
            onOpenNav={nav.onTrue}
            navOpen={nav.value}
            navControls="dashboard-navigation"
            end={
              falconAllowed &&
              !onHub &&
              !inSkills &&
              !onChatPage &&
              !falconOpen ? (
                <IconButton
                  data-testid="falcon-mobile-header-btn"
                  aria-label="Chat"
                  size="small"
                  onClick={() => toggleFalcon?.()}
                  sx={{
                    display: { xs: "inline-flex", sm: "none" },
                    bgcolor: "primary.main",
                    color: "primary.contrastText",
                    "&:hover": { bgcolor: "primary.dark" },
                  }}
                >
                  <FalconIcon size={18} />
                </IconButton>
              ) : null
            }
          />
        )}
        <NoWorkspaceAccessBanner />
        {!isPrototypeMode() && <CreateWorkspaceModal />}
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
              fontSize={11}
              fontWeight="fontWeightSemiBold"
              color="status.warning.onSolid"
            >
              🚨 You are in SOS Mode, and have access to user account please be
              careful and avoid making any drastic changes 🚨
            </Typography>
          </Box>
        </ShowComponent>
        {compactShell ? (
          <Box
            data-shell="compact"
            sx={{
              display: "flex",
              flexDirection: "column",
              height: `calc(100vh - ${PHONE_BAR_HEIGHT}px)`,
              minWidth: 0,
              backgroundColor: "background.paper",
            }}
          >
            {navComponent}
            {mainRegion}
            {falconAllowed && falconMounted && !onChatPage && (
              <Suspense fallback={null}>
                <FalconAISidebar variant="overlay" />
              </Suspense>
            )}
          </Box>
        ) : (
          <Box sx={boxStyles}>
            {navComponent}
            {/* The phone bar sits above the scrolling panel; the panel fills the frame under it. */}
            {mainRegion}
            {falconAllowed && !onHub && falconMounted && !onChatPage && (
              <Suspense fallback={null}>
                <FalconAISidebar />
              </Suspense>
            )}
          </Box>
        )}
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
        <OneViewStyles />
        <LegacyParamScrub />
        {hostsReady && (
          <>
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
          </>
        )}
        <RerunHostMount />
        <AddDataSheetHost />
      </GatewayNavigationFocus>
    </LocalizationProvider>
  );
}

DashboardLayout.propTypes = {
  children: PropTypes.node,
};
