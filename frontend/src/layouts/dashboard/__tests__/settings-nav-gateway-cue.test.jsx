import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, renderHook, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";

const mockAuth = {
  user: {
    organization_role: "Owner",
    ws_enabled: false,
  },
};

const mockDeployment = {
  isCloud: true,
};

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => mockAuth,
}));

vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => mockDeployment,
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: null,
    currentWorkspaceRole: null,
  }),
}));

vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => ({ workspaces: [] }),
  useWorkspaceFromList: () => ({ workspace: null }),
}));

vi.mock("src/sections/omega/shell/useEarlyAccess", () => ({
  hasRequestable: () => false,
  useEarlyAccess: () => ({ data: undefined }),
}));

vi.mock("src/api/hostUpdates/host-update-status", () => ({
  useHostUpdateAccess: () => ({ allowed: false }),
}));

vi.mock("src/routes/hooks", () => ({
  usePathname: () => "/dashboard/settings/usage-summary",
}));

vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: {},
  useFeatureAllowed: () => ({ allowed: false }),
  useFeatureDenied: () => ({ denied: false }),
  useOptionalFeatureDenied: () => false,
}));

vi.mock("src/hooks/useRestrictSimulateToEnvironments", () => ({
  useRestrictSimulateToEnvironments: () => false,
}));

vi.mock("src/sections/derived-metrics/useMetricsEnabled", () => ({
  useMetricsEnabled: () => ({ enabled: false }),
}));

vi.mock("src/sections/insights-hub/insightsHubFlag", () => ({
  useInsightsHubEnabled: () => false,
}));

import {
  AI_GATEWAY_CUE,
  OPENS_AI_GATEWAY_TEXT,
  SETTINGS_PATHS_OPENING_AI_GATEWAY,
  annotateGatewaySettingsItem,
  isGatewaySettingsPath,
  useNavSettingsData,
} from "../config-navigation";
import { NavSectionVertical } from "src/components/nav-section";
import SettingsLayout, {
  SettingsTabLabel,
  buildSettingsLayoutTabs,
} from "src/pages/dashboard/settings/SettingsLayout";

