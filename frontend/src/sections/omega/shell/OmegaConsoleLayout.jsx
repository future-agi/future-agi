import React, { Suspense, lazy, useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Stack from "@mui/material/Stack";

import { useAuthContext } from "src/auth/hooks";
import PaymentNotice from "src/components/payment-notice/PaymentNotice";
import TwoFactorBanner from "src/components/two-factor-enforcement/TwoFactorBanner";
import SosModeBanner from "src/layouts/dashboard/sos-mode-banner";
import { usePathname } from "src/routes/hooks";
import PaletteBoundary from "src/sections/common/CommandPalette/PaletteBoundary";
import { useShortcutStore } from "src/sections/common/ux/useShortcuts";

import ProductSwitcher from "./ProductSwitcher";
import { OmegaConsoleChromeContext } from "./console-chrome";
import {
  CONSOLE_ACCESS,
  isConsoleClosed,
  useConsoleAccess,
} from "./omega-access";
import { rememberLastProductForPath } from "./products";
import { OMEGA_PRODUCT, PRODUCT_STATUS } from "./rollout";
import { useOmegaProductStatus } from "./useOmegaProducts";

// The app's one command palette, mounted once for every state of the Console
// tab (frame, viewer panel, loading screen); loaded after the page paints, in
// its own chunk. The frame keeps only the bridge to it.
const ConsolePaletteHost = lazy(
  () => import("src/sections/common/CommandPalette/ConsolePaletteHost"),
);

// /dashboard/console/*: a full-width page with no Future AGI sidebar. It has
// no minimum width, so it works at 390 px. It keeps the host's account-level
// banners (failed payment, 2FA enforcement overlay, SOS mode); it does not fire the dashboard
// page-view event, which lane embed-host owns for framed pages.
export default function OmegaConsoleLayout({ children }) {
  const { user } = useAuthContext() || {};
  const pathname = usePathname();
  const consoleStatus = useOmegaProductStatus(OMEGA_PRODUCT.CONSOLE);
  const { access: consoleAccess } = useConsoleAccess();
  const [frameShown, setFrameShown] = useState(false);
  const chrome = useMemo(() => ({ frameShown, setFrameShown }), [frameShown]);

  // Record Omega Console as the user's last-opened section only when the
  // Console is admitted and actually open (never when paused, unavailable, off,
  // or closed to a Viewer/Operator).
  const consoleOpen =
    consoleStatus === PRODUCT_STATUS.ADMITTED &&
    !isConsoleClosed(consoleAccess) &&
    (consoleAccess === CONSOLE_ACCESS.ALLOWED || frameShown);

  useEffect(() => {
    if (!consoleOpen) return;
    rememberLastProductForPath(user?.id, pathname, { consoleOpen: true });
  }, [consoleOpen, pathname, user?.id]);

  // Leaving the tab with the palette open (browser Back) must not leave it
  // marked open: no other page may mount a palette to close it, and while it
  // counts as open every page shortcut stays off.
  useEffect(() => () => useShortcutStore.getState().setPaletteOpen(false), []);

  return (
    <OmegaConsoleChromeContext.Provider value={chrome}>
      <SosModeBanner />
      {/* As tall as the window, and the page never scrolls: a notice above the
          Console stands inside this column and takes its height from the
          Console, never beside it. */}
      <Box
        data-testid="omega-console-layout"
        data-frame-shown={frameShown ? "true" : "false"}
        sx={{
          height: "100vh",
          // Less a phone browser's own bars.
          "@supports (height: 100dvh)": { height: "100dvh" },
          width: 1,
          minWidth: 0,
          display: "flex",
          flexDirection: "column",
          backgroundColor: "background.paper",
          overflow: "hidden",
        }}
      >
        <TwoFactorBanner />
        {!frameShown && (
          <Stack
            direction="row"
            alignItems="center"
            data-testid="omega-console-bar"
            sx={{
              flexShrink: 0,
              height: 48,
              px: 1,
              borderBottom: (theme) => `1px solid ${theme.palette.divider}`,
            }}
          >
            <ProductSwitcher sx={{ ml: 0 }} />
          </Stack>
        )}
        <PaymentNotice />
        <Box
          component="main"
          sx={{
            flex: 1,
            minHeight: 0,
            display: "flex",
            flexDirection: "column",
            overflow: "auto",
          }}
        >
          {children}
        </Box>
      </Box>
      <PaletteBoundary>
        <Suspense fallback={null}>
          <ConsolePaletteHost />
        </Suspense>
      </PaletteBoundary>
    </OmegaConsoleChromeContext.Provider>
  );
}

OmegaConsoleLayout.propTypes = {
  children: PropTypes.node,
};
