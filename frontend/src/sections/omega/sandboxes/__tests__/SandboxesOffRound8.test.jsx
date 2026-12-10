import React from "react";
import PropTypes from "prop-types";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { paths } from "src/routes/paths";
import { SettingsContext } from "src/components/settings/context/settings-context";
import { SELF_HOST_DOCS } from "src/sections/omega/hub/components/UploadsUnavailable";
import { createOmegaClient } from "src/sections/omega/shared/omegaClient";
import { OmegaError } from "src/sections/omega/shared/omegaStates";
import ThemeProvider from "src/theme";
import { palette } from "src/theme/palette";

import { sandboxKeys } from "../api/queries";
import { createSandboxesApi, sandboxRoutes } from "../api/sandboxesApi";
import { SandboxesApiProvider } from "../api/SandboxesApiContext";
import CreateSandboxDrawer from "../create/CreateSandboxDrawer";
import { templateReason } from "../lib/offerCopy";
import { resolveRecovery } from "../lib/recovery";
import { CAPS_V2, fakeApi, renderSandboxes, settingsView } from "./helpers";
import { session } from "./session-mock";

// An org Owner by default: the 503 path (no data to say) reads the admin state.
const reader = {
  authenticated: true,
  user: { id: "user-a", organization_role: "Owner" },
  role: null,
};
vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => reader,
  useSafeAuthContext: () => reader,
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ isReady: true, currentOrganizationId: "org-a" }),
}));
vi.mock("src/hooks/useDeploymentMode", async (importOriginal) => ({
  ...(await importOriginal()),
  useDeploymentMode: () => ({ isSuccess: true, mode: "oss" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws-a",
    currentWorkspaceDisplayName: "Acme Labs",
    currentWorkspaceName: "acme-labs",
  }),
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

// Observe the real page-owned resolver at the 2A list-off → refusal seam.
vi.mock("../lib/recovery", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, resolveRecovery: vi.fn(actual.resolveRecovery) };
});

const { default: SandboxesListPage } = await import("../SandboxesListPage");
const { default: SandboxSettingsPage } = await import(
  "../settings/SandboxSettingsPage"
);

const SCHEMA = "omega-workspace-sandboxes/v1";
const LIGHT = palette("light");

// R9: with no stored list, "offered" claims an offer nobody made.
const NO_SIZE = "No size can run without a deployment change";
const NO_TEMPLATE = "No template can run without a deployment change";
const WORKSPACE_SIZES = "This workspace's sizes can't run on this deployment";
const ISNT_AVAILABLE = /isn't available here/i;
const DEPLOYMENT_ADMIN =
  "the person who runs Future AGI for your organization, often your IT or platform team";
const YOUR_ADMIN = /your admin/i;
const RESTATED = "Not available on this deployment right now.";
const UPLOAD_REASON =
  "Sandboxes are turned off on this deployment during an upgrade.";
const KEPT_NOTE =
  "Checked items are in this workspace's offer but can't run here. Uncheck them, or offer one that can.";
const STORED_SIZES_REASON =
  "This workspace offers only Large and XL, and none of them can run here. A workspace owner or admin can offer Small and Medium in the workspace's sandbox settings.";
const STORED_TEMPLATES_REASON =
  "This workspace offers only Omega agent, and it can't run here. A workspace owner or admin can offer another template in the workspace's sandbox settings.";

/** Large refused by the host, XL by the ceiling: Small and Medium can run. */
const COLIMA_SIZES = CAPS_V2.sizes.map((size) =>
  size.id === "large"
    ? {
        ...size,
        available: false,
        refusedBy: "host",
        reason:
          "The container host has 3.8 GB of memory; this size needs 4 GB.",
      }
    : size.id === "xl"
      ? {
          ...size,
          refusedBy: "ceiling",
          reason: "Above this deployment's sandbox limit (2 CPUs, 4 GB).",
        }
      : size,
);

/** Every size refused by the host. */
const NO_SIZES = CAPS_V2.sizes.map((size) => ({
  ...size,
  available: false,
  refusedBy: "host",
  reason: "The container host is too small.",
}));

/** Every operator template refused by the host. */
const NO_TEMPLATES = CAPS_V2.templates.map((template) => ({
  ...template,
  available: false,
  refusedBy: "host",
  reason: "This template's image is not on the container host yet.",
}));

const refusedCaps = (field, extra = {}, { canEdit = true, reason } = {}) => ({
  ...CAPS_V2,
  settings: { canEdit },
  createRefusal: {
    field,
    code: "sandboxes_unavailable",
    reason:
      reason ??
      (field === "size" ? STORED_SIZES_REASON : STORED_TEMPLATES_REASON),
  },
  ...extra,
});

const apiFor = (caps, view = settingsView({ caps })) =>
  fakeApi({
    list: vi.fn(async () => ({ schemaVersion: SCHEMA, sandboxes: [], caps })),
    settings: vi.fn(async () => view),
  });

/** A reader whose settings read is refused: FA can't name the items. */
const apiNoView = (caps) =>
  fakeApi({
    list: vi.fn(async () => ({ schemaVersion: SCHEMA, sandboxes: [], caps })),
    settings: vi.fn(async () =>
      Promise.reject(
        new OmegaError({ state: "refused", status: 403, code: "forbidden" }),
      ),
    ),
  });

const offList = (canEdit, reason) => ({
  schemaVersion: SCHEMA,
  sandboxes: [],
  caps: {
    ...CAPS_V2,
    sizes: [],
    templates: [],
    settings: { canEdit },
    createRefusal: {
      field: "deployment",
      code: "sandboxes_unavailable",
      reason,
    },
  },
});

const UPGRADE_SENTENCE = "Sandboxes are paused during an upgrade.";
const HOST_TITLE = "Sandboxes are off on this deployment";
const SERVICE_TITLE = "Sandboxes are unavailable";
const REASON_TITLE = "Sandboxes are unavailable on this deployment";
const COPY_DETAILS = "Copy details for your deployment admin";
const CHECK_TIME = Date.UTC(2026, 10, 27, 14, 32, 15);
const CHECKED_AT = "27 Nov 2026, 14:32:15 UTC";
const apiBase = "/omega/api";
const listUrl = `${apiBase}${sandboxRoutes.list()}`;
const settingsUrl = `${apiBase}${sandboxRoutes.settings()}`;

const json = (status, body) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

function realApi(answer) {
  const fetchImpl = vi.fn(async (url) => answer(String(url)));
  const { omegaJson, omegaFetch } = createOmegaClient({
    basePath: apiBase,
    mintAssertion: async () => ({ token: "test" }),
    fetchImpl,
  });
  return { api: createSandboxesApi({ omegaJson, omegaFetch }), fetchImpl };
}

const listAnswering = (answer) =>
  realApi((url) => {
    if (url !== listUrl) throw new TypeError(`Unexpected request to ${url}`);
    return answer();
  });

const serviceUnavailable = () =>
  json(503, {
    error: { code: "sandboxes_unavailable", message: "Service unavailable." },
  });

// For legacy tests with deferred fake reads, include the confirmation envelope
// that the real API adds to these 200 off fixtures.
const confirmedOffList = (canEdit, reason = null) => ({
  ...offList(canEdit, reason),
  facts: {
    operation: "list",
    origin: "http",
    status: 200,
    marker: "deployment-off",
    reason: reason
      ? { kind: "canonical", family: "upgrade" }
      : { kind: "absent", family: null },
    message: { kind: "absent", family: null },
    reasonAuthority: reason ? "reason" : "stock-or-absent",
    reasonFamily: reason ? "upgrade" : null,
    diagnostic: null,
    record: null,
    settingsDenial: null,
    create: null,
    failure: null,
  },
});

const settle = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

async function findRecoveryPanel(cause) {
  const state = await screen.findByTestId("sandboxes-recovery");
  const title = {
    HOST: HOST_TITLE,
    REASON: REASON_TITLE,
    SERVICE: SERVICE_TITLE,
  };
  expect(state).toHaveAttribute("data-cause", cause);
  expect(
    within(state).getByRole("heading", { level: 2, name: title[cause] }),
  ).toBeVisible();
  expect(screen.queryByTestId("sandboxes-unavailable")).not.toBeInTheDocument();
  return state;
}

function expectNoRecoveryAction(scope, id, name) {
  expect(scope.queryByRole("link", { name })).not.toBeInTheDocument();
  expect(scope.queryByRole("button", { name })).not.toBeInTheDocument();
  expect(scope.queryByTestId(`recovery-action-${id}`)).not.toBeInTheDocument();
}

/** The banner's title (MUI AlertTitle). */
const bannerTitle = (banner) =>
  banner.querySelector(".MuiAlertTitle-root")?.textContent ?? "";

/** The browser's form of a colour value, to compare against computed styles. */
const rgb = (color) => {
  const probe = document.createElement("div");
  probe.style.color = color;
  return probe.style.color;
};

/** Every CSS rule in the document whose selector names `className`. */
function rulesFor(className) {
  const found = [];
  const walk = (rules, media) => {
    for (const rule of Array.from(rules)) {
      if (rule.cssRules && rule.media)
        walk(rule.cssRules, rule.media.mediaText);
      else if (rule.selectorText?.includes(`.${className}`))
        found.push({ selector: rule.selectorText, style: rule.style, media });
    }
  };
  for (const sheet of Array.from(document.styleSheets)) {
    try {
      walk(sheet.cssRules, null);
    } catch {
      // A sheet jsdom can't read.
    }
  }
  return found;
}

const emotionClass = (node) =>
  Array.from(node.classList).find((name) => /^css-/.test(name));

/** Render a page under the app's real theme (src/theme), light mode. */
function renderThemed(element, { api }) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false, refetchInterval: false },
      mutations: { retry: false },
    },
  });
  const settings = {
    themeMode: "light",
    themeDirection: "ltr",
    themeContrast: "default",
    themeLayout: "vertical",
    themeStretch: false,
    onUpdate: () => {},
  };
  function Wrapper({ children }) {
    return (
      <HelmetProvider>
        <QueryClientProvider client={queryClient}>
          <SettingsContext.Provider value={settings}>
            <ThemeProvider>
              <SnackbarProvider>
                <SandboxesApiProvider api={api}>
                  <MemoryRouter initialEntries={["/dashboard/sandboxes"]}>
                    {children}
                  </MemoryRouter>
                </SandboxesApiProvider>
              </SnackbarProvider>
            </ThemeProvider>
          </SettingsContext.Provider>
        </QueryClientProvider>
      </HelmetProvider>
    );
  }
  Wrapper.propTypes = { children: PropTypes.node };
  return render(
    <Routes>
      <Route path="/dashboard/sandboxes" element={element} />
    </Routes>,
    { wrapper: Wrapper },
  );
}

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
  reader.user = { id: "user-a", organization_role: "Owner" };
  reader.role = null;
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText: vi.fn(async () => undefined) },
    configurable: true,
  });
});
afterEach(() => {
  vi.clearAllMocks();
});

