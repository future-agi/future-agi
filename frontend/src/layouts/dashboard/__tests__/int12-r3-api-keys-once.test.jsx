import React from "react";
import { MemoryRouter } from "react-router-dom";
import { render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { resetGatewayProbe } from "src/sections/omega/shell/gatewayProbe";
import {
  ShellTestProviders,
  ensureWebStorage,
  installViewport,
} from "src/sections/omega/shell/__tests__/test-providers";
import { gatewayRailGroups } from "src/sections/gateway/shell/gateway-rail";

import NavVertical from "../nav-vertical";

// "API keys" names one sidebar row: the Settings page for personal keys
// (/dashboard/settings/keys). The Build group's row for the same key list is
// "Keys" (/dashboard/keys), and an old /dashboard/settings/api_keys link
// lights that Build row. The AI Gateway rail names its own keys
// "Gateway keys", the keys apps use to call the gateway.

vi.mock("src/auth/guard", () => ({
  AuthGuard: ({ children }) => children,
}));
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

function renderNav(path) {
  render(
    <ShellTestProviders>
      <MemoryRouter initialEntries={[path]}>
        <NavVertical openNav={false} onCloseNav={() => {}} />
      </MemoryRouter>
    </ShellTestProviders>,
  );
}

describe("API keys in the sidebar", () => {
  beforeEach(() => {
    resetGatewayProbe();
    ensureWebStorage();
    installViewport(1280);
  });
  afterEach(() => {
    resetGatewayProbe();
  });

  it.each(["/dashboard/settings/api_keys", "/dashboard/settings/mcp-server"])(
    "an Owner with Settings open at %s sees Keys only in Build (no duplicate API keys in Settings)",
    (path) => {
      renderNav(path);
      const links = screen.queryAllByRole("link", {
        name: /^api keys$/i,
      });
      expect(links).toHaveLength(0);
      const keys = screen.queryAllByRole("link", { name: /^keys$/i });
      expect(keys).toHaveLength(1);
      expect(keys[0].getAttribute("href")).toBe("/dashboard/keys");
    },
  );

  it("lights the Build Keys row when an old settings key link is opened", () => {
    renderNav("/dashboard/settings/api_keys");
    const keys = screen.getByRole("link", { name: "Keys" });
    expect(keys.getAttribute("aria-current")).toBe("page");
    expect(screen.queryByRole("link", { name: "API keys" })).toBeNull();
  });

  it("names the AI Gateway rail row Gateway keys", () => {
    const items = gatewayRailGroups({ integrations: true }).flatMap(
      (group) => group.items,
    );
    expect(items.filter((item) => /api keys/i.test(item.title))).toEqual([]);
    expect(items).toContainEqual(
      expect.objectContaining({
        title: "Gateway keys",
        path: "/dashboard/gateway/keys",
      }),
    );
  });

  it("still finds Gateway keys when searching the rail for API keys", () => {
    const keys = gatewayRailGroups({ integrations: true })
      .flatMap((group) => group.items)
      .find((item) => item.path === "/dashboard/gateway/keys");
    expect(keys.aliases).toEqual(expect.arrayContaining(["API keys"]));
  });
});
