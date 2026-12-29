import React from "react";
import {
  ACCOUNT_TOOLS_QUERY_KEY,
  accountToolsFailure,
} from "../hooks/useAccountTools";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { renderMcp } from "../../mcp/testing/renderMcp";
import TryTool from "./TryTool";
import { catalogSignInReleased } from "../readiness-cutover";

// The organization's tool list (the gateway's admin inventory) never holds a
// sign-in app's tools: the gateway lists those only with the person's own
// account. Here it lists another app's tool only.
const { orgTools, refetchOrg, axiosGet, testRun, session } = vi.hoisted(() => ({
  orgTools: {},
  refetchOrg: vi.fn(),
  axiosGet: vi.fn(),
  testRun: vi.fn(),
  session: { org: "org-a", user: "viewer-a" },
}));
vi.mock("../../mcp/hooks/useMCPConfig", () => ({
  useMCPTools: () => orgTools,
  useTestMCPTool: () => ({ mutate: testRun, isPending: false }),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: axiosGet } };
});
vi.mock("src/config-global", async (importOriginal) => ({
  ...(await importOriginal()),
  HOST_API: "https://api.example.test",
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8, currentOrganizationId: session.org }),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: session.user } }),
}));

const APP = { id: "e2e-echo-signin", name: "E2E Echo Sign-in" };
const SERVER = {
  server_id: "e2e-echo-signin",
  credential_mode: "per_user",
  virtual_server: { slug: "e2e-echo-signin" },
  tools: [
    { name: "delete_note", access: "approval_required" },
    { name: "archive_note", access: "excluded" },
  ],
};
const ACCOUNT_TOOLS_PATH = "/agentcc/mcp/connect/e2e-echo-signin/tools/";

const listed = (tools) => ({ data: { status: true, result: { tools } } });
const refused = (status, code, message) =>
  Object.assign(new Error(message), {
    response: { status, data: { status: false, code, message } },
  });

const ECHO = {
  name: "echo",
  title: "Echo",
  description: "Echoes the text back.",
  input_schema: {
    type: "object",
    required: ["text"],
    properties: { text: { type: "string" } },
  },
  read_only: true,
  destructive: false,
};
const DELETE = {
  name: "delete_note",
  description: "Deletes a note.",
  input_schema: { type: "object", properties: {} },
  read_only: false,
  destructive: true,
};

function show(props = {}) {
  return renderMcp(
    <TryTool gatewayId="gw-1" app={APP} server={SERVER} canManage {...props} />,
  );
}

async function open() {
  await userEvent.click(
    screen.getByRole("button", { name: "View your account's tools" }),
  );
}

const accountReads = () =>
  axiosGet.mock.calls.filter(([url]) =>
    String(url).includes(ACCOUNT_TOOLS_PATH),
  );

beforeEach(() => {
  session.org = "org-a";
  session.user = "viewer-a";
  testRun.mockReset();
  axiosGet.mockReset();
  refetchOrg.mockReset();
  Object.assign(orgTools, {
    data: [{ name: "crm__find", server_id: "crm" }],
    isLoading: false,
    isError: false,
    isFetching: false,
    refetch: refetchOrg,
  });
});