describe("Fix 1: one title grammar for refusals", () => {
  it("R8-1 (sizes, unnamed): with no settings view, the list says no offered size can run, never isn't available here", async () => {
    const caps = refusedCaps("size", { sizes: COLIMA_SIZES });
    const api = apiNoView(caps);
    renderSandboxes(<SandboxesListPage />, { api });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await waitFor(() => expect(api.settings).toHaveBeenCalled());
    await settle();
    expect(bannerTitle(banner)).toBe(WORKSPACE_SIZES);
    expect(banner.textContent).not.toMatch(ISNT_AVAILABLE);
  });

  it("R8-1 (templates, nothing runnable): the list and Settings share a title and the drawer explains the blocker", async () => {
    const caps = refusedCaps(
      "template",
      { templates: NO_TEMPLATES },
      { reason: "No template can run." },
    );
    const titles = [];

    // s8d: the admin's list, with a settings view that names nothing.
    let page = renderSandboxes(<SandboxesListPage />, { api: apiFor(caps) });
    let banner = await screen.findByTestId("sandboxes-create-refusal");
    await settle();
    titles.push(bannerTitle(banner));
    page.unmount();

    // s8g: a member's list, whose settings read is refused.
    const memberCaps = refusedCaps(
      "template",
      { templates: NO_TEMPLATES },
      { canEdit: false, reason: "No template can run." },
    );
    page = renderSandboxes(<SandboxesListPage />, {
      api: apiNoView(memberCaps),
    });
    banner = await screen.findByTestId("sandboxes-create-refusal");
    await settle();
    titles.push(bannerTitle(banner));
    page.unmount();

    // s8e: Settings.
    page = renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps) });
    banner = await screen.findByTestId("sandbox-settings-refusal");
    titles.push(bannerTitle(banner));
    page.unmount();

    // The drawer.
    renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={caps}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
      { api: apiFor(caps) },
    );
    const drawer = within(await screen.findByTestId("create-sandbox-drawer"));
    expect(
      drawer.getByRole("heading", { name: "Creation is blocked" }),
    ).toBeVisible();
    expect(drawer.getByTestId("blocked-create-template")).toHaveTextContent(
      "can't run here",
    );
    expect(titles).toEqual([NO_TEMPLATE, NO_TEMPLATE, NO_TEMPLATE]);
  });

  it("R8-1 (singular): exactly one stored template the card doesn't show reads 'This template can't run on this deployment'", async () => {
    const caps = refusedCaps("template");
    const view = settingsView({
      caps,
      operator: {
        ...settingsView().operator,
        templates: ["base", "python-data", "browser"],
      },
      settings: { templates: ["omega-agent"] },
    });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps, view) });
    const banner = await screen.findByTestId("sandbox-settings-refusal");
    expect(bannerTitle(banner)).toBe(
      "This template can't run on this deployment",
    );
    expect(banner.textContent).not.toMatch(ISNT_AVAILABLE);
  });

  it("R8-1 (named, pin): named items keep '<Names> can't run on this deployment'", async () => {
    const caps = refusedCaps("size", { sizes: COLIMA_SIZES });
    const view = settingsView({
      caps,
      settings: { sizes: ["large", "xl"], defaultSize: "large" },
    });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps, view) });
    const banner = await screen.findByTestId("sandbox-settings-refusal");
    expect(bannerTitle(banner)).toBe(
      "Large and XL can't run on this deployment",
    );
  });
});

