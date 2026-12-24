// The host half of the Console's workspace switcher (embed.workspaces.request,
// embed.workspaces, embed.workspace.switch, embed.workspace.switch.result):
// the Console draws the dropdown, this page lists the workspaces and performs
// Future AGI's own switch.
import React from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import ConsoleFramePage from "../ConsoleFramePage";

const h = vi.hoisted(() => ({
  switchWorkspace: null,
  fetchAll: null,
  orgRole: null,
  wsRole: null,
}));
vi.mock("../console-chrome-link", () => ({
  useConsoleChrome: () => ({ frameShown: false, setFrameShown: () => {} }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: null,
    currentOrganizationRole: h.orgRole,
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    wsLevel: null,
    currentWorkspaceRole: h.wsRole,
    currentWorkspaceId: "ws-a",
    switchWorkspace: h.switchWorkspace,
  }),
}));
vi.mock("src/api/workspaces/list", async (importOriginal) => ({
  ...(await importOriginal()),
  fetchAllWorkspaces: (...args) => h.fetchAll(...args),
}));

const ORIGIN = window.location.origin;
const DOC = "AAECAwQFBgcICQoLDA0ODw";
const HELLO = { type: "embed.hello", protocol: "omega-embed/1", doc: DOC };
const TOKEN = "omega_delegate_eyJ.console.sig";
const LIST = [
  {
    id: "ws-a",
    name: "alpha",
    display_name: "Alpha",
    user_ws_role: "Workspace Admin",
  },
  {
    id: "ws-b",
    name: "beta",
    display_name: "",
    user_ws_role: "Workspace Member",
  },
  {
    id: "ws-c",
    name: "gamma",
    display_name: "Gamma",
    user_ws_role: "Workspace Viewer",
  },
];