describe("Your account's tools on a signed-in app", () => {
  it.each([true, false])(
    "lists own tools without verified routing for canManage=%s",
    async (canManage) => {
      axiosGet.mockResolvedValue(listed([ECHO]));
      Object.assign(orgTools, { data: [], isLoading: true, isFetching: true });
      show({ canManage });
      const section = screen.getByRole("region", {
        name: "Your account's tools",
      });
      const heading = within(section).getByRole("heading", {
        name: "Your account's tools",
      });
      expect(section).toHaveTextContent(
        "You can view tools here. An agent can call them only after gateway access is set up.",
      );
      expect(section).not.toHaveTextContent(
        /personal gateway key|Connected|Ready/,
      );
      expect(within(section).queryByRole("link")).toBeNull();
      expect(accountReads()).toHaveLength(0);
      await open();
      expect(
        within(section).getByRole("button", { name: "Hide tools" }),
      ).toHaveAttribute("aria-expanded", "true");
      expect(
        within(section).getByRole("heading", { name: "Your account's tools" }),
      ).toBe(heading);
      const row = await screen.findByRole("listitem");
      expect(row).toHaveTextContent("Echo");
      expect(row).toHaveTextContent("Echoes the text back.");
      expect(row).toHaveTextContent("Read");
      expect(row).not.toHaveTextContent("Blocked");
      expect(section).not.toHaveTextContent("No Rows To Show");
      expect(
        within(section).queryByRole("button", { name: /run/i }),
      ).toBeNull();
      expect(refetchOrg).not.toHaveBeenCalled();
      expect(testRun).not.toHaveBeenCalled();
    },
  );

  it("keeps the catalog's approval rule when account metadata has no rule", async () => {
    axiosGet.mockResolvedValue(
      listed([{ name: "publish_note", read_only: false, reason: null }]),
    );
    show({
      app: {
        ...APP,
        providers: [
          {
            id: "notes",
            tools: [
              {
                name: "publish_note",
                description: "Publishes a note.",
                gateway_posture: "allow",
                reason: "approval_required",
              },
            ],
          },
        ],
      },
    });
    await open();
    const row = await screen.findByRole("listitem");
    expect(row).toHaveTextContent("Publishes a note.");
    expect(row).toHaveTextContent("Needs approval");
    expect(screen.getByText("1 tool: 1 needs approval")).toBeVisible();
  });

  it("lists every tool from the person's account with the real access badge and no runner", async () => {
    axiosGet.mockImplementation(async (url) => {
      if (String(url).includes(ACCOUNT_TOOLS_PATH)) {
        return listed([
          ECHO,
          DELETE,
          { name: "archive_note", description: "Archives a note." },
          {
            name: "publish_note",
            description: "Publishes a note.",
            read_only: false,
          },
          { name: "other" },
        ]);
      }
      throw new Error(`unexpected read ${url}`);
    });
    show();
    await open();
    const list = await screen.findByRole("list", {
      name: "Tools on your account",
    });
    const rows = within(list).getAllByRole("listitem");
    expect(rows).toHaveLength(5);
    expect(rows[0]).toHaveTextContent("Echo");
    expect(rows[0]).toHaveTextContent("Read");
    expect(rows[0]).toHaveTextContent("Echoes the text back.");
    expect(rows[1]).toHaveTextContent("delete_note");
    expect(rows[1]).toHaveTextContent("Needs approval");
    expect(rows[1]).toHaveTextContent("Deletes a note.");
    expect(rows[2]).toHaveTextContent("Blocked");
    expect(rows[3]).toHaveTextContent("Write");
    expect(rows[4]).toHaveTextContent("Access not listed");
    expect(within(list).getAllByText("Blocked")).toHaveLength(1);
    expect(
      screen.getByText("5 tools: 1 needs approval, 1 blocked"),
    ).toBeVisible();
    expect(screen.queryByRole("combobox")).toBeNull();
    expect(screen.queryByRole("button", { name: "Run" })).toBeNull();
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(accountReads().map(([path]) => path)).toEqual([ACCOUNT_TOOLS_PATH]);
  });

  it("says plainly that it is listing the tools while the read runs", async () => {
    let answer;
    axiosGet.mockImplementation(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    );
    show();
    await open();
    expect(screen.getByRole("status")).toHaveTextContent(
      "Listing the tools on your E2E Echo Sign-in account…",
    );
    expect(screen.queryByRole("listitem")).toBeNull();
    expect(screen.queryByText(/lists no tools/)).toBeNull();
    answer(listed([ECHO]));
    expect(await screen.findByText("Echoes the text back.")).toBeTruthy();
  });

  it.each([
    [
      "a transient read failure",
      () =>
        Promise.reject(
          refused(502, "connector_tool_listing_failed", "listing failed"),
        ),
      false,
    ],
    ["missing tools", () => Promise.resolve(listed(undefined)), false],
    ["non-array tools", () => Promise.resolve(listed({})), false],
    ["a valid empty list", () => Promise.resolve(listed([])), true],
  ])(
    "retries %s with one fresh account read, not sign-in or Run",
    async (_, firstRead, empty) => {
      axiosGet.mockImplementationOnce(firstRead);
      let resolveRetry;
      axiosGet.mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveRetry = resolve;
          }),
      );
      const onSignIn = vi.fn();
      show({ onSignIn });
      await open();
      const alert = await screen.findByRole("alert");
      const failure =
        "We couldn't list the tools on your E2E Echo Sign-in account. Try again in a moment.";
      const noTools = "E2E Echo Sign-in lists no tools for your account.";
      expect(alert).toHaveTextContent(empty ? noTools : failure);
      expect(alert).not.toHaveTextContent(empty ? failure : noTools);
      expect(screen.queryByRole("listitem")).toBeNull();
      expect(
        screen.queryByRole("button", { name: "Sign in again" }),
      ).toBeNull();
      await userEvent.click(
        within(alert).getByRole("button", { name: "Try again" }),
      );
      expect(await screen.findByRole("status")).toHaveTextContent(
        "Listing the tools",
      );
      expect(screen.queryByRole("alert")).toBeNull();
      expect(screen.queryByRole("listitem")).toBeNull();
      resolveRetry(listed([ECHO]));
      expect(await screen.findByText(ECHO.description)).toBeVisible();
      expect(accountReads().map(([path]) => path)).toEqual([
        ACCOUNT_TOOLS_PATH,
        ACCOUNT_TOOLS_PATH,
      ]);
      expect(onSignIn).not.toHaveBeenCalled();
      expect(testRun).not.toHaveBeenCalled();
    },
  );

  it.each([
    ["authorized", true],
    ["authorized", false],
    ["unreleased", true],
    ["unreleased", false],
    ["another server", true],
  ])(
    "replaces stale tools with a new sign-in reason and %s recovery for canManage=%s",
    async (capability, canManage) => {
      axiosGet.mockResolvedValueOnce(listed([ECHO]));
      axiosGet.mockRejectedValueOnce(
        refused(409, "signin_needed", "legacy reason"),
      );
      const onSignIn = vi.fn();
      const released = catalogSignInReleased({
        data: {
          features: {
            upstream_oauth: true,
            connector_oauth_callback_v2: capability !== "unreleased",
          },
        },
      });
      const { client } = show({
        canManage,
        onSignIn: released ? onSignIn : undefined,
        server: {
          ...SERVER,
          start_url:
            capability === "another server"
              ? "/agentcc/mcp/connect/another-server/start/"
              : "/agentcc/mcp/connect/e2e-echo-signin/start/",
        },
      });
      await open();
      expect(await screen.findByText(ECHO.description)).toBeVisible();
      expect(screen.queryByText(/ready|connected/i)).toBeNull();
      expect(screen.queryByRole("button", { name: /run/i })).toBeNull();
      await act(() =>
        client.invalidateQueries({ queryKey: [ACCOUNT_TOOLS_QUERY_KEY] }),
      );
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(
        "Your E2E Echo Sign-in account needs a new sign-in.",
      );
      expect(alert).toHaveFocus();
      expect(screen.queryByRole("listitem")).toBeNull();
      expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
      expect(screen.getByRole("button", { name: "Hide tools" })).toBeEnabled();
      const recovery = within(alert).queryByRole("button", {
        name: "Sign in again",
      });
      if (capability === "authorized") await userEvent.click(recovery);
      else expect(recovery).toBeNull();
      expect(onSignIn).toHaveBeenCalledTimes(
        capability === "authorized" ? 1 : 0,
      );
      expect(axiosGet).toHaveBeenCalledTimes(2);
      expect(testRun).not.toHaveBeenCalled();
    },
  );

  it.each([true, false])(
    "scopes settled and delayed account reads by org, viewer and server for canManage=%s",
    async (canManage) => {
      let server = SERVER;
      const element = () => (
        <TryTool
          gatewayId="gw-1"
          app={APP}
          server={server}
          canManage={canManage}
        />
      );
      const { client, rerender } = renderMcp(element());
      const contexts = [
        ["org-a", "viewer-a", SERVER.server_id, "Old settled"],
        ["org-b", "viewer-a", SERVER.server_id, "Old delayed org"],
        ["org-b", "viewer-b", SERVER.server_id, "Old delayed viewer"],
        ["org-b", "viewer-b", "another-server", "Current server"],
      ];
      let previous;
      function expectNoList() {
        expect(screen.queryByRole("listitem")).toBeNull();
        expect(screen.queryByText(/^1 tool$/)).toBeNull();
        expect(screen.queryByRole("alert")).toBeNull();
      }
      for (const [org, user, serverId, marker] of contexts) {
        session.org = org;
        session.user = user;
        server = { ...SERVER, server_id: serverId };
        let resolve;
        axiosGet.mockImplementationOnce(
          () =>
            new Promise((done) => {
              resolve = done;
            }),
        );
        rerender(element());
        expectNoList();
        await open();
        expect(await screen.findByRole("status")).toBeVisible();
        await waitFor(() => expect(resolve).toBeTypeOf("function"));
        expect(
          client.getQueryState([ACCOUNT_TOOLS_QUERY_KEY, org, user, serverId])
            ?.fetchStatus,
        ).toBe("fetching");
        expect(axiosGet.mock.lastCall).toEqual([
          `/agentcc/mcp/connect/${serverId}/tools/`,
          {
            signal: expect.any(AbortSignal),
            headers: { "X-Organization-Id": org },
          },
        ]);
        if (previous) {
          await act(previous);
          expectNoList();
        }
        const settle = () => resolve(listed([{ ...ECHO, title: marker }]));
        if (marker === "Old settled" || marker === "Current server") {
          settle();
          expect(await screen.findByText(marker)).toBeVisible();
          previous = undefined;
        } else previous = settle;
      }
      expect(axiosGet).toHaveBeenCalledTimes(4);
      expect(testRun).not.toHaveBeenCalled();
    },
  );
});

it("offers account recovery only with a current authorized target", () => {
  const error = { response: { data: { code: "signin_needed" } } };
  expect(accountToolsFailure(error, { canStart: false })).toBe("unavailable");
  expect(accountToolsFailure(error, { canStart: true })).toBe("signin");
  expect(
    accountToolsFailure(new Error("signin_needed"), { canStart: true }),
  ).toBe("retry");
});