describe("Fix 2: a member's nothing-runnable banner (s7g)", () => {
  const memberCaps = () =>
    refusedCaps("size", { sizes: NO_SIZES }, { canEdit: false });

  it("R8-2: the member's banner names the deployment admin and keeps Check again secondary", async () => {
    const caps = memberCaps();
    const api = apiFor(caps, settingsView({ caps, canEdit: false }));
    renderSandboxes(<SandboxesListPage />, { api });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await waitFor(() => expect(api.settings).toHaveBeenCalled());
    await settle();
    expect(banner).toHaveTextContent(DEPLOYMENT_ADMIN);
    // Button labels included: nothing in the banner points at "your admin".
    expect(banner.textContent).not.toMatch(YOUR_ADMIN);
    const copy = within(banner).getByRole("button", {
      name: "Copy request for your deployment admin",
    });
    expect(copy).toHaveClass("MuiButton-contained");
    expect(
      within(banner).getByRole("link", { name: /Learn more/ }),
    ).toHaveAttribute("href", SELF_HOST_DOCS);
    expect(
      within(banner).getByRole("button", { name: "Check again" }),
    ).toHaveClass("MuiButton-outlined");
  });

  it("R8-2: the copied request and its toast are addressed to whoever runs the deployment, not 'your admin'", async () => {
    const caps = memberCaps();
    const api = apiFor(caps, settingsView({ caps, canEdit: false }));
    renderSandboxes(<SandboxesListPage />, { api });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await waitFor(() => expect(api.settings).toHaveBeenCalled());
    await settle();
    fireEvent.click(within(banner).getByRole("button", { name: /^Copy/ }));
    await waitFor(() =>
      expect(navigator.clipboard.writeText).toHaveBeenCalled(),
    );
    const text = navigator.clipboard.writeText.mock.calls[0][0];
    expect(text).toContain("Acme Labs");
    expect(text).not.toMatch(/\badmin\b/i);
    await settle();
    expect(screen.queryAllByText(YOUR_ADMIN)).toHaveLength(0);
  });

  it("R8-2 (pin): an admin keeps Learn more and Check again", async () => {
    const caps = refusedCaps("size", { sizes: NO_SIZES });
    const api = apiFor(caps);
    renderSandboxes(<SandboxesListPage />, { api });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await waitFor(() => expect(api.settings).toHaveBeenCalled());
    await settle();
    expect(
      within(banner).getByRole("link", { name: /Learn more/ }),
    ).toHaveAttribute("href", SELF_HOST_DOCS);
    expect(
      within(banner).getByRole("button", { name: "Check again" }),
    ).toBeInTheDocument();
  });
});

describe("Fix 3: the Default template select stays local to templates", () => {
  const templateSelect = () =>
    within(screen.getByTestId("settings-templates")).getByRole("combobox");

  // R10 reverses the R8 decision to put a size message in Default template.
  it("R8-3 (s7e): no size can run but the template default is still shown", async () => {
    const caps = refusedCaps("size", { sizes: NO_SIZES });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps) });
    await screen.findByTestId("sandbox-settings");
    expect(templateSelect()).toHaveTextContent(/^Base$/);
    expect(templateSelect()).not.toHaveAttribute("aria-disabled");
  });

  it("R8-3 (s7b, pin): the template default is unaffected when only stored sizes cannot run", async () => {
    const caps = refusedCaps("size", { sizes: COLIMA_SIZES });
    const view = settingsView({
      caps,
      settings: { sizes: ["large", "xl"], defaultSize: "large" },
    });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps, view) });
    await screen.findByTestId("sandbox-settings");
    expect(templateSelect()).toHaveTextContent(/^Base$/);
    expect(templateSelect()).not.toHaveAttribute("aria-disabled");
  });
});

describe("Fix 4: the reason line says why, or nothing", () => {
  it("R8-4 (s8a): a template with no customer reason gets no restating line, on the banner or its row", async () => {
    const caps = refusedCaps("template");
    const view = settingsView({
      caps,
      settings: { templates: ["base", "omega-agent"] },
    });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps, view) });
    const banner = await screen.findByTestId("sandbox-settings-refusal");
    expect(bannerTitle(banner)).toBe(
      "Omega agent can't run on this deployment",
    );
    expect(banner).not.toHaveTextContent(RESTATED);
    expect(banner.textContent).not.toMatch(/right now/i);
    const row = screen.getByTestId("settings-template");
    expect(row).not.toHaveTextContent(RESTATED);
    expect(row.textContent).not.toMatch(/right now/i);
  });

  it("R8-4: the item's own reason is on its row, not repeated in the Settings banner", async () => {
    const WHY = "Its image is larger than this deployment allows.";
    const templates = CAPS_V2.templates.map((template) =>
      template.id === "omega-agent"
        ? { ...template, refusedBy: "host", reason: WHY }
        : template,
    );
    const caps = refusedCaps("template", { templates });
    const view = settingsView({
      caps,
      settings: { templates: ["base", "omega-agent"] },
    });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps, view) });
    const banner = await screen.findByTestId("sandbox-settings-refusal");
    expect(within(banner).queryByText(WHY)).not.toBeInTheDocument();
    expect(
      screen.getByTestId("settings-template-omega-agent-detail"),
    ).toHaveTextContent(WHY);
  });

  it("R8-4: templateReason never says 'right now' and never restates the title", () => {
    const reason = templateReason({
      available: false,
      refusedBy: "host",
      reason:
        "This template's image is not on the container host yet. An operator builds it with deploy/sandbox-images/build.mjs.",
    });
    expect(reason ?? "").not.toMatch(/right now/i);
    expect(reason ?? "").not.toBe(RESTATED);
  });
});

