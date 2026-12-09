import React from "react";
import { MemoryRouter } from "react-router-dom";
import { render } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import NavVertical from "../nav-vertical";
import NavMini from "../nav-mini";
import {
  rolloutQueryClient,
  capabilitiesAnswer,
} from "src/sections/omega/shell/__tests__/rollout-fixtures";
import { CAPABILITIES_QUERY_KEY } from "src/hooks/useCapabilities";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";

// With VITE_OMEGA_CONSOLE unset, the Future AGI sidebar must render exactly as
// it does on the line the Omega shell sits on. The snapshot in __snapshots__
// was first recorded against an export of omega/integration 28b805bc8; at the
// round 7 merge it was re-recorded against an export of the gateway UI v2 head
// 213abb82d0 (the AI Gateway switcher and rail) with dev's d469318d0 applied
// (no Personas entry), the two changes that line brings, with this file's
// rollout client replaced by an empty QueryClient (the flag is unset). On the
// c2.6 review line (head-55, 878f9905ad) it was re-recorded for three product
// changes to the unflagged sidebar, with the same nav entries and paths:
// 496bf91e21 (the Main navigation landmark), 64303bec47 (the Sidebar landmark,
// the mini rail's Future AGI home link and its Expand sidebar and Back to app
// buttons, "Workspace settings") and the design system pass b9c482fe76, merged in a390b39cfb (the
// Falcon AI entry labeled "Chat", sentence-case group labels, the logo
// gradient and spacing). On c2.6 staging head-78 (2d1a888cac) it was
// re-recorded for one added entry and nothing else: "Models" at the end of
// Build, linking /dashboard/gateway/models (the AI Gateway model catalog)
// with the AI Gateway mark. That one row was merged into each of the four
// recorded snapshots after Keys; the rest of each is unchanged. On the c2.6
// release source (88a2dce467) it was re-recorded, on a full install, for the
// Settings panel fix and nothing else: the Home section, the app navigation,
// Resources and the (hidden) Settings panel now sit in one positioned box
// below the workspace switcher, the box the panel is sized to, so on Settings
// pages it no longer lies over the brand row and the switcher. Home takes the
// header's 4px gap as its own top padding, and the panel's list scrolls. In
// each snapshot that adds the box (the header now ends before it; in the rail
// the panel moves into it from beside the scroller), changes the class of the
// Home nav and of the panel's list box, and changes nothing else. It was
// re-recorded once more for two sidebar fixes and nothing else: in the
// vertical nav each title's text sits in its own span inside the title box,
// which ends a long name (a workspace in Settings) in an ellipsis (the title
// box's class changes, the active one's too), and the pricing entry reads
// "Plans & pricing" like its page (the rail link's aria-label too).
// It was re-recorded again for the Settings menu's sentence-case labels and
// nothing else: "Usage summary", "AI providers", "Falcon AI connectors",
// "MCP server" and "Org settings" replace the title-case names in each
// snapshot. It was re-recorded for the datasets entry and nothing else: it
// reads "Datasets", as its page does, in each snapshot (the rail link's
// aria-label too). It was re-recorded for the command palette's own button
// and nothing else: "Search commands" under the workspace switcher in the
// vertical nav, and the same button as an icon under the switcher in the
// rail, each with its tooltip's key in aria-keyshortcuts. It was edited by
// hand for the Connectors row and nothing else: in each vertical snapshot
// that row ends in a quieter "AI Gateway" line (an aria-hidden span after the
// title box), the product it opens; the mini snapshots are unchanged.
// It was re-recorded for one added entry and nothing else: "API keys" in
// the Settings panel's Organization group, between "Members" and "MCP
// server", linking /dashboard/keys (the page the Keys entry opens); each
// snapshot only gains that one link.
// Any change the Omega shell leaks into the unflagged sidebar still fails here.
// This file deliberately imports only modules that exist at that export.

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: {
      id: "u1",
      role: "Owner",
      organization_role: "Owner",
      getStartedCompleted: true,
      ws_enabled: false,
    },
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: null }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({
    isOSS: false,
    isCloud: true,
    isEE: false,
    isLoading: false,
  }),
}));
vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => ({ data: [] }),
  useWorkspaceFromList: () => ({ workspace: null }),
}));
vi.mock("src/utils/Mixpanel", () => {
  const names = new Proxy({}, { get: (_, key) => String(key) });
  return { trackEvent: () => {}, Events: names, PropertyName: names };
});
vi.mock("src/layouts/dashboard/WorkspaceSwitcher/WorkspaceSwitcher", () => ({
  default: () => <div data-testid="workspace-switcher" />,
}));
vi.mock("src/components/settings", () => ({
  useSettingsContext: () => ({ themeLayout: "vertical", onUpdate: () => {} }),
}));

const theme = createTheme({ palette: palette("light"), typography });

function installDesktopViewport() {
  window.matchMedia = (query) => {
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    const width = 1280;
    let matches = Boolean(min || max);
    if (min && width < Number(min[1])) matches = false;
    if (max && width > Number(max[1])) matches = false;
    return {
      matches,
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    };
  };
}

function renderNav(Nav, path) {
  // The nav reads the Omega rollout answer from the capabilities query; with
  // the flag unset it must not change the sidebar (the baseline below).
  const client = rolloutQueryClient();
  const capabilities = capabilitiesAnswer();
  // The pinned host snapshot includes Falcon. Model that deployment explicitly;
  // denied/loading/error capabilities are covered by the navigation gate tests.
  client.setQueryData(CAPABILITIES_QUERY_KEY, {
    data: {
      ...capabilities,
      features: { ...capabilities.features, falcon_ai: { allowed: true } },
    },
  });
  return render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <ThemeProvider theme={theme}>
          <MemoryRouter initialEntries={[path]}>
            <Nav openNav={false} onCloseNav={() => {}} />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

describe("Future AGI sidebar with VITE_OMEGA_CONSOLE unset", () => {
  const originalMatchMedia = window.matchMedia;
  beforeAll(() => {
    vi.stubEnv("VITE_OMEGA_CONSOLE", "");
    // Snapshot the merged launch sidebar with unclaimed surfaces hidden.
    setLaunchOverrideForTest({ launch: true, showUnreleased: false });
    installDesktopViewport();
  });
  afterAll(() => {
    vi.unstubAllEnvs();
    setLaunchOverrideForTest(null);
    window.matchMedia = originalMatchMedia;
  });

  it.each(["/dashboard/develop", "/dashboard/observe"])(
    "vertical nav at %s matches the line baseline",
    (path) => {
      const { container } = renderNav(NavVertical, path);
      expect(container.innerHTML).toMatchSnapshot();
    },
  );

  it.each(["/dashboard/develop", "/dashboard/observe"])(
    "mini nav at %s matches the line baseline",
    (path) => {
      const { container } = renderNav(NavMini, path);
      expect(container.innerHTML).toMatchSnapshot();
    },
  );
});