describe("Settings nav gateway cue & label alignment", () => {
  beforeEach(() => {
    mockAuth.user = {
      organization_role: "Owner",
      ws_enabled: false,
    };
    mockDeployment.isCloud = true;
  });

  it("ensures every Settings nav item pointing to a gateway path carries the In AI Gateway cue", () => {
    const { result } = renderHook(() => useNavSettingsData());
    const navItems = result.current.flatMap((section) => section.items || []);
    const layoutTabs = buildSettingsLayoutTabs({
      isOwner: true,
      isOwnerOrAdmin: true,
      isCloud: true,
    });

    const gatewayBound = [...navItems, ...layoutTabs].filter((item) =>
      isGatewaySettingsPath(item.path),
    );
    // Settings → Connectors redirects into AI Gateway, so the check is never
    // empty while that route stays a redirect.
    expect(gatewayBound.map((item) => item.path)).toContain(
      "/dashboard/settings/connectors",
    );

    for (const item of [...navItems, ...layoutTabs]) {
      if (isGatewaySettingsPath(item.path)) {
        expect(
          item.info,
          `Gateway Settings item ${item.title} (${item.path}) is missing cue`,
        ).toBeTruthy();
        expect(item.infoDescription).toBe(OPENS_AI_GATEWAY_TEXT);
        const { unmount } = render(<>{item.info}</>);
        const cue = screen.getByTestId("opens-ai-gateway-cue");
        expect(cue).toHaveTextContent(AI_GATEWAY_CUE);
        expect(cue).toHaveAttribute("title", OPENS_AI_GATEWAY_TEXT);
        unmount();
      } else {
        expect(item.info).toBeUndefined();
      }
    }
  });

  it("treats Settings paths that redirect into AI Gateway as gateway paths", () => {
    for (const path of SETTINGS_PATHS_OPENING_AI_GATEWAY) {
      expect(isGatewaySettingsPath(path)).toBe(true);
      expect(isGatewaySettingsPath(`${path}/`)).toBe(true);
      expect(isGatewaySettingsPath(`${path}?tab=mcp`)).toBe(true);
    }
    expect(isGatewaySettingsPath("/dashboard/settings/connectorsx")).toBe(
      false,
    );
    expect(isGatewaySettingsPath("/dashboard/settings/integrations")).toBe(
      false,
    );
    expect(isGatewaySettingsPath("/dashboard/settings/ai-providers")).toBe(
      false,
    );
    expect(isGatewaySettingsPath("/dashboard/settings/sandboxes")).toBe(false);
  });

  it("shows the cue and an accessible description on gateway-bound links in the Settings menu", () => {
    const { result } = renderHook(() => useNavSettingsData());
    render(
      <ThemeProvider theme={createTheme()}>
        <MemoryRouter initialEntries={["/dashboard/settings/profile-settings"]}>
          <NavSectionVertical data={result.current} label="Settings" />
        </MemoryRouter>
      </ThemeProvider>,
    );

    const connectors = screen.getByRole("link", { name: "Connectors" });
    expect(connectors).toHaveAttribute(
      "href",
      "/dashboard/settings/connectors",
    );
    expect(connectors).toHaveAccessibleName("Connectors");
    expect(connectors).toHaveAccessibleDescription(OPENS_AI_GATEWAY_TEXT);
    const cue = within(connectors).getByTestId("opens-ai-gateway-cue");
    expect(cue).toHaveTextContent(AI_GATEWAY_CUE);
    expect(cue).toBeVisible();

    // Settings pages that stay in Settings carry neither.
    for (const name of ["Integrations", "AI Providers", "Usage & Billing"]) {
      const link = screen.getByRole("link", { name });
      expect(link).not.toHaveAccessibleDescription(OPENS_AI_GATEWAY_TEXT);
      expect(
        within(link).queryByTestId("opens-ai-gateway-cue"),
      ).not.toBeInTheDocument();
    }
    expect(screen.getAllByTestId("opens-ai-gateway-cue")).toHaveLength(
      [...result.current.flatMap((s) => s.items || [])].filter((item) =>
        isGatewaySettingsPath(item.path),
      ).length,
    );
  });

  it("attaches and renders the In AI Gateway cue on gateway-bound Settings tabs in SettingsLayout", () => {
    const gatewayItems = [
      annotateGatewaySettingsItem({
        title: "AI providers (BYOK)",
        path: "/dashboard/gateway/providers",
      }),
      annotateGatewaySettingsItem({
        title: "Connectors & Integrations",
        path: "/dashboard/gateway/connectors",
      }),
    ];

    for (const tab of gatewayItems) {
      const { unmount } = render(<SettingsTabLabel tab={tab} />);
      expect(screen.getByText(tab.title)).toBeInTheDocument();
      const cue = screen.getByTestId("opens-ai-gateway-cue");
      expect(cue).toHaveTextContent("In AI Gateway");
      expect(cue).toHaveAttribute("title", "Opens AI Gateway");
      unmount();
    }
  });

  it("keeps Usage & Billing and Plans & Pricing labels aligned across Settings nav and SettingsLayout", () => {
    const { result } = renderHook(() => useNavSettingsData());
    const navTitles = result.current
      .flatMap((section) => section.items || [])
      .map((item) => item.title);
    const layoutTitles = buildSettingsLayoutTabs({
      isOwner: true,
      isOwnerOrAdmin: true,
      isCloud: true,
    }).map((tab) => tab.title);

    for (const titles of [navTitles, layoutTitles]) {
      expect(titles).toContain("Usage & Billing");
      expect(titles).toContain("Plans & Pricing");
      expect(titles).not.toContain("Usage Summary");
      expect(titles).not.toContain("Usage summary");
      expect(titles).not.toContain("Plans & pricing");
    }
  });

  it("renders SettingsLayout outlet cleanly", () => {
    render(
      <MemoryRouter initialEntries={["/dashboard/settings/usage-summary"]}>
        <Routes>
          <Route path="/dashboard/settings" element={<SettingsLayout />}>
            <Route
              path="usage-summary"
              element={<div data-testid="settings-child">Usage & Billing</div>}
            />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    expect(screen.getByTestId("settings-child")).toHaveTextContent(
      "Usage & Billing",
    );
  });
});
