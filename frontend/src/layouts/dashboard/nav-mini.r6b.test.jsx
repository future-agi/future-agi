import React from "react";
import PropTypes from "prop-types";
import { MemoryRouter } from "react-router-dom";
import { cleanup, render, screen } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { button } from "src/theme/overrides/components/button";

import NavMini from "./nav-mini";
import {
  rolloutQueryClient,
  capabilitiesAnswer,
} from "src/sections/omega/shell/__tests__/rollout-fixtures";
import { CAPABILITIES_QUERY_KEY } from "src/hooks/useCapabilities";

// SHELL-CONTRACT-1122 section 1: the collapsed rail's head is the product
// switcher first, then the workspace switcher; there is no other row in it.
// The Expand sidebar toggle (32 x 32) sits below the head, outside it.

const layout = vi.hoisted(() => ({ themeLayout: "vertical", width: 1280 }));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: {
      id: "u1",
      role: "Owner",
      organization_role: "Owner",
      getStartedCompleted: false,
      ws_enabled: true,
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
  useWorkspaceFromList: (id) => ({
    workspace: id
      ? {
          id,
          name: "walk-ws",
          display_name: "Walk workspace",
          user_ws_level: 8,
        }
      : null,
  }),
}));
vi.mock("src/utils/Mixpanel", () => {
  const names = new Proxy({}, { get: (_, key) => String(key) });
  return { trackEvent: () => {}, Events: names, PropertyName: names };
});
// The switcher's own menu is covered by its keyboard and scope tests; here it
// stands in as a trigger that opens a menu, so the test can find and use it.
vi.mock(
  "src/layouts/dashboard/WorkspaceSwitcher/WorkspaceSwitcher",
  async () => {
    const { useState } = await import("react");
    const Switcher = ({ collapsed }) => {
      const [open, setOpen] = useState(false);
      return (
        <div data-collapsed={collapsed ? "yes" : "no"}>
          <div
            role="button"
            tabIndex={0}
            aria-label="Switch workspace"
            aria-expanded={open}
            data-testid="workspace-switcher"
            onClick={() => setOpen((v) => !v)}
            onKeyDown={(e) => {
              if (e.key === "Enter" || e.key === " ") {
                e.preventDefault();
                setOpen((v) => !v);
              }
            }}
          />
          {open && <div role="dialog" aria-label="Workspace and account" />}
        </div>
      );
    };
    Switcher.propTypes = { collapsed: PropTypes.bool };
    return { default: Switcher };
  },
);
vi.mock("src/components/settings", () => ({
  useSettingsContext: () => ({
    themeLayout: layout.themeLayout,
    onUpdate: () => {},
  }),
}));

const baseTheme = createTheme({ palette: palette("light"), typography });
const theme = createTheme(baseTheme, { components: button(baseTheme) });
const originalMatchMedia = window.matchMedia;

function installViewport(width) {
  window.matchMedia = (query) => {
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    const max = /max-width:\s*([\d.]+)px/.exec(query);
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

function renderNav(Nav, path, props = {}) {
  const client = rolloutQueryClient();
  const capabilities = capabilitiesAnswer();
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
            <Nav openNav={false} onCloseNav={() => {}} {...props} />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

afterEach(() => {
  cleanup();
  window.matchMedia = originalMatchMedia;
});

describe("collapsed rail head", () => {
  it("starts with the product switcher and keeps Expand sidebar out of it", () => {
    layout.themeLayout = "mini";
    installViewport(1280);
    renderNav(NavMini, "/dashboard/home");
    const product = document.querySelector(
      "[data-testid='omega-product-switcher'], [data-testid='omega-product-brand']",
    );
    expect(product).not.toBeNull();
    const workspace = screen.getByRole("button", { name: "Switch workspace" });
    let head = product.parentElement;
    while (head && !head.contains(workspace)) head = head.parentElement;
    expect(head).not.toBeNull();
    // The product switcher's row is the head's first row.
    expect(head.firstElementChild.contains(product)).toBe(true);
    const expand = screen.getByRole("button", { name: "Expand sidebar" });
    expect(head.contains(expand)).toBe(false);
    expect(
      workspace.compareDocumentPosition(expand) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(expand).toHaveStyle({ width: "32px", height: "32px" });
  });
});