describe("Fix 5: an older server's 503", () => {
  it("R8-5: the page reports the 503 and Updates links in-app", async () => {
    const { api } = listAnswering(serviceUnavailable);
    renderSandboxes(<SandboxesListPage />, { api });
    const state = await findRecoveryPanel("SERVICE");
    const panel = within(state);
    const status = panel.getByTestId("recovery-visible-status");
    expect(status).toBeVisible();
    expect(status).toHaveTextContent(/^Status: 503 — unavailable$/);
    const actions = within(panel.getByTestId("recovery-actions"));
    const copy = actions.getByRole("button", { name: COPY_DETAILS });
    expect(copy).toHaveClass("MuiButton-contained");
    const updates = actions.getByRole("button", { name: "Open Updates" });
    expect(updates).toHaveAttribute(
      "data-testid",
      "recovery-action-open-updates",
    );
    expect(updates).toHaveClass("MuiButton-outlined");
    expect(
      copy.compareDocumentPosition(updates) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(state.textContent).not.toMatch(/\bsays\b/);
    expect(state.textContent).not.toMatch(/server version/i);

    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    try {
      fireEvent.click(updates);
      expect(screen.getByTestId("location").textContent).toBe(
        paths.dashboard.settings.updates,
      );
      expect(open).not.toHaveBeenCalled();
    } finally {
      open.mockRestore();
    }
  });
});

describe("Fix 6: a non-host reason (s1b)", () => {
  it("R8-6: the admin's primary is Copy for the deployment admin; Check again stays", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: fakeApi({
        list: vi.fn(async () => confirmedOffList(true, UPLOAD_REASON)),
      }),
    });
    const state = await findRecoveryPanel("REASON");
    const actions = within(within(state).getByTestId("recovery-actions"));
    expect(actions.getByRole("button", { name: ADMIN_COPY })).toHaveClass(
      "MuiButton-contained",
    );
    expect(actions.getByRole("button", { name: "Check again" })).toBeVisible();
  });

  it("R8-6: Copy includes the reason and workspace, addressed to whoever runs the deployment", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: fakeApi({
        list: vi.fn(async () => confirmedOffList(true, UPGRADE_SENTENCE)),
      }),
    });
    const state = await findRecoveryPanel("REASON");
    fireEvent.click(within(state).getByRole("button", { name: ADMIN_COPY }));
    await waitFor(() =>
      expect(navigator.clipboard.writeText).toHaveBeenCalled(),
    );
    const text = navigator.clipboard.writeText.mock.calls[0][0];
    expect(text.split("\n").slice(0, 3)).toEqual([
      "Workspace: Acme Labs",
      UPGRADE_SENTENCE,
      "Please confirm when the upgrade is complete.",
    ]);
    expect(text).not.toMatch(/\badmin\b/i);
  });

  it("R8-6 (pin): a member keeps Copy request", async () => {
    reader.user.organization_role = "Member";
    try {
      renderSandboxes(<SandboxesListPage />, {
        api: fakeApi({
          list: vi.fn(async () => confirmedOffList(false, UPLOAD_REASON)),
        }),
      });
      const state = await findRecoveryPanel("REASON");
      expect(
        within(state).getByRole("button", { name: MEMBER_COPY }),
      ).toBeVisible();
    } finally {
      reader.user.organization_role = "Owner";
    }
  });
});

describe("Fix 7: checked items that can't run", () => {
  it("R8-7 (sizes, s7b): one line under the Sizes card explains the checked items", async () => {
    const caps = refusedCaps("size", { sizes: COLIMA_SIZES });
    const view = settingsView({
      caps,
      settings: { sizes: ["large", "xl"], defaultSize: "large" },
    });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps, view) });
    await screen.findByTestId("sandbox-settings");
    expect(screen.getByTestId("settings-sizes")).toHaveTextContent(KEPT_NOTE);
    expect(screen.getByTestId("settings-templates")).not.toHaveTextContent(
      KEPT_NOTE,
    );
  });

  it("R8-7 (templates, s8b): one line under the Templates card", async () => {
    const caps = refusedCaps("template");
    const view = settingsView({
      caps,
      settings: { templates: ["base", "omega-agent"] },
    });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps, view) });
    await screen.findByTestId("sandbox-settings");
    expect(screen.getByTestId("settings-templates")).toHaveTextContent(
      "Omega agent is in this workspace's offer but can't run here. Uncheck it, or offer one that can.",
    );
    expect(screen.getByTestId("settings-sizes")).not.toHaveTextContent(
      KEPT_NOTE,
    );
  });

  it("R8-7 (pin): no kept item, no line", async () => {
    renderSandboxes(<SandboxSettingsPage />);
    await screen.findByTestId("sandbox-settings");
    expect(screen.getByTestId("sandbox-settings")).not.toHaveTextContent(
      KEPT_NOTE,
    );
  });

  it("R8-7: a value that can't run reads in the readable secondary colour on every variant (s8b kept, s8e not stored)", async () => {
    const labelOf = (id, name) =>
      within(
        screen.getByTestId(`settings-template-${id}`).closest("label"),
      ).getByText(name);
    // s8b: Omega agent is checked (kept).
    const kept = refusedCaps("template");
    let page = renderSandboxes(<SandboxSettingsPage />, {
      api: apiFor(
        kept,
        settingsView({
          caps: kept,
          settings: { templates: ["base", "omega-agent"] },
        }),
      ),
    });
    await screen.findByTestId("sandbox-settings");
    expect(getComputedStyle(labelOf("omega-agent", "Omega agent")).color).toBe(
      rgb(LIGHT.text.secondary),
    );
    page.unmount();
    // s8e: nothing stored, every template unchecked and disabled.
    const none = refusedCaps(
      "template",
      { templates: NO_TEMPLATES },
      { reason: "No template can run." },
    );
    page = renderSandboxes(<SandboxSettingsPage />, { api: apiFor(none) });
    await screen.findByTestId("sandbox-settings");
    expect(getComputedStyle(labelOf("omega-agent", "Omega agent")).color).toBe(
      rgb(LIGHT.text.secondary),
    );
  });
});

describe("Fix 8: the drawer when creation is blocked", () => {
  it("R8-8: the drawer title uses m1 and the sheet is full height", async () => {
    const caps = refusedCaps("size", { sizes: NO_SIZES });
    renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={caps}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
      { api: apiFor(caps) },
    );
    const drawer = await screen.findByTestId("create-sandbox-drawer");
    const title = within(drawer).getByText("New sandbox");
    expect(title).toHaveClass("MuiTypography-m1");
    const paper = drawer.closest(".MuiDrawer-paper");
    expect(getComputedStyle(paper).height).toBe("100%");
    expect(getComputedStyle(drawer).height).toBe("100%");
  });

  it("R8-8 (pin): New sandbox stays disabled instead of opening a blocked drawer", async () => {
    const caps = refusedCaps("size", { sizes: NO_SIZES });
    renderSandboxes(<SandboxesListPage />, { api: apiFor(caps) });
    await screen.findByTestId("sandboxes-create-refusal");
    const button = await screen.findByTestId("new-sandbox");
    expect(button).toBeDisabled();
    fireEvent.click(button);
    expect(
      screen.queryByTestId("create-sandbox-drawer"),
    ).not.toBeInTheDocument();
  });
});

describe("Fix 9: header actions", () => {
  it("R8-9 (Settings, s7b/s8b): Code sits in the page header's row with the title, not on its own row above the form", async () => {
    const caps = refusedCaps("template");
    const view = settingsView({
      caps,
      settings: { templates: ["base", "omega-agent"] },
    });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps, view) });
    const form = await screen.findByTestId("sandbox-settings");
    const code = screen.getByTestId("code-open");
    const heading = screen.getByRole("heading", { level: 1 });
    // The smallest box holding both the title and Code is the header, which
    // holds none of the page's content.
    let header = heading.parentElement;
    while (header && !header.contains(code)) header = header.parentElement;
    expect(header).not.toBeNull();
    expect(header.contains(form)).toBe(false);
  });

  it("R8-9 (list, s7a): Code and Settings share one style in the header's action row", async () => {
    const caps = refusedCaps("size", { sizes: COLIMA_SIZES });
    renderSandboxes(<SandboxesListPage />, { api: apiFor(caps) });
    await screen.findByTestId("sandboxes-create-refusal");
    const code = await screen.findByTestId("code-open");
    const settings = screen.getByTestId("sandbox-settings-link");
    expect(code.parentElement).toBe(settings.parentElement);
    const variant = (node) =>
      Array.from(node.classList).find((name) =>
        /^MuiButton-(text|outlined|contained)$/.test(name),
      );
    expect(variant(settings)).toBe(variant(code));
  });
});

