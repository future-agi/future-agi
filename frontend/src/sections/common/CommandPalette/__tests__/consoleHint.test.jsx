// The palette's Console links tell whoever may not open the Console what the
// product switcher tells them: a viewer, and an operator (OME-4107).
import React from "react";
import { cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import AppPageCommands, { APP_PAGES_SOURCE } from "../AppPageCommands";
import { useCommandStore } from "../commandRegistry";

const levels = vi.hoisted(() => ({ org: null, ws: null }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: levels.org }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ wsLevel: levels.ws, currentWorkspaceId: "ws-a" }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { role: "Member" } }),
}));
vi.mock("src/layouts/dashboard/config-navigation", () => ({
  useNavDashBoardData: () => [],
  useNavGatewayData: () => [],
  useNavSettingsData: () => [],
  useNavUpgradeData: () => [],
}));
vi.mock("src/layouts/dashboard/useShellNavData", () => ({
  useShellNavData: () => [],
}));
vi.mock("src/sections/omega/shell/flags", async (importOriginal) => ({
  ...(await importOriginal()),
  isOmegaConsoleEnabled: () => true,
}));
vi.mock("src/sections/omega/shell/useOmegaProducts", () => ({
  useOmegaProducts: () => ({ listed: () => true }),
}));

beforeEach(() => useCommandStore.setState({ sources: {} }));
afterEach(() => {
  cleanup();
  useCommandStore.setState({ sources: {} });
});

describe("the palette's links to the Console", () => {
  it.each([
    ["a workspace operator", { org: 3, ws: 2 }, "Ask an admin for access"],
    ["an organization operator", { org: 2, ws: 3 }, "Ask an admin for access"],
    ["a viewer", { org: 3, ws: 1 }, "Ask an admin for access"],
    ["a member", { org: 3, ws: 3 }, undefined],
  ])("for %s", (_, held, hint) => {
    Object.assign(levels, held);
    render(<AppPageCommands />);
    const { sources } = useCommandStore.getState();
    const links = sources[APP_PAGES_SOURCE].filter(({ id }) =>
      id.startsWith("go.console"),
    );
    expect(links.map((link) => link.hint)).toEqual([hint, hint]);
  });
});
