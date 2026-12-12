import React from "react";
import { act, fireEvent, screen } from "@testing-library/react";
import userEvent, {
  PointerEventsCheckLevel,
} from "@testing-library/user-event";
import { expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared";

import SandboxesListPage from "../SandboxesListPage";
import { sandboxKeys } from "../api/queries";
import { createSandboxesApi } from "../api/sandboxesApi";
import { CAPS_V2, renderSandboxes, sandboxView, settingsView } from "./helpers";
import { session, workspace } from "./session-mock";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const ROOT = "/omega/api/workspace/sandboxes";
const ENVIRONMENTS = "/omega/api/workspace/environments";
const BLOCKED = "New sandboxes can't be created until this is fixed.";
const UNCONFIRMED =
  "Can't create sandboxes: availability could not be confirmed.";
const hardMarker = (field) => ({ field, code: "sandboxes_unavailable" });
const json = (body, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });

function showList({ sandboxes = [], caps = CAPS_V2, denySettings } = {}) {
  let currentCaps = caps;
  const fetchImpl = vi.fn(async (url, init) => {
    const method = init?.method ?? "GET";
    if (url === ROOT && method === "GET") {
      return json({ sandboxes, caps: currentCaps });
    }
    if (url === ROOT && method === "POST") {
      throw new TypeError("Unexpected create POST in list-entry test");
    }
    if (url === `${ROOT}/settings` && method === "GET") {
      if (denySettings) return json({ code: "role_forbidden" }, 403);
      return json(
        settingsView({
          caps: currentCaps,
          settings: { templates: ["base"], defaultTemplate: "base" },
        }),
      );
    }
    if (url === ENVIRONMENTS && method === "GET") {
      return json({ environments: [] });
    }
    throw new TypeError(`Unexpected ${method} ${url}`);
  });
  const { omegaJson } = createOmegaClient({
    basePath: "/omega/api",
    fetchImpl,
    mintAssertion: async () => ({
      token: "synthetic.delegate.token",
      expiresAt: Date.now() + 45_000,
    }),
  });
  const { queryClient } = renderSandboxes(<SandboxesListPage />, {
    api: createSandboxesApi({ omegaJson }),
  });
  return {
    requests: (url, method) =>
      fetchImpl.mock.calls.filter(
        ([path, init]) => path === url && (init?.method ?? "GET") === method,
      ),
    refreshCaps: async (next) => {
      currentCaps = next;
      await act(async () => {
        await queryClient.refetchQueries({
          queryKey: sandboxKeys.list(workspace.currentWorkspaceId),
        });
      });
    },
  };
}

async function tryEntry(button) {
  // Attempt activation even though MUI suppresses pointer events when disabled.
  const user = userEvent.setup({
    pointerEventsCheck: PointerEventsCheckLevel.Never,
  });
  await user.click(button);
  act(() => button.focus());
  await user.keyboard("{Enter}[Space]");
}

function expectInlineReason(button, text) {
  const reason = document.getElementById(
    button.getAttribute("aria-describedby"),
  );
  expect(button).toBeDisabled();
  expect(reason).toBeVisible();
  expect(reason.textContent).toBe(text);
  expect(reason.parentElement).toContainElement(button);
  expect(button).toHaveAccessibleDescription(text);
}

function expectBannerReason(button) {
  const banner = screen.getByTestId("sandboxes-create-refusal");
  expect(button).toBeDisabled();
  expect(button).toHaveAttribute("aria-describedby", banner.id);
  expect(banner).toBeVisible();
  expect(button).toHaveAccessibleDescription(expect.stringContaining(BLOCKED));
  expect(screen.getAllByText((text) => text.startsWith(BLOCKED))).toHaveLength(
    1,
  );
}

it.each([
  ["empty", hardMarker("template"), []],
  ["nonempty", hardMarker("size"), [sandboxView()]],
  [
    "nonempty with an unknown marker",
    { code: "unrecognized" },
    [sandboxView()],
  ],
])(
  "L130 a hard marker with fitting caps and saved Base cannot open from the %s list",
  async (_list, createRefusal, sandboxes) => {
    const { requests } = showList({
      caps: { ...CAPS_V2, createRefusal },
      sandboxes,
    });
    const button = await screen.findByRole("button", { name: "New sandbox" });
    await tryEntry(button);
    expect(
      screen.queryByTestId("create-sandbox-drawer"),
    ).not.toBeInTheDocument();
    expect(requests(ENVIRONMENTS, "GET")).toHaveLength(0);
    expect(requests(ROOT, "POST")).toHaveLength(0);
    if (createRefusal.field) {
      expectBannerReason(button);
    } else {
      expectInlineReason(button, UNCONFIRMED);
    }
  },
);

it.each([
  ["a null row", null],
  ["a non-string pausedAt", sandboxView({ pausedAt: {} })],
  ["a non-string state", sandboxView({ state: {} })],
  ["a non-string origin", sandboxView({ origin: 1 })],
])("L130 a list with %s cannot open the ordinary form", async (_case, row) => {
  const { requests } = showList({
    sandboxes: [sandboxView({ id: "sbx_example_running" }), row],
    caps: { ...CAPS_V2, maxActiveSandboxes: 1 },
  });
  const button = await screen.findByRole("button", { name: "New sandbox" });
  expect(screen.queryByTestId("sandboxes-at-cap")).not.toBeInTheDocument();
  expect(
    screen.queryByTestId("sandboxes-active-count"),
  ).not.toBeInTheDocument();
  await tryEntry(button);
  expect(screen.queryByTestId("create-sandbox-drawer")).not.toBeInTheDocument();
  expect(requests(ENVIRONMENTS, "GET")).toHaveLength(0);
  expect(requests(ROOT, "POST")).toHaveLength(0);
  expectInlineReason(button, UNCONFIRMED);
});

