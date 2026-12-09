import React from "react";
import PropTypes from "prop-types";
import { renderHook } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { paths } from "src/routes/paths";
import { useNavData } from "../config-navigation";

beforeEach(() =>
  setLaunchOverrideForTest({ launch: true, showUnreleased: false }),
);
afterEach(() => setLaunchOverrideForTest(null));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { organization_role: "Owner" } }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: null }),
}));
vi.mock("src/sections/gateway/models/hooks/useManagedModels", () => ({
  useManagedModelsStatus: () => ({}),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: true, isCloud: false, isEE: false }),
}));

function Providers({ children }) {
  const [client] = React.useState(
    () => new QueryClient({ defaultOptions: { queries: { retry: false } } }),
  );
  return (
    <QueryClientProvider client={client}>
      <MemoryRouter>{children}</MemoryRouter>
    </QueryClientProvider>
  );
}
Providers.propTypes = { children: PropTypes.node };

// The identity of a nav icon: an Iconify name, a gateway glyph, or an SVG src.
const iconKey = (icon) => {
  const props = icon?.props ?? {};
  return props.icon ?? props["data-gateway-icon"] ?? props.src ?? null;
};

const flatten = (items = []) =>
  items.flatMap((item) => [item, ...flatten(item.children)]);

const sections = () =>
  renderHook(() => useNavData(), { wrapper: Providers }).result.current;

describe("nav icons", () => {
  it("gives no two items in one nav group the same icon", () => {
    const clashes = [];
    sections().forEach((section) => {
      const seen = new Map();
      flatten(section.items).forEach((item) => {
        const key = iconKey(item.icon);
        if (!key) return;
        if (seen.has(key)) clashes.push(`${seen.get(key)} / ${item.title}`);
        else seen.set(key, item.title);
      });
    });
    expect(clashes).toEqual([]);
  });

  it("draws Dashboards, Connectors and Models with three different icons", () => {
    const all = sections().flatMap((s) => flatten(s.items));
    const keyFor = (predicate) => iconKey(all.find(predicate).icon);
    const keys = [
      keyFor((i) => i.path === paths.dashboard.dashboards.root),
      keyFor((i) => i.path === paths.dashboard.gateway.integrations),
      keyFor((i) => i.path === paths.dashboard.gateway.models),
    ];
    expect(keys.every(Boolean)).toBe(true);
    expect(new Set(keys).size).toBe(3);
  });

  it("does not draw Dashboards with the Datasets icon", () => {
    const all = sections().flatMap((s) => flatten(s.items));
    const keyFor = (path) => iconKey(all.find((i) => i.path === path).icon);
    expect(keyFor(paths.dashboard.dashboards.root)).not.toBe(
      keyFor(paths.dashboard.develop),
    );
  });
});