describe("Fix 10: polish", () => {
  it("R8-10: after a mouse click on desktop, Check again shows no pressed fill (no hover fill outside touch)", async () => {
    renderThemed(<SandboxesListPage />, {
      api: fakeApi({
        list: vi.fn(async () => confirmedOffList(true, UPLOAD_REASON)),
      }),
    });
    const state = await findRecoveryPanel("REASON");
    const button = within(state).getByRole("button", { name: "Check again" });
    const idle = getComputedStyle(button).backgroundColor;
    const rules = rulesFor(emotionClass(button)).filter(
      (rule) =>
        !rule.media &&
        /:(hover|active)/.test(rule.selector) &&
        rule.style.getPropertyValue("background-color"),
    );
    expect(rules.length).toBeGreaterThan(0);
    const last = rules[rules.length - 1];
    expect(rgb(last.style.getPropertyValue("background-color"))).toBe(idle);
  });
});

// Round 8 items the R8 red left without a test (r8c): the still refresh icon,
// the result line's colour and place, the end icon's gap, and the member's
// actions stacking at phone width.
describe("R8 gaps (r8c)", () => {
  it("R8-10b: Check again at rest shows a still refresh icon, and only the busy state shows a spinner", async () => {
    let answer;
    const list = vi
      .fn()
      .mockResolvedValueOnce(confirmedOffList(true, UPLOAD_REASON))
      .mockImplementation(
        () =>
          new Promise((resolve) => {
            answer = () => resolve(confirmedOffList(true, UPLOAD_REASON));
          }),
      );
    renderThemed(<SandboxesListPage />, { api: fakeApi({ list }) });
    const state = await findRecoveryPanel("REASON");
    const button = within(state).getByRole("button", { name: "Check again" });
    const slot = () => button.querySelector(".MuiButton-startIcon");
    expect(within(slot()).queryByRole("progressbar")).toBe(null);
    expect(slot().querySelector("svg")).not.toBe(null);
    expect(slot().querySelector("svg animate, svg animateTransform")).toBe(
      null,
    );
    fireEvent.click(button);
    await waitFor(() =>
      expect(within(slot()).getByRole("progressbar")).toBeInTheDocument(),
    );
    // The still icon is gone while the spinner shows: never both.
    expect(slot().querySelectorAll("svg")).toHaveLength(1);
    await act(async () => answer());
    await waitFor(() =>
      expect(within(slot()).queryByRole("progressbar")).toBe(null),
    );
  });

  it("R8-10c: the result keeps the timestamp with the outcome in a distinct status below the actions", async () => {
    renderThemed(<SandboxesListPage />, {
      api: fakeApi({
        list: vi.fn(async () => confirmedOffList(true, UPLOAD_REASON)),
      }),
    });
    const panel = within(await findRecoveryPanel("REASON"));
    const actions = panel.getByTestId("recovery-actions");
    const check = within(actions).getByRole("button", { name: "Check again" });
    const result = panel.getByRole("status", {
      name: "Sandboxes availability check",
    });
    expect(result).toHaveAttribute("data-testid", "recovery-check-result");
    expect(result).toHaveAttribute("data-outcome", "");
    const clock = vi.spyOn(Date, "now").mockReturnValue(CHECK_TIME);
    try {
      fireEvent.click(check);
      await waitFor(() =>
        expect(result).toHaveAttribute("data-outcome", "same"),
      );
      const timestamp = within(result).getByText(CHECKED_AT, { exact: true });
      const outcome = timestamp.closest("p");
      const next = within(result).getByText(
        "Try again after the upgrade finishes.",
      );
      expect(outcome.textContent).toBe(
        `Still unavailable — checked ${CHECKED_AT}`,
      );
      expect(timestamp).toHaveStyle({ whiteSpace: "nowrap" });
      expect(getComputedStyle(timestamp).color).toBe(rgb(LIGHT.text.primary));
      expect(getComputedStyle(outcome).color).toBe(rgb(LIGHT.text.primary));
      expect(getComputedStyle(next).color).toBe(rgb(LIGHT.text.secondary));
      expect(result.previousElementSibling).toBe(actions);
    } finally {
      clock.mockRestore();
    }
  });

  it("R8-10c (banner): the banner's timed warning follows its actions", async () => {
    const caps = refusedCaps("size", { sizes: NO_SIZES });
    const api = apiFor(caps);
    renderThemed(<SandboxesListPage />, { api });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await waitFor(() => expect(api.settings).toHaveBeenCalled());
    await settle();
    const check = within(banner).getByRole("button", { name: "Check again" });
    fireEvent.click(check);
    const result = await within(banner).findByTestId(
      "sandbox-refusal-check-result",
    );
    const line = within(result).getByText(/Checked this deployment's sizes on/);
    expect(getComputedStyle(line).color).toBe(rgb(LIGHT.text.secondary));
    expect(result.parentElement.previousElementSibling.contains(check)).toBe(
      true,
    );
  });

  it("R8-10d: the setup guide keeps its arrow as far from the label as Check again keeps its icon", async () => {
    renderThemed(<SandboxesListPage />, {
      api: fakeApi({ list: vi.fn(async () => confirmedOffList(true)) }),
    });
    const state = await findRecoveryPanel("HOST");
    const setup = within(state).getByRole("button", {
      name: "Open setup guide",
    });
    const check = within(state).getByRole("button", { name: "Check again" });
    expect(setup.querySelector(".MuiButton-endIcon svg")).not.toBeNull();
    expect(check.querySelector(".MuiButton-startIcon svg")).not.toBeNull();
    // jsdom applies rules by insertion order, not specificity, so MUI's own
    // 8px icon rule (inserted after the guide button's) wins the guide's
    // computed style there. Read the panel's own declared gaps instead: they
    // outrank that rule in a browser (the walk's shots show the result).
    const gap = (button, icon, side) =>
      rulesFor(emotionClass(button))
        .filter((rule) => !rule.media && rule.selector.includes(icon))
        .map((rule) => rule.style.getPropertyValue(side))
        .filter(Boolean)
        .at(-1);
    expect(gap(setup, ".MuiButton-endIcon", "margin-left")).toBe("6px");
    expect(gap(setup, ".MuiButton-endIcon", "margin-right")).toMatch(
      /^0(px)?$/,
    );
    expect(gap(check, ".MuiButton-startIcon", "margin-right")).toBe(
      gap(setup, ".MuiButton-endIcon", "margin-left"),
    );
    expect(
      getComputedStyle(check.querySelector(".MuiButton-startIcon")).marginRight,
    ).toBe("6px");
  });

  it("R8-2b (s7d, 390): the banner's actions stack at equal widths on a phone", async () => {
    const caps = refusedCaps("size", { sizes: NO_SIZES });
    const api = apiFor(caps);
    renderThemed(<SandboxesListPage />, { api });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await waitFor(() => expect(api.settings).toHaveBeenCalled());
    await settle();
    const row = within(banner)
      .getByRole("button", { name: "Check again" })
      .closest(".MuiAlert-message > div");
    // The phone (xs) values sit under MUI's min-width 0 query, which jsdom
    // doesn't apply, so read the rules themselves.
    const phone = rulesFor(emotionClass(row)).filter((rule) =>
      /min-width:\s*0(px)?\b/.test(rule.media ?? ""),
    );
    const value = (name) =>
      phone.map((rule) => rule.style.getPropertyValue(name)).find(Boolean);
    expect(value("flex-direction")).toBe("column");
    expect(value("align-items")).toBe("stretch");
  });
});

// Round 8b: the busy spinner in Check again (the page, the banner and the
// drawer) is a steady ring: no shrinking dash, a stroke that reads at 16px,
// the button's text colour, in the same centred 16px slot as the still icon.
describe("8b: Check again's busy spinner", () => {
  /** Click Check again in `scope` while its read is held, and return the parts. */
  async function busy(scope) {
    const button = within(scope).getByRole("button", { name: "Check again" });
    fireEvent.click(button);
    const spinner = await within(button).findByRole("progressbar");
    return { button, spinner };
  }

  function expectSteady({ button, spinner }) {
    // disableShrink: the dash keeps its length while it turns.
    const circle = spinner.querySelector("circle");
    expect(circle).toHaveClass("MuiCircularProgress-circleDisableShrink");
    // Thickness 5 in MUI's 44-unit box: about 1.8px at 16px.
    expect(Number(circle.getAttribute("stroke-width"))).toBeGreaterThanOrEqual(
      5,
    );
    expect(spinner.style.width).toBe("16px");
    expect(spinner.style.height).toBe("16px");
    // The button's text colour, not the icon's dimmer one: since R9 the
    // spinner and every box up to the button inherit it (jsdom leaves an
    // inherited colour as "inherit"), so it can't differ in a browser.
    expect(getComputedStyle(button).color).toMatch(/^rgb/);
    for (
      let node = spinner.querySelector("svg");
      node !== button;
      node = node.parentElement
    ) {
      expect(getComputedStyle(node).color).toBe("inherit");
    }
    // The same 16px slot the still icon sits in, its content centred.
    const slot = spinner.parentElement;
    const style = getComputedStyle(slot);
    expect(style.width).toBe("16px");
    expect(style.height).toBe("16px");
    expect(style.alignItems).toBe("center");
    expect(style.justifyContent).toBe("center");
  }

  const held = () => new Promise(() => {});

  it("R8B-SPINNER (page, s1b): steady, 16px, the button's text colour", async () => {
    const list = vi
      .fn()
      .mockResolvedValueOnce(confirmedOffList(true, UPLOAD_REASON))
      .mockImplementation(held);
    renderThemed(<SandboxesListPage />, { api: fakeApi({ list }) });
    const state = await findRecoveryPanel("REASON");
    expectSteady(await busy(state));
  });

  it("R8B-SPINNER (banner, s7d): steady, 16px, the button's text colour", async () => {
    const caps = refusedCaps("size", { sizes: NO_SIZES });
    const api = apiFor(caps);
    renderThemed(<SandboxesListPage />, { api });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await waitFor(() => expect(api.settings).toHaveBeenCalled());
    await settle();
    api.list.mockImplementation(held);
    api.settings.mockImplementation(held);
    expectSteady(await busy(banner));
  });

  it("R8B-SPINNER (drawer, s7c): steady, 16px, the button's text colour", async () => {
    const caps = refusedCaps("size", { sizes: NO_SIZES });
    renderThemed(
      <CreateSandboxDrawer
        open
        caps={caps}
        onClose={vi.fn()}
        onCreated={vi.fn()}
        onCheckAgain={held}
      />,
      { api: apiFor(caps) },
    );
    const drawer = await screen.findByTestId("create-sandbox-drawer");
    await settle();
    expectSteady(await busy(drawer));
  });
});

// What the r8c verifiers confirmed (correctness and copy lenses).
describe("R8 verifier fixes (r8c)", () => {
  it("R8V-1: with nothing named, the banner's body never restates its title (no fallback headline, no 'No size can run.')", async () => {
    const { createRefusalCopy } = await import("../lib/offerCopy");
    // A reported host limitation adds a cause rather than repeating the title.
    const hostOnly = createRefusalCopy(
      {
        field: "size",
        code: "sandboxes_unavailable",
        reason: "The container host is too small.",
      },
      { canEdit: true },
    );
    expect(hostOnly.title).toBe(NO_SIZE);
    expect(hostOnly.body).toBe("The sandbox host is too small.");
    // EE's own "No size can run." says what the title says.
    for (const [field, reason, title] of [
      ["size", "No size can run.", NO_SIZE],
      ["template", "No template can run.", NO_TEMPLATE],
      ["template", "No templates can run here.", NO_TEMPLATE],
    ]) {
      const copy = createRefusalCopy(
        { field, code: "sandboxes_unavailable", reason },
        { canEdit: false },
      );
      expect(copy.title).toBe(title);
      expect(copy.body).toBe(null);
    }
    // An admin reading only "A workspace owner or admin can ..." gets no body.
    const admins = createRefusalCopy(
      {
        field: "size",
        code: "sandboxes_unavailable",
        reason: "A workspace owner or admin can offer Small.",
      },
      { canEdit: true },
    );
    expect(admins.body).toBe(null);
    // A sentence that says why stays.
    const why = createRefusalCopy(
      {
        field: "size",
        code: "sandboxes_unavailable",
        reason: "No size can run. This workspace offers only Large and XL.",
      },
      { canEdit: true },
    );
    expect(why.body).toBe("This workspace offers only Large and XL.");
  });

  it("R8V-1 (s7d on the list): the banner shows the title and the line, with no restating body", async () => {
    const caps = refusedCaps(
      "size",
      { sizes: NO_SIZES },
      { reason: "No size can run." },
    );
    const api = apiFor(caps);
    renderSandboxes(<SandboxesListPage />, { api });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await waitFor(() => expect(api.settings).toHaveBeenCalled());
    await settle();
    expect(bannerTitle(banner)).toBe(NO_SIZE);
    expect(banner.textContent).not.toMatch(/No size can run\./);
    expect(banner.textContent).not.toMatch(/None of the sizes/);
  });

  it("R8V-2 (s7e): only Default size explains why no size can run", async () => {
    const caps = refusedCaps("size", { sizes: NO_SIZES });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps) });
    await screen.findByTestId("sandbox-settings");
    const select = (testId) =>
      within(screen.getByTestId(testId)).getByRole("combobox");
    expect(select("settings-templates")).toHaveTextContent(/^Base$/);
    expect(select("settings-templates")).not.toHaveAccessibleDescription();
    expect(select("settings-sizes")).toHaveAccessibleDescription(
      "No size can run here",
    );
  });

  it("R8V-3: a member whose settings read is refused, with sizes this deployment can run, is pointed at their admin, not whoever runs the deployment", async () => {
    // s7l's data for a member: Small and Medium can run, the workspace
    // offers only Large and XL.
    const caps = refusedCaps(
      "size",
      { sizes: COLIMA_SIZES },
      { canEdit: false },
    );
    const api = apiNoView(caps);
    renderSandboxes(<SandboxesListPage />, { api });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await waitFor(() => expect(api.settings).toHaveBeenCalled());
    await settle();
    expect(banner).not.toHaveTextContent(DEPLOYMENT_ADMIN);
    expect(banner).toHaveTextContent("Small and Medium can run here.");
    expect(banner).toHaveTextContent(
      "Ask your workspace admin (an Owner or Admin of Acme Labs) to offer one in Sandbox settings.",
    );
  });

  it("R8V-3 (s7g, pin): with nothing this deployment can run, the member still reads the person who runs it", async () => {
    const caps = refusedCaps("size", { sizes: NO_SIZES }, { canEdit: false });
    const api = apiNoView(caps);
    renderSandboxes(<SandboxesListPage />, { api });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await waitFor(() => expect(api.settings).toHaveBeenCalled());
    await settle();
    expect(banner).toHaveTextContent(DEPLOYMENT_ADMIN);
    expect(banner.textContent).not.toMatch(YOUR_ADMIN);
  });

  it("R8V-4: a reader who can't edit Settings isn't told to uncheck the kept items", async () => {
    const caps = refusedCaps("template", {}, { canEdit: false });
    const view = settingsView({
      caps,
      canEdit: false,
      settings: { templates: ["base", "omega-agent"] },
    });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps, view) });
    await screen.findByTestId("sandbox-settings");
    const note = screen.getByText(/Omega agent is in this workspace's offer/);
    expect(note).toHaveTextContent(
      "Omega agent is in this workspace's offer but can't run here.",
    );
    expect(note.textContent).not.toMatch(/Uncheck/);
  });
});