it("L130 marker-free caps open the ordinary form without a Settings read", async () => {
  const { requests } = showList();
  const button = await screen.findByRole("button", { name: "New sandbox" });
  expect(button).toBeEnabled();
  await userEvent.setup().click(button);
  expect(await screen.findByTestId("create-name")).toBeVisible();
  expect(screen.getByRole("button", { name: "Launch Sandbox" })).toBeEnabled();
  expect(requests(`${ROOT}/settings`, "GET")).toHaveLength(0);
  expect(requests(ROOT, "POST")).toHaveLength(0);
});

it("L130 marker-free caps cannot open the form at the known running limit", async () => {
  const { requests } = showList({
    caps: { ...CAPS_V2, maxActiveSandboxes: 1 },
    sandboxes: [sandboxView()],
  });
  const button = await screen.findByRole("button", { name: "New sandbox" });
  const notice = await screen.findByTestId("sandboxes-at-cap");
  expect(button).toBeDisabled();
  expect(button).toHaveAttribute("aria-describedby", notice.id);
  expect(notice).toBeVisible();
  await tryEntry(button);
  expect(screen.queryByTestId("create-sandbox-drawer")).not.toBeInTheDocument();
  expect(requests(ROOT, "POST")).toHaveLength(0);
});

it("L130 a hard marker arriving after a valid open disables submit and keeps the draft", async () => {
  const { refreshCaps, requests } = showList();
  await userEvent.setup().click(await screen.findByTestId("new-sandbox"));
  const drawer = await screen.findByTestId("create-sandbox-drawer");
  const name = screen.getByTestId("create-name");
  fireEvent.change(name, { target: { value: "example-draft" } });
  expect(name).toHaveValue("example-draft");
  expect(screen.getByTestId("create-submit")).toBeEnabled();

  await refreshCaps({ ...CAPS_V2, createRefusal: hardMarker("template") });
  await screen.findByRole("dialog", { name: "New sandbox" });
  expect(screen.getByTestId("create-sandbox-drawer")).toBe(drawer);
  const submit = screen.getByRole("button", { name: "Launch Sandbox" });
  await act(async () => fireEvent.submit(drawer));
  expect(requests(ROOT, "POST")).toHaveLength(0);
  expectInlineReason(
    submit,
    "Create is off until a template is available to use.",
  );

  // A marker-only answer must not unmount the shell or restore stale choices.
  await refreshCaps({ createRefusal: hardMarker("size") });
  expect(
    await screen.findByRole("dialog", { name: "New sandbox" }),
  ).toBeVisible();
  expect(screen.getByTestId("create-sandbox-drawer")).toBe(drawer);
  expect(screen.queryByTestId("create-name")).not.toBeInTheDocument();
  await act(async () => fireEvent.submit(drawer));
  expect(requests(ROOT, "POST")).toHaveLength(0);
  expectInlineReason(
    screen.getByRole("button", { name: "Launch Sandbox" }),
    BLOCKED,
  );

  await refreshCaps(CAPS_V2);
  expect(await screen.findByTestId("create-name")).toHaveValue("example-draft");
  expect(screen.getByTestId("create-sandbox-drawer")).toBe(drawer);
  expect(screen.getByTestId("create-submit")).toBeEnabled();
});

it("L075 the banner reason for the empty-list entry is visible without hover", async () => {
  showList({ caps: { ...CAPS_V2, createRefusal: hardMarker("size") } });
  expectBannerReason(await screen.findByTestId("new-sandbox"));
});

it("L096 the banner reason for the nonempty member list entry is visible without hover", async () => {
  showList({
    caps: {
      ...CAPS_V2,
      createRefusal: hardMarker("template"),
      settings: { canEdit: false },
    },
    sandboxes: [sandboxView()],
  });
  expectBannerReason(await screen.findByTestId("new-sandbox"));
});

it("L130 incomplete caps still support the legacy member handoff after a denied Settings read", async () => {
  const { requests } = showList({
    caps: {
      ...CAPS_V2,
      idleTtlSeconds: undefined,
      createRefusal: hardMarker("size"),
      settings: { canEdit: false },
      sizes: [
        { ...CAPS_V2.sizes[0], available: false, refusedBy: "workspace" },
      ],
    },
    sandboxes: [sandboxView()],
    denySettings: true,
  });
  expect(
    await screen.findByRole("button", {
      name: "Copy request for your workspace admin",
    }),
  ).toBeVisible();
  expect(screen.getByTestId("sandboxes-create-refusal")).toHaveTextContent(
    "Small",
  );
  const button = screen.getByTestId("new-sandbox");
  expectBannerReason(button);
  await tryEntry(button);
  expect(screen.queryByTestId("create-sandbox-drawer")).not.toBeInTheDocument();
  expect(requests(ROOT, "POST")).toHaveLength(0);
});

it.each([
  ["without current caps", undefined],
  ["with incomplete caps", {}],
  [
    "without an admitted choice",
    { ...CAPS_V2, images: [], sizes: [], templates: [] },
  ],
])("L130 the empty list blocks unverified entry %s", async (_case, caps) => {
  const { requests } = showList({ caps: caps ?? null });
  const button = await screen.findByTestId("new-sandbox");
  await tryEntry(button);
  expect(screen.queryByTestId("create-sandbox-drawer")).not.toBeInTheDocument();
  expect(requests(ROOT, "POST")).toHaveLength(0);
  expectInlineReason(button, UNCONFIRMED);
});