const renderPage = (path = "/dashboard/console/agents/a1") => {
  render(
    <HelmetProvider>
      <ThemeProvider theme={createTheme()}>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route
              path="/dashboard/console/*"
              element={
                <ConsoleFramePage
                  mintAssertion={vi.fn(async () => ({
                    token: TOKEN,
                    expiresAt: 0,
                  }))}
                />
              }
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </HelmetProvider>,
  );
  act(() => fireEvent.load(frame()));
};
const frame = () => screen.getByTestId("omega-embed-frame");
const spyOnFrame = () => {
  const posted = [];
  vi.spyOn(frame().contentWindow, "postMessage").mockImplementation(
    (message, targetOrigin) => posted.push({ message, targetOrigin }),
  );
  return posted;
};
const post = (data, { origin = ORIGIN, source } = {}) =>
  act(async () => {
    window.dispatchEvent(
      new MessageEvent("message", {
        data,
        origin,
        source: source === undefined ? frame().contentWindow : source,
      }),
    );
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
const GATE_READY = { type: "embed.gate", state: "ready", doc: DOC };
const connect = async () => {
  const posted = spyOnFrame();
  await post(HELLO);
  await post(GATE_READY);
  return posted;
};
// Several messages in one turn, the way the Console sends its asks 1-2 ms
// after its gate says ready: the page has not re-rendered in between, so it
// has not yet marked the frame connected when the asks arrive.
const postTogether = (...messages) =>
  act(async () => {
    for (const data of messages)
      window.dispatchEvent(
        new MessageEvent("message", {
          data,
          origin: ORIGIN,
          source: frame().contentWindow,
        }),
      );
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
const settle = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
const workspaceReplies = (posted) =>
  posted.filter(({ message }) => message.type.startsWith("embed.workspace"));

const REQUEST = { type: "embed.workspaces.request", version: 1 };
const SWITCH = {
  type: "embed.workspace.switch",
  version: 1,
  workspaceId: "ws-b",
  path: "/agents/a1",
};
const HOME = "/dashboard/console";

beforeEach(() => {
  h.orgRole = null;
  h.wsRole = "workspace_admin";
  h.switchWorkspace = vi.fn(async () => {});
  h.fetchAll = vi.fn(async () => LIST);
});
afterEach(() => vi.restoreAllMocks());

describe("Console frame: workspace list", () => {
  it("lists the workspaces, names as the switcher shows them, one current", async () => {
    renderPage();
    const posted = await connect();

    await post(REQUEST);

    const replies = workspaceReplies(posted);
    expect(replies).toEqual([
      {
        message: {
          type: "embed.workspaces",
          version: 1,
          items: [
            {
              id: "ws-a",
              name: "Alpha",
              role: "workspace_admin",
              current: true,
            },
            {
              id: "ws-b",
              name: "beta",
              role: "workspace_member",
              current: false,
            },
            {
              id: "ws-c",
              name: "Gamma",
              role: "workspace_viewer",
              current: false,
            },
          ],
        },
        targetOrigin: ORIGIN,
      },
    ]);
    expect(
      replies[0].message.items.filter((item) => item.current),
    ).toHaveLength(1);
  });

  it("gives an organization owner or admin that role in every workspace", async () => {
    h.orgRole = "Owner";
    // The server's list says "Workspace Admin" for them, in every workspace.
    h.fetchAll = vi.fn(async () =>
      LIST.map((row) => ({ ...row, user_ws_role: "Workspace Admin" })),
    );
    renderPage();
    const posted = await connect();

    await post(REQUEST);

    expect(
      workspaceReplies(posted)[0].message.items.map((item) => item.role),
    ).toEqual(["Owner", "Owner", "Owner"]);
  });

  it.each([
    ["a workspace admin", null, "workspace_admin"],
    ["an organization admin", "Admin", "Admin"],
  ])(
    "shows the new role of %s who became a member since the page loaded",
    async (_who, orgRole, wsRole) => {
      h.orgRole = orgRole;
      h.wsRole = wsRole;
      h.fetchAll = vi.fn(async () =>
        LIST.map((row) => ({ ...row, user_ws_role: "Workspace Member" })),
      );
      renderPage();
      const posted = await connect();

      await post(REQUEST);

      expect(
        workspaceReplies(posted)[0].message.items.map((item) => item.role),
      ).toEqual(["workspace_member", "workspace_member", "workspace_member"]);
    },
  );

  it("sends the list when the current workspace came twice in it", async () => {
    h.fetchAll = vi.fn(async () => [...LIST, LIST[0]]);
    renderPage();
    const posted = await connect();

    await post(REQUEST);

    expect(
      workspaceReplies(posted)[0].message.items.map((item) => [
        item.id,
        item.current,
      ]),
    ).toEqual([
      ["ws-a", true],
      ["ws-b", false],
      ["ws-c", false],
    ]);
  });

  // The Console refused the whole list, and so drew no workspace menu, for one
  // row with an empty role or a name over 120 characters. An older Console
  // still does, so no such row may leave this page.
  it("sends only rows that every Console version accepts", async () => {
    h.wsRole = null;
    h.fetchAll = vi.fn(async () => [
      { ...LIST[0], user_ws_role: "Workspace Member" },
      { ...LIST[1], user_ws_role: null },
      { ...LIST[2], user_ws_role: "Unknown", display_name: "n".repeat(255) },
      { ...LIST[1] },
      { id: "ws-d", name: "  two\nlines ", display_name: "  " },
      { id: "ws-e", name: null, display_name: null, user_ws_role: "x" },
      {
        id: "ws-f",
        name: `${"n".repeat(118)}😀 team`,
        user_ws_role: "r".repeat(60),
      },
      { id: "", name: "No id" },
    ]);
    renderPage();
    const posted = await connect();

    await post(REQUEST);

    const { items } = workspaceReplies(posted)[0].message;
    expect(items.map(({ id, name, role }) => [id, name, role])).toEqual([
      ["ws-a", "Alpha", "workspace_member"],
      ["ws-b", "beta", "unknown"],
      ["ws-c", `${"n".repeat(119)}…`, "unknown"],
      ["ws-d", "two lines", "unknown"],
      ["ws-e", "Unnamed workspace", "x"],
      ["ws-f", `${"n".repeat(118)}…`, `${"r".repeat(31)}…`],
    ]);
    items.forEach((item) => {
      expect(Object.keys(item)).toEqual(["id", "name", "role", "current"]);
      expect(item.name).toBe(item.name.trim());
      expect(item.name.length).toBeGreaterThan(0);
      expect(item.name.length).toBeLessThanOrEqual(120);
      expect(item.role.length).toBeGreaterThan(0);
      expect(item.role.length).toBeLessThanOrEqual(32);
    });
    expect(items.filter((item) => item.current).map(({ id }) => id)).toEqual([
      "ws-a",
    ]);
  });

  it("sends the first 200 of a longer list, always with the current one", async () => {
    h.fetchAll = vi.fn(async () => [
      ...Array.from({ length: 240 }, (_, index) => ({
        id: `ws-${index}`,
        name: `Team ${index}`,
      })),
      LIST[0],
    ]);
    renderPage();
    const posted = await connect();

    await post(REQUEST);

    const { items } = workspaceReplies(posted)[0].message;
    expect(items).toHaveLength(200);
    expect(items[0].id).toBe("ws-0");
    expect(items[199]).toMatchObject({ id: "ws-a", current: true });
  });

  it("sends no list when the current workspace is not in it, or the list cannot be read", async () => {
    renderPage();
    const posted = await connect();

    h.fetchAll = vi.fn(async () => LIST.slice(1));
    await post(REQUEST);
    h.fetchAll = vi.fn(async () => {
      throw new Error("down");
    });
    await post(REQUEST);

    expect(workspaceReplies(posted)).toEqual([]);
  });
});

describe("Console frame: workspace switch", () => {
  it("switches through the context and lands the page on the same Console route", async () => {
    renderPage();
    const posted = await connect();

    await post(SWITCH);

    expect(h.switchWorkspace).toHaveBeenCalledTimes(1);
    expect(h.switchWorkspace).toHaveBeenCalledWith("ws-b", "ws-a", {
      redirectTo: `${HOME}/agents/a1`,
    });
    expect(workspaceReplies(posted)).toEqual([]);
  });

  it("keeps the query on the path", async () => {
    renderPage();
    await connect();

    await post({ ...SWITCH, path: "/chat?agent=a1" });

    expect(h.switchWorkspace).toHaveBeenCalledWith("ws-b", "ws-a", {
      redirectTo: `${HOME}/chat?agent=a1`,
    });
  });

  it.each([["//x"], ["https://x"], ["/a\\b"], ["agents"], [""]])(
    "lands on the Console home for the path %j",
    async (path) => {
      renderPage();
      await connect();

      await post({ ...SWITCH, path });

      expect(h.switchWorkspace).toHaveBeenCalledWith("ws-b", "ws-a", {
        redirectTo: HOME,
      });
    },
  );

  it.each([
    ["/.."],
    ["/../develop"],
    ["/agents/../../develop"],
    ["/./agents"],
    ["/agents/.."],
    ["/..?tab=1"],
    ["/%2e%2e/develop"],
    ["/%2E%2E/develop"],
    ["/.%2e/develop"],
    ["/agents/%2e%2E"],
  ])(
    "lands on the Console home for the dot-segment path %j, never outside the Console",
    async (path) => {
      renderPage();
      await connect();

      await post({ ...SWITCH, path });

      expect(h.switchWorkspace).toHaveBeenCalledWith("ws-b", "ws-a", {
        redirectTo: HOME,
      });
    },
  );

  it("keeps dots that are not whole segments, and dots in the query", async () => {
    renderPage();
    await connect();

    await post({ ...SWITCH, path: "/runs/v1.2..3/.trace?q=../x" });

    expect(h.switchWorkspace).toHaveBeenCalledWith("ws-b", "ws-a", {
      redirectTo: `${HOME}/runs/v1.2..3/.trace?q=../x`,
    });
  });

  it("lands on the Console home for the root path", async () => {
    renderPage();
    await connect();

    await post({ ...SWITCH, path: "/" });

    expect(h.switchWorkspace).toHaveBeenCalledWith("ws-b", "ws-a", {
      redirectTo: HOME,
    });
  });

  it("refuses a workspace the person is not a member of, and does not switch", async () => {
    renderPage();
    const posted = await connect();

    await post({ ...SWITCH, workspaceId: "ws-other-org" });

    expect(h.switchWorkspace).not.toHaveBeenCalled();
    expect(workspaceReplies(posted)).toEqual([
      {
        message: {
          type: "embed.workspace.switch.result",
          version: 1,
          ok: false,
          reason: "not_allowed",
        },
        targetOrigin: ORIGIN,
      },
    ]);
  });

  it("answers not_allowed when the switch itself is forbidden", async () => {
    h.switchWorkspace = vi.fn(async () => {
      throw { statusCode: 403 };
    });
    renderPage();
    const posted = await connect();

    await post(SWITCH);

    expect(workspaceReplies(posted).map(({ message }) => message)).toEqual([
      {
        type: "embed.workspace.switch.result",
        version: 1,
        ok: false,
        reason: "not_allowed",
      },
    ]);
  });

  it.each([
    [
      "the switch fails",
      () =>
        (h.switchWorkspace = vi.fn(async () => {
          throw new Error("boom");
        })),
    ],
    [
      "the switch fails with a server error",
      () =>
        (h.switchWorkspace = vi.fn(async () => {
          throw { statusCode: 500 };
        })),
    ],
    [
      "the workspace list cannot be read",
      () =>
        (h.fetchAll = vi.fn(async () => {
          throw new Error("down");
        })),
    ],
  ])("answers unavailable when %s", async (_name, arrange) => {
    arrange();
    renderPage();
    const posted = await connect();

    await post(SWITCH);

    expect(workspaceReplies(posted).map(({ message }) => message)).toEqual([
      {
        type: "embed.workspace.switch.result",
        version: 1,
        ok: false,
        reason: "unavailable",
      },
    ]);
  });
});

describe("Console frame: workspace messages are held to the bridge's rules", () => {
  it("ignores both requests before the Console confirms its key", async () => {
    renderPage();
    const posted = spyOnFrame();
    await post(HELLO);

    await post(REQUEST);
    await post(SWITCH);

    expect(h.fetchAll).not.toHaveBeenCalled();
    expect(h.switchWorkspace).not.toHaveBeenCalled();
    expect(workspaceReplies(posted)).toEqual([]);
  });

  it("answers a list ask sent right after the gate says ready, before the page marks the frame connected", async () => {
    renderPage();
    const posted = spyOnFrame();
    await post(HELLO);

    await postTogether(GATE_READY, REQUEST);
    await settle();

    expect(h.fetchAll).toHaveBeenCalledTimes(1);
    expect(workspaceReplies(posted).map(({ message }) => message)).toEqual([
      {
        type: "embed.workspaces",
        version: 1,
        items: [
          { id: "ws-a", name: "Alpha", role: "workspace_admin", current: true },
          {
            id: "ws-b",
            name: "beta",
            role: "workspace_member",
            current: false,
          },
          {
            id: "ws-c",
            name: "Gamma",
            role: "workspace_viewer",
            current: false,
          },
        ],
      },
    ]);
    expect(workspaceReplies(posted)[0].targetOrigin).toBe(ORIGIN);
  });

  it("answers list asks sent before the gate only once the gate says ready, and once", async () => {
    renderPage();
    const posted = spyOnFrame();
    await post(HELLO);

    await post(REQUEST);
    await post(REQUEST);
    expect(h.fetchAll).not.toHaveBeenCalled();
    expect(workspaceReplies(posted)).toEqual([]);

    await post(GATE_READY);
    await settle();

    expect(h.fetchAll).toHaveBeenCalledTimes(1);
    expect(workspaceReplies(posted)).toHaveLength(1);
    expect(workspaceReplies(posted)[0].message.type).toBe("embed.workspaces");
  });

  it("never performs a switch sent before the gate, not even once the gate says ready", async () => {
    renderPage();
    const posted = spyOnFrame();
    await post(HELLO);

    await post(SWITCH);
    await postTogether(GATE_READY, SWITCH);
    await settle();

    expect(h.switchWorkspace).not.toHaveBeenCalled();
    expect(workspaceReplies(posted)).toEqual([]);
  });

  it("keeps no ask from another origin, another window or of another shape for after the gate", async () => {
    renderPage();
    const posted = spyOnFrame();
    await post(HELLO);

    await post(REQUEST, { origin: "http://127.0.0.1:4192" });
    await post(REQUEST, { source: window });
    await post({ ...REQUEST, version: 2 });
    await post({ ...REQUEST, extra: 1 });
    await post(GATE_READY);
    await settle();

    expect(h.fetchAll).not.toHaveBeenCalled();
    expect(workspaceReplies(posted)).toEqual([]);
  });

  it("ignores messages from another origin or another window", async () => {
    renderPage();
    const posted = await connect();

    for (const message of [REQUEST, SWITCH]) {
      await post(message, { origin: "http://127.0.0.1:4192" });
      await post(message, { source: window });
    }

    expect(h.switchWorkspace).not.toHaveBeenCalled();
    expect(workspaceReplies(posted)).toEqual([]);
  });

  it.each([
    ["an extra field", { extra: 1 }],
    ["a string version", { version: "1" }],
    ["another version", { version: 2 }],
    ["no version", { version: undefined }],
  ])("ignores a request with %s", async (_name, change) => {
    renderPage();
    const posted = await connect();

    await post({ ...REQUEST, ...change });

    expect(workspaceReplies(posted)).toEqual([]);
  });

  it.each([
    ["an extra field", { extra: 1 }],
    ["a string version", { version: "1" }],
    ["another version", { version: 2 }],
    ["a numeric workspaceId", { workspaceId: 7 }],
    ["an empty workspaceId", { workspaceId: "" }],
    ["a missing workspaceId", { workspaceId: undefined }],
    ["a missing path", { path: undefined }],
    ["a non-string path", { path: 5 }],
    ["a null path", { path: null }],
  ])("ignores a switch with %s", async (_name, change) => {
    renderPage();
    const posted = await connect();

    await post({ ...SWITCH, ...change });

    expect(h.switchWorkspace).not.toHaveBeenCalled();
    expect(workspaceReplies(posted)).toEqual([]);
  });

  it("stores nothing in the frame and never puts workspace data in its URL", async () => {
    renderPage();
    await connect();
    const before = frame().getAttribute("src");

    await post(REQUEST);
    await post(SWITCH);

    expect(frame().getAttribute("src")).toBe(before);
  });
});