const MEMBER_COPY = "Copy request for your workspace admin";
const ADMIN_COPY = "Copy request for your deployment admin";
const PREVIEW = "Show what will be copied";
const MEMBER_SUCCESS = "Request copied. Paste it to your workspace admin.";
const upgradeRequest = [
  "Workspace: Acme Labs",
  UPGRADE_SENTENCE,
  "Please pass this to the deployment admin and ask them to confirm when the upgrade is complete.",
  `Checked at: ${CHECKED_AT}`,
].join("\n");

function setMember() {
  reader.user = { id: "user-a", organization_role: "Member" };
  reader.role = "Member";
}

async function openListOff({ canEdit, reason = null }) {
  const { api } = listAnswering(() => json(200, offList(canEdit, reason)));
  renderSandboxes(<SandboxesListPage />, { api });
  return within(await findRecoveryPanel(reason === null ? "HOST" : "REASON"));
}

async function revealPreview(off, recipient) {
  const forLine = `For: ${recipient}`;
  const disclosure = off.getByRole("button", { name: PREVIEW });
  expect(disclosure).toHaveAttribute("aria-expanded", "false");
  expect(off.queryByTestId("recovery-preview")).not.toBeInTheDocument();
  expect(off.queryByText(forLine, { exact: true })).not.toBeInTheDocument();
  fireEvent.click(disclosure);
  expect(disclosure).toHaveAttribute("aria-expanded", "true");
  const preview = await off.findByTestId("recovery-preview");
  expect(within(preview).getByText(forLine, { exact: true })).toBeVisible();
  return preview;
}

