import { cleanup, fireEvent, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  CAPS_V2,
  fakeApi,
  renderSandboxes,
  sandboxView,
  settingsView,
} from "./helpers";
import { session, workspace } from "./session-mock";

const viewer = vi.hoisted(() => ({ isCloud: true, role: "Owner" }));
vi.mock("src/hooks/useDeploymentMode", async (importOriginal) => ({
  ...(await importOriginal()),
  useDeploymentMode: () => ({ isCloud: viewer.isCloud }),
}));
vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useSafeAuthContext: () => ({
    authenticated: false,
    user: { organization_role: viewer.role },
    role: viewer.role,
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { recoveryCapFor } = await import("../api/queries");
const { default: SandboxesListPage } = await import("../SandboxesListPage");
const { default: SandboxSettingsPage } = await import(
  "../settings/SandboxSettingsPage"
);

beforeEach(() => {
  Object.assign(viewer, { isCloud: true, role: "Owner" });
  delete workspace.currentWorkspaceRole;
});

const PLANS = "/dashboard/settings/pricing";
const running = (count) =>
  Array.from({ length: count }, (_, n) =>
    sandboxView({ id: `sbx_${String(n).padStart(24, "0")}`, name: `s${n}` }),
  );
const capsOf = (max, by, more) => ({
  ...CAPS_V2,
  maxActiveSandboxes: max,
  limitedBy: by,
  ...more,
});
const openList = async (sandboxes, caps) => {
  const list = vi.fn(async () => ({ sandboxes, caps }));
  renderSandboxes(<SandboxesListPage />, { api: fakeApi({ list }) });
  return screen.findByTestId("new-sandbox");
};
const line = () => screen.queryByTestId("sandboxes-active-count")?.textContent;

const member = { settings: { canEdit: false } };
const owner = { settings: { canEdit: true } };

describe("How many sandboxes can run at once", () => {
  it("is said before the form is opened, also when there is none", async () => {
    expect(await openList([], capsOf(10, "server"))).toBeEnabled();
    expect(line()).toBe("This workspace can run 10 at once.");
  });

  it("comes with the plan that sets it, and the way to the plans", async () => {
    await openList(running(2), capsOf(25, "plan"));
    expect(line()).toBe(
      "You can see 2 running sandboxes. Your plan allows 25 at once, in all workspaces of your organization together. See plans",
    );
    expect(screen.getByTestId("sandboxes-see-plans")).toHaveAttribute(
      "href",
      PLANS,
    );
  });

  it.each([
    ["a member", { role: "Member" }, member],
    ["the owner of a server of one's own", { isCloud: false }, owner],
  ])("offers no way to the plans to %s", async (_who, change, may) => {
    Object.assign(viewer, change);
    await openList(running(5), capsOf(5, "plan", may));
    expect(line()).toMatch(/Your plan allows 5 at once/);
    expect(screen.queryByTestId("sandboxes-see-plans")).toBeNull();
    expect(screen.queryByTestId("sandboxes-at-cap-plans")).toBeNull();
    // An owner is not told to look for one.
    expect(
      /An owner or admin can change the plan\./.test(
        screen.getByTestId("sandboxes-at-cap").textContent,
      ),
    ).toBe(may === member);
  });

  it("offers no way to a page that refuses its reader", async () => {
    // The guard of the plans page does not read the current workspace's role.
    viewer.role = "Member";
    workspace.currentWorkspaceRole = "workspace_admin";
    await openList(running(5), capsOf(5, "plan"));
    expect(screen.getByTestId("sandboxes-at-cap")).toBeInTheDocument();
    expect(screen.queryByTestId("sandboxes-see-plans")).toBeNull();
    expect(screen.queryByTestId("sandboxes-at-cap-plans")).toBeNull();
  });

  it("does not say whether the plan counts agent runs", async () => {
    const run = sandboxView({ id: "run_1", origin: "agent_run" });
    await openList([...running(1), run], capsOf(25, "plan"));
    expect(line()).toMatch(
      /^You can see 1 running sandbox, agent runs not counted \(1\)\. Your plan/,
    );
  });

  it("names the workspace's own setting", async () => {
    await openList(running(1), capsOf(3, "workspace"));
    expect(line()).toBe(
      "You can see 1 running sandbox. This workspace can run 3 at once, by its own setting.",
    );
  });

  it("tells a member that others fill the workspace, before the form is opened", async () => {
    const full = capsOf(10, "server", { activeSandboxes: 10, ...member });
    const button = await openList(running(1), full);
    expect(line()).toBe(
      "You can see 1 running sandbox. This workspace can run 10 at once. 10 are running now.",
    );
    expect(button).toBeDisabled();
    expect(screen.getByTestId("sandboxes-at-cap")).toHaveTextContent(
      "This workspace is at its limit of 10 running sandboxes. Hibernate or delete one of yours, or ask an owner or admin to stop another.",
    );
  });

  it("does not send a member who runs none to hibernate one", async () => {
    await openList(
      [],
      capsOf(2, "workspace", { activeSandboxes: 2, ...member }),
    );
    expect(screen.getByTestId("new-sandbox")).toBeDisabled();
    expect(screen.getByTestId("sandboxes-at-cap")).toHaveTextContent(
      "This workspace is at its limit of 2 running sandboxes. None of them is yours: ask an owner or admin to stop one.",
    );
  });

  const inPlan = "in all workspaces of your organization together.";
  it.each([
    [
      "an owner with some here",
      2,
      owner,
      "Some of them run in other workspaces of your organization. Hibernate or delete one there or here.",
    ],
    [
      "an owner with none here",
      0,
      owner,
      "They run in other workspaces of your organization. Hibernate or delete one there.",
    ],
    [
      "a member",
      1,
      member,
      "Some of them can run in other workspaces of your organization. Hibernate or delete one there or here, or ask an owner or admin to stop one.",
    ],
  ])(
    "does not say whose they are when a plan counts other workspaces too: %s",
    async (_who, here, may, then) => {
      await openList(
        running(here),
        capsOf(5, "plan", { activeSandboxes: 5, ...may }),
      );
      const notice = screen.getByTestId("sandboxes-at-cap");
      expect(notice).toHaveTextContent(
        `You are at the limit of your plan: 5 running sandboxes, ${inPlan} ${then}`,
      );
      expect(notice).not.toHaveTextContent(/yours/);
      if (may === owner) expect(notice).not.toHaveTextContent(/ask an owner/);
    },
  );

  it("sends no owner to an owner while another one is just starting", async () => {
    await openList(
      running(1),
      capsOf(2, "server", { activeSandboxes: 2, ...owner }),
    );
    expect(screen.getByTestId("sandboxes-at-cap")).toHaveTextContent(
      "This workspace is at its limit of 2 running sandboxes. Hibernate or delete one to start another; hibernated and paused sandboxes don't count.",
    );
  });

  it("tells whoever may only look about the role, not to hibernate one", async () => {
    const role =
      "Your role in this workspace is viewer. A viewer can look at sandboxes, but not create, use or change them. Ask an owner or admin for another role.";
    await openList(
      [],
      capsOf(2, "workspace", {
        activeSandboxes: 2,
        ...member,
        createRefusal: { field: "role", code: "role_forbidden", reason: role },
      }),
    );
    const notice = screen.getByTestId("sandboxes-at-cap");
    expect(notice.textContent).toBe(
      `This workspace is at its limit of 2 running sandboxes. ${role}`,
    );
  });

  it("says how many run while there is room, and nothing new when all can be seen", async () => {
    expect(
      await openList(running(1), capsOf(10, "server", { activeSandboxes: 4 })),
    ).toBeEnabled();
    expect(line()).toMatch(/at once\. 4 are running now\.$/);
    cleanup();
    await openList(running(4), capsOf(10, "server", { activeSandboxes: 4 }));
    expect(line()).toBe(
      "You can see 4 running sandboxes. This workspace can run 10 at once.",
    );
  });

  it("is not a number when the server does not say who sets it", async () => {
    const button = await openList(running(11), capsOf(10, undefined));
    expect(line()).toBe("You can see 11 running sandboxes.");
    expect(button).toBeEnabled();
    expect(screen.queryByTestId("sandboxes-at-cap")).toBeNull();
  });

  it("is not mentioned at all there while no sandbox runs", async () => {
    await openList([], capsOf(10, undefined));
    expect(line()).toBeUndefined();
  });

  it("is reached at the plan's number, not at ten", async () => {
    expect(await openList(running(12), capsOf(25, "plan"))).toBeEnabled();
  });

  it("leads to the plans once a plan's number is reached", async () => {
    expect(await openList(running(5), capsOf(5, "plan"))).toBeDisabled();
    const notice = screen.getByTestId("sandboxes-at-cap");
    expect(notice).toHaveTextContent(
      "You are at the limit of your plan: 5 running sandboxes, in all workspaces of your organization together. Hibernate or delete one to start another; hibernated and paused sandboxes don't count.",
    );
    expect(notice).not.toHaveTextContent("Settings");
    expect(screen.getByTestId("sandboxes-at-cap-plans")).toHaveAttribute(
      "href",
      PLANS,
    );
  });

  it("is known when the plan allows none", async () => {
    expect(await openList([], capsOf(0, "plan"))).toBeDisabled();
    expect(line()).toBe("Your plan allows no running sandboxes. See plans");
    const notice = screen.getByTestId("sandboxes-at-cap");
    expect(notice).toHaveTextContent(
      /^Your plan allows no running sandboxes\./,
    );
    // Nothing here to hibernate or delete.
    expect(notice).not.toHaveTextContent("Hibernate");
    expect(screen.getByTestId("sandboxes-at-cap-plans")).toHaveAttribute(
      "href",
      PLANS,
    );
  });

  it("offers nothing to change where the server sets it", async () => {
    await openList(running(2), capsOf(2, "server"));
    const notice = screen.getByTestId("sandboxes-at-cap");
    expect(notice.querySelector("a, button")).toBeNull();
    expect(notice).not.toHaveTextContent(/admin|plan/);
  });

  it("holds back no recovery while it is not known", () => {
    const cap = (caps) => recoveryCapFor({ sandboxes: running(3), caps });
    expect(cap(capsOf(3, "plan")).maxActiveSandboxes).toBe(3);
    expect(cap(capsOf(3, undefined)).maxActiveSandboxes).toBeGreaterThan(1e6);
    expect(cap(capsOf(undefined, undefined)).maxActiveSandboxes).toBeNull();
  });
});

describe("The limit of running sandboxes in Settings", () => {
  const openSettings = async (max, by, settings = {}) => {
    const view = settingsView({ settings, caps: capsOf(max, by) });
    Object.assign(view.operator, { maxActivePerWorkspace: max, limitedBy: by });
    const api = fakeApi({
      settings: vi.fn(async () => view),
      saveSettings: vi.fn(async (body) => ({ ...view, settings: body })),
    });
    renderSandboxes(<SandboxSettingsPage />, { api });
    const field = await screen.findByTestId("settings-max-active");
    const box = field.closest(".MuiFormControl-root");
    const type = (value) => fireEvent.change(field, { target: { value } });
    return { api, field, box, type };
  };
  const save = async (api) => {
    fireEvent.click(screen.getByTestId("sandbox-settings-save"));
    await vi.waitFor(() => expect(api.saveSettings).toHaveBeenCalled());
    return api.saveSettings.mock.calls[0][0];
  };

  it("goes up to what the plan allows, and says so", async () => {
    const { api, field, box, type } = await openSettings(25, "plan");
    expect(field).toHaveValue(25);
    expect(box).toHaveTextContent(
      "Up to 25, which is what your plan allows in all workspaces of your organization together. See plans",
    );
    expect(screen.getByTestId("settings-see-plans")).toHaveAttribute(
      "href",
      PLANS,
    );
    type("26");
    expect(box).toHaveTextContent("A whole number from 1 to 25");
    type("20");
    expect(await save(api)).toMatchObject({ maxActive: 20 });
  });

  it("stays empty, and is left to the server, while it is not known", async () => {
    const { api, field, box, type } = await openSettings(10, undefined);
    expect(field).toHaveValue(null);
    expect(field).not.toHaveAttribute("max");
    expect(box).toHaveTextContent(
      "Empty: this workspace sets no limit of its own.",
    );
    expect(box).not.toHaveTextContent("10");
    type("0");
    expect(box).toHaveTextContent("A whole number, 1 or more");
    type("20");
    expect(await save(api)).toMatchObject({ maxActive: 20 });
  });

  it("says that the plan allows none", async () => {
    const { field, box } = await openSettings(0, "plan");
    expect(field).toHaveValue(null);
    expect(box).toHaveTextContent(
      "Your plan allows no running sandboxes. See plans",
    );
  });

  it.each([
    ["it is not known", 10, undefined],
    ["the plan allows none", 0, "plan"],
  ])(
    "is not saved by a change of something else while %s",
    async (_, ...is) => {
      const { api } = await openSettings(...is);
      fireEvent.click(screen.getByTestId("settings-template-browser"));
      expect(await save(api)).not.toHaveProperty("maxActive");
    },
  );
});
