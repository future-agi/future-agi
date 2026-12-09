import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { renderHook, act } from "@testing-library/react";

// Switching workspace ends in a hard reload. The reload must keep the user in
// the product they are in: from the AI Gateway it lands on the Gateway's home,
// from the Omega Console on the Console's home, and from Future AGI (or any
// unknown route) on /dashboard/develop as before.

const h = vi.hoisted(() => ({ post: vi.fn(), consoleOn: true }));

// FINAL gates the Omega Console behind its switch (flags.js): with it off,
// Console paths belong to Future AGI. These cases are about a deployment with
// the Console on; the flag-off cases below set it off.
vi.mock("src/sections/omega/shell/flags", async (importOriginal) => ({
  ...(await importOriginal()),
  isOmegaConsoleEnabled: () => h.consoleOn,
}));

vi.mock("src/utils/axios", () => ({
  default: {
    defaults: { headers: { common: {} } },
    get: vi.fn(),
    post: h.post,
  },
  endpoints: {
    workspaces: { list: "/workspaces/", switch: "/workspaces/switch/" },
    organizations: {},
  },
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: null, authenticated: false, loading: true }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-a", isReady: true }),
}));

import { WorkspaceProvider, useWorkspace } from "../WorkspaceContext";
import { workspaceSwitchTarget } from "../workspaceSwitchTarget";
import { workspaceSwitchLanding } from "src/layouts/dashboard/WorkspaceSwitcher/switchFocus";

const wrapper = ({ children }) => (
  <WorkspaceProvider>{children}</WorkspaceProvider>
);

const realLocation = window.location;
let assign;

function onPath(pathname) {
  assign = vi.fn();
  Object.defineProperty(window, "location", {
    configurable: true,
    writable: true,
    value: {
      assign,
      pathname,
      href: `http://localhost${pathname}`,
    },
  });
}

async function switchOn(pathname, ...landing) {
  onPath(pathname);
  const { result } = renderHook(() => useWorkspace(), { wrapper });
  await act(async () => {
    await result.current.switchWorkspace("ws-new", "ws-old", ...landing);
  });
  return assign;
}

beforeEach(() => {
  h.consoleOn = true;
  sessionStorage.clear();
  h.post.mockReset();
  h.post.mockResolvedValue({
    data: {
      workspace: { id: "ws-new", name: "New", display_name: "New" },
      user_role: "Owner",
    },
  });
});

afterEach(() => {
  Object.defineProperty(window, "location", {
    configurable: true,
    writable: true,
    value: realLocation,
  });
});

describe("switching workspace keeps the user in their product", () => {
  it("reloads on the AI Gateway home when switched from a Gateway page", async () => {
    const assigned = await switchOn("/dashboard/gateway/keys");
    expect(assigned).toHaveBeenCalledTimes(1);
    expect(assigned).toHaveBeenCalledWith("/dashboard/gateway");
  });

  it("reloads on the AI Gateway home when switched from the Gateway home", async () => {
    const assigned = await switchOn("/dashboard/gateway");
    expect(assigned).toHaveBeenCalledWith("/dashboard/gateway");
  });

  it("reloads on /dashboard/develop when switched from a Future AGI page", async () => {
    const assigned = await switchOn("/dashboard/observe");
    expect(assigned).toHaveBeenCalledTimes(1);
    expect(assigned).toHaveBeenCalledWith("/dashboard/develop");
  });

  it("reloads on the Omega Console home when switched from a Console page", async () => {
    const assigned = await switchOn("/dashboard/console/agents/abc");
    expect(assigned).toHaveBeenCalledWith("/dashboard/console");
  });
});

describe("the landing the switcher asks for", () => {
  it("reloads on the landing passed by the caller", async () => {
    const assigned = await switchOn("/dashboard/observe", "/dashboard/gateway");
    expect(assigned).toHaveBeenCalledTimes(1);
    expect(assigned).toHaveBeenCalledWith("/dashboard/gateway");
  });

  it.each([
    [undefined],
    [""],
    [null],
    ["dashboard/gateway"],
    ["//evil.example/x"],
    [42],
  ])(
    "falls back to the current product's home when the landing is %s",
    async (landing) => {
      const assigned = await switchOn("/dashboard/console/chats", landing);
      expect(assigned).toHaveBeenCalledWith("/dashboard/console");
    },
  );

  it("rethrows a failed switch so the switcher can clear its focus note", async () => {
    onPath("/dashboard/gateway/keys");
    h.post.mockRejectedValueOnce(new Error("nope"));
    const { result } = renderHook(() => useWorkspace(), { wrapper });
    await act(async () => {
      await expect(
        result.current.switchWorkspace(
          "ws-new",
          "ws-old",
          "/dashboard/gateway",
        ),
      ).rejects.toThrow("nope");
    });
    expect(assign).not.toHaveBeenCalled();
  });
});

describe("workspaceSwitchLanding uses the same mapping", () => {
  it.each([
    "/dashboard/gateway/guardrails/logs",
    "/dashboard/console/chats",
    "/dashboard/observe",
    "/somewhere/else",
    "",
    undefined,
  ])("agrees with workspaceSwitchTarget for %s", (pathname) => {
    expect(workspaceSwitchLanding(pathname)).toBe(
      workspaceSwitchTarget(pathname),
    );
  });
});

describe("workspaceSwitchTarget", () => {
  it.each([
    ["/dashboard/gateway/guardrails/logs", "/dashboard/gateway"],
    ["/dashboard/gateway", "/dashboard/gateway"],
    ["/dashboard/console", "/dashboard/console"],
    ["/dashboard/console/chats", "/dashboard/console"],
    ["/dashboard/develop/abc", "/dashboard/develop"],
    ["/dashboard/observe", "/dashboard/develop"],
    ["/dashboard/gatewayish", "/dashboard/develop"],
    ["/somewhere/else", "/dashboard/develop"],
    ["", "/dashboard/develop"],
    [undefined, "/dashboard/develop"],
  ])("sends %s to %s", (pathname, target) => {
    expect(workspaceSwitchTarget(pathname)).toBe(target);
  });
});

describe("with the Omega Console switched off", () => {
  beforeEach(() => {
    h.consoleOn = false;
  });

  it("reloads on /dashboard/develop when switched from a Console path", async () => {
    const assigned = await switchOn("/dashboard/console/agents/abc");
    expect(assigned).toHaveBeenCalledWith("/dashboard/develop");
  });

  it.each([
    ["/dashboard/console", "/dashboard/develop"],
    ["/dashboard/gateway/keys", "/dashboard/gateway"],
  ])("sends %s to %s", (pathname, target) => {
    expect(workspaceSwitchTarget(pathname)).toBe(target);
  });
});