async function openRequestPreview(off, recipient) {
  const preview = await revealPreview(off, recipient);
  const draft = within(preview).getByText(/^Workspace: Acme Labs/);
  expect(draft).toBeVisible();
  return draft.textContent;
}

async function copyFrom(button) {
  await act(async () => fireEvent.click(button));
}

describe("List off: named handoffs and inline copy feedback", () => {
  beforeEach(() => {
    vi.spyOn(Date, "now").mockReturnValue(CHECK_TIME);
  });

  afterEach(() => {
    vi.useRealTimers();
    Date.now.mockRestore();
  });

  it("L014 forwards the confirmed upgrade and asks for confirmation when it is complete", async () => {
    setMember();
    const off = await openListOff({ canEdit: false, reason: UPLOAD_REASON });
    expect(off.getByText(UPGRADE_SENTENCE)).toBeVisible();
    await copyFrom(off.getByRole("button", { name: MEMBER_COPY }));
    expect(navigator.clipboard.writeText).toHaveBeenCalledExactlyOnceWith(
      upgradeRequest,
    );
  });

  it("L038 shows the recipient and exact member draft before copying", async () => {
    setMember();
    const off = await openListOff({ canEdit: false, reason: UPLOAD_REASON });
    const copy = off.getByRole("button", { name: MEMBER_COPY });
    const draft = await openRequestPreview(off, "your workspace admin");
    expect(draft).toBe(upgradeRequest);
    expect(navigator.clipboard.writeText).not.toHaveBeenCalled();
    await copyFrom(copy);
    expect(navigator.clipboard.writeText).toHaveBeenCalledExactlyOnceWith(
      draft,
    );
  });

  it("L040 keeps the same focused copy control and outlines its Copied state", async () => {
    setMember();
    const off = await openListOff({ canEdit: false, reason: UPLOAD_REASON });
    const button = off.getByRole("button", { name: MEMBER_COPY });
    expect(button).toHaveAttribute(
      "data-testid",
      "recovery-action-copy-request",
    );
    expect(button).toHaveClass("MuiButton-contained");
    act(() => button.focus());
    await copyFrom(button);
    expect(off.getByRole("button", { name: "Copied" })).toBe(button);
    expect(button).toHaveFocus();
    expect(button).toHaveClass("MuiButton-outlined");
    expect(getComputedStyle(button).borderTopStyle).toBe("solid");
  });

  it("L041 restarts one inline confirmation for four seconds on each successful copy", async () => {
    setMember();
    const off = await openListOff({ canEdit: false, reason: UPLOAD_REASON });
    const button = off.getByRole("button", { name: MEMBER_COPY });
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const advance = (ms) => act(() => vi.advanceTimersByTimeAsync(ms));

    await copyFrom(button);
    const announcement = off.getByTestId("recovery-copy-status");
    expect(announcement).toBe(off.getByText(MEMBER_SUCCESS));
    expect(announcement).toHaveAttribute("aria-live", "polite");
    expect(announcement).toBeVisible();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    await advance(2500);
    await copyFrom(off.getByRole("button", { name: "Copied" }));
    expect(navigator.clipboard.writeText).toHaveBeenCalledTimes(2);
    expect(screen.getAllByText(MEMBER_SUCCESS)).toEqual([announcement]);
    expect(announcement).toHaveAttribute("aria-live", "polite");
    await advance(3999);
    expect(off.getByRole("button", { name: "Copied" })).toBe(button);
    await advance(1);
    expect(off.getByRole("button", { name: MEMBER_COPY })).toBe(button);
    expect(announcement).toBeEmptyDOMElement();
    expect(off.queryByText(MEMBER_SUCCESS)).not.toBeInTheDocument();
  });

  it.each([
    [
      null,
      "No sandbox host is connected.",
      "connect a sandbox host to this deployment",
    ],
    [UPLOAD_REASON, UPGRADE_SENTENCE, "confirm when the upgrade is complete"],
  ])(
    "L078 exposes the named deployment handoff and exact admin preview (reason %s)",
    async (reason, sentence, change) => {
      const off = await openListOff({ canEdit: true, reason });
      const copy = off.getByRole("button", { name: ADMIN_COPY });
      expect(copy).toHaveClass("MuiButton-contained");
      expectNoRecoveryAction(off, "learn-more", /Learn more/i);
      if (reason === null) {
        const guide = off.getByRole("button", { name: "Open setup guide" });
        expect(guide).toHaveAttribute(
          "data-testid",
          "recovery-action-open-setup-guide",
        );
        expect(guide).toHaveClass("MuiButton-outlined");
        const open = vi.spyOn(window, "open").mockImplementation(() => null);
        try {
          fireEvent.click(guide);
          expect(open).toHaveBeenCalledExactlyOnceWith(
            SELF_HOST_DOCS,
            "_blank",
            "noopener,noreferrer",
          );
        } finally {
          open.mockRestore();
        }
      } else {
        expectNoRecoveryAction(off, "open-setup-guide", "Open setup guide");
      }
      // Reject an extra help action even if a new id/label is introduced.
      expect(
        within(off.getByTestId("recovery-actions"))
          .getAllByRole("button")
          .map((button) => button.getAttribute("data-recovery-action")),
      ).toEqual(
        reason === null
          ? ["copy-request", "open-setup-guide", "check-again"]
          : ["copy-request", "check-again"],
      );
      await copyFrom(copy);
      const draft = await openRequestPreview(off, "your deployment admin");
      expect(draft).toBe(
        [
          "Workspace: Acme Labs",
          sentence,
          `Please ${change}.`,
          `Checked at: ${CHECKED_AT}`,
        ].join("\n"),
      );
      expect(navigator.clipboard.writeText).toHaveBeenCalledExactlyOnceWith(
        draft,
      );
    },
  );

  it("L142 copies the ordered list diagnostic from its visible status and disclosed rows", async () => {
    const { api } = listAnswering(serviceUnavailable);
    renderSandboxes(<SandboxesListPage />, { api });
    const off = within(await findRecoveryPanel("SERVICE"));
    const copy = off.getByRole("button", { name: COPY_DETAILS });
    expect(copy).toHaveClass("MuiButton-contained");
    const updates = off.getByRole("button", { name: "Open Updates" });
    expect(updates).toHaveClass("MuiButton-outlined");
    const status = off.getByTestId("recovery-visible-status");
    expect(status).toBeVisible();
    expect(status).toHaveTextContent(/^Status: 503 — unavailable$/);
    expect(
      status.compareDocumentPosition(copy) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    const preview = await revealPreview(off, "your deployment admin");
    expect(off.getByText("Status: 503 — unavailable", { exact: true })).toBe(
      status,
    );
    expect(preview).not.toHaveTextContent(/Status|503/);
    const definitionList = preview.querySelector("dl");
    const cells = Array.from(definitionList.children);
    expect(
      cells.map(
        ({ tagName, textContent }) =>
          `${tagName.toLowerCase()}: ${textContent}`,
      ),
    ).toEqual([
      "dt: Workspace",
      "dd: Acme Labs",
      "dt: What was checked",
      "dd: Sandboxes availability",
      "dt: Finding",
      "dd: We don't know what's preventing Sandboxes from opening.",
      "dt: Version",
      "dd: Not reported by the server",
      "dt: Possible explanation",
      "dd: This deployment may be running an older version. This check did not confirm that.",
      "dt: Checked at",
      `dd: ${CHECKED_AT}`,
      "dt: Requested change",
      "dd: Please check Sandboxes and restore access.",
    ]);
    const disclosed = [];
    for (let index = 0; index < cells.length; index += 2) {
      const label = cells[index];
      const value = cells[index + 1];
      expect(label.tagName).toBe("DT");
      expect(value.tagName).toBe("DD");
      expect(label).toBeVisible();
      expect(value).toBeVisible();
      disclosed.push(`${label.textContent}: ${value.textContent}`);
    }
    expect(disclosed).toEqual([
      "Workspace: Acme Labs",
      "What was checked: Sandboxes availability",
      "Finding: We don't know what's preventing Sandboxes from opening.",
      "Version: Not reported by the server",
      "Possible explanation: This deployment may be running an older version. This check did not confirm that.",
      `Checked at: ${CHECKED_AT}`,
      "Requested change: Please check Sandboxes and restore access.",
    ]);
    const expected = [
      ...disclosed.slice(0, 3),
      status.textContent,
      ...disclosed.slice(3),
    ].join("\n");
    await copyFrom(copy);
    expect(navigator.clipboard.writeText).toHaveBeenCalledExactlyOnceWith(
      expected,
    );
    const notice = off.getByTestId("recovery-copy-status");
    expect(notice).toHaveTextContent(
      /^Request copied\. Paste it to your deployment admin\.$/,
    );
    expect(notice).toBeVisible();
  });
});

describe("List off: Settings denial after a scoped size refusal", () => {
  it.each([
    [
      "a compatible size explicitly excluded by the workspace",
      "workspace",
      "In Sandbox settings, please offer Small so people can create a sandbox.",
    ],
    [
      "no independently proven workspace repair",
      null,
      "Please pass this to the deployment admin and ask them to provide a sandbox host that can run at least one size for this workspace.",
    ],
  ])(
    "L093 keeps the correct named handoff after Settings denial with %s",
    async (_, exclusion, nextStep) => {
      setMember();
      const [small, , large] = CAPS_V2.sizes;
      const [base] = CAPS_V2.templates;
      const caps = refusedCaps(
        "size",
        {
          sizes: [
            { ...small, available: false, refusedBy: exclusion },
            { ...large, available: false, refusedBy: "host" },
          ],
          templates: [base],
        },
        { canEdit: false },
      );
      const list = vi
        .fn()
        .mockImplementationOnce(() => json(200, offList(false, null)))
        .mockImplementation(() =>
          json(200, { schemaVersion: SCHEMA, sandboxes: [], caps }),
        );
      const { api, fetchImpl } = realApi((url) => {
        if (url === listUrl) return list();
        if (url === settingsUrl)
          return json(403, { error: { code: "forbidden" } });
        throw new TypeError(`Unexpected request to ${url}`);
      });
      const { queryClient } = renderSandboxes(<SandboxesListPage />, { api });
      await findRecoveryPanel("HOST");
      await act(() =>
        queryClient.refetchQueries({ queryKey: sandboxKeys.list("ws-a") }),
      );
      const settingsReads = () =>
        fetchImpl.mock.calls.filter(([url]) => url === settingsUrl);
      await waitFor(() => expect(settingsReads()).toHaveLength(1));

      // Assert the real list owner's model after the join, not the still-legacy
      // banner rendering. The rendered C4 destination is separately gated at 2D.
      const scopedModel = () =>
        resolveRecovery.mock.results
          .map(({ value }) => value)
          .findLast((model) => model?.cause === "SIZE_NONE");
      await waitFor(() =>
        expect(scopedModel()?.request.text).toEqual(expect.any(String)),
      );
      const { request, secondary } = scopedModel();
      expect(request.recipient).toBe("your workspace admin");
      expect(request.label).toBe(MEMBER_COPY);
      expect(request.text.split("\n")).toContain(nextStep);
      expect(request.text).not.toMatch(/workspace offer|Large and XL/);
      expect(secondary.map(({ label }) => label)).toEqual(["Check again"]);
      expect(settingsReads()).toHaveLength(1);
    },
  );
});
