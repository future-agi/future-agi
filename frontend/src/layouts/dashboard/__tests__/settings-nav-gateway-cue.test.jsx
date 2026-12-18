import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, renderHook, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";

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
  annotateGatewaySettingsItem,
  isGatewaySettingsPath,
  useNavSettingsData,
} from "../config-navigation";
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

    for (const item of [...navItems, ...layoutTabs]) {
      if (isGatewaySettingsPath(item.path)) {
        expect(
          item.info,
          `Gateway Settings item ${item.title} (${item.path}) is missing cue`,
        ).toBeTruthy();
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
