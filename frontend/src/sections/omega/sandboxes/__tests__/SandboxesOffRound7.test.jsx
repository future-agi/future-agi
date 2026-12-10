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

import { SettingsContext } from "src/components/settings/context/settings-context";
import { SELF_HOST_DOCS } from "src/sections/omega/hub/components/UploadsUnavailable";
import { createOmegaClient } from "src/sections/omega/shared/omegaClient";
import { OmegaError } from "src/sections/omega/shared/omegaStates";
import ThemeProvider from "src/theme";
import { palette } from "src/theme/palette";

import { createSandboxesApi } from "../api/sandboxesApi";
import { SandboxesApiProvider } from "../api/SandboxesApiContext";
import CreateSandboxDrawer from "../create/CreateSandboxDrawer";
import { CREATE_BLOCKED_LINE } from "../lib/offerCopy";
import { CAPS_V2, fakeApi, renderSandboxes, settingsView } from "./helpers";
import { session } from "./session-mock";

// An org Owner: the 503 path (no data to say) reads the admin off state.
const reader = { user: { organization_role: "Owner" }, role: null };
vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => reader,
  useSafeAuthContext: () => reader,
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

const { default: SandboxesListPage } = await import("../SandboxesListPage");
const { default: SandboxSettingsPage } = await import(
  "../settings/SandboxSettingsPage"
);

const SCHEMA = "omega-workspace-sandboxes/v1";
const OFF_TITLE = "Sandboxes are off on this deployment";
const NOT_AVAILABLE_TITLE = "Sandboxes are unavailable on this deployment";
const OFF_SUBTITLE =
  "Sizes, network and limits will appear here once sandboxes are set up.";
const NARROW = "You can narrow them here.";
const KEEP_SMALL =
  "Keep at least one size this deployment can run, such as Small.";
const DEPLOYMENT_ADMIN =
  "the person who runs Future AGI for your organization, often your IT or platform team";
const HOST_REASON =
  "Too big for the machines this deployment runs sandboxes on.";
const CEILING_REASON = "Above this deployment's sandbox limit (2 CPUs, 4 GB).";
const TEMPLATE_HOST_REASON = "Not available on this deployment right now.";
const STORED_SIZES_REASON =
  "This workspace offers only Large and XL, and none of them can run here. A workspace owner or admin can offer Small and Medium in the workspace's sandbox settings.";
const STORED_TEMPLATES_REASON =
  "This workspace offers only Omega agent, and it can't run here. A workspace owner or admin can offer another template in the workspace's sandbox settings.";
const THIRD_PERSON_ADMIN = /\b(a workspace (owner or )?admin|your admin)\b/i;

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

/** Medium refused by the host as well: three sizes can't run. */
const THREE_SIZES = COLIMA_SIZES.map((size) =>
  size.id === "medium"
    ? { ...size, available: false, refusedBy: "host", reason: "Too small." }
    : size,
);

/** Every size refused by the host: nothing in Settings can be turned on. */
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

const offCaps = (canEdit, reason) => ({
  ...CAPS_V2,
  sizes: [],
  templates: [],
  settings: { canEdit },
  createRefusal: { field: "deployment", code: "sandboxes_unavailable", reason },
});

// Supply the provenance that the list owner requires for a confirmed answer.
const listAnswer = (status, body) =>
  createSandboxesApi(
    createOmegaClient({
      mintAssertion: async () => ({ token: "test" }),
      fetchImpl: async () =>
        new Response(JSON.stringify(body), {
          status,
          headers: { "Content-Type": "application/json" },
        }),
    }),
  ).list();
const offList = (
  canEdit,
  reason = "Sandboxes are not enabled on this deployment.",
) =>
  listAnswer(200, {
    schemaVersion: SCHEMA,
    sandboxes: [],
    caps: offCaps(canEdit, reason),
  });

const offError = (message = "Sandboxes are not enabled on this deployment.") =>
  new OmegaError({
    state: "unavailable",
    status: 503,
    code: "sandboxes_unavailable",
    message,
  });

async function findRecoveryPanel(cause) {
  const panel = await screen.findByTestId("sandboxes-recovery");
  expect(panel).toHaveAttribute("data-cause", cause);
  expect(screen.queryByTestId("sandboxes-unavailable")).not.toBeInTheDocument();
  return panel;
}

function expectNoSetup(panel) {
  const recovery = within(panel);
  for (const role of ["link", "button"]) {
    expect(recovery.queryByRole(role, { name: "Learn more" })).toBeNull();
    expect(recovery.queryByRole(role, { name: "Open setup guide" })).toBeNull();
  }
  expect(recovery.queryByTestId("recovery-action-learn-more")).toBeNull();
  expect(recovery.queryByTestId("recovery-action-open-setup-guide")).toBeNull();
}

const settle = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

function deferred() {
  let resolve;
  const promise = new Promise((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

// WCAG 2.x contrast, from the theme's own values.
const channels = (color) => {
  const probe = document.createElement("div");
  probe.style.color = color;
  const match = probe.style.color.match(/rgba?\(([^)]+)\)/);
  const [r, g, b, a = 1] = match[1].split(",").map(Number);
  return [r, g, b, a];
};
const luminance = ([r, g, b]) =>
  [r, g, b]
    .map((v) => v / 255)
    .map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4))
    .reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0);
function contrast(fg, bg) {
  const back = channels(bg);
  const front = channels(fg);
  const mixed = front
    .slice(0, 3)
    .map((v, i) => v * front[3] + back[i] * (1 - front[3]));
  const [hi, lo] = [luminance(mixed), luminance(back)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}
/** The browser's form of a colour value, to compare against computed styles. */
const rgb = (color) => {
  const probe = document.createElement("div");
  probe.style.color = color;
  return probe.style.color;
};
const LIGHT = palette("light");
const DARK = palette("dark");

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

/** The last background a matching rule declares (the one that wins). */
function lastBackground(rules, test) {
  const hits = rules.filter(
    (rule) => test(rule) && rule.style.getPropertyValue("background-color"),
  );
  return hits.length
    ? rgb(hits[hits.length - 1].style.getPropertyValue("background-color"))
    : null;
}

const emotionClass = (node) =>
  Array.from(node.classList).find((name) => /^css-/.test(name));

/** Render a page under the app's real theme (src/theme) in `mode`. */
function renderThemed(element, { api, mode }) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false, refetchInterval: false },
      mutations: { retry: false },
    },
  });
  const settings = {
    themeMode: mode,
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
  reader.user = { organization_role: "Owner" };
  reader.role = null;
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText: vi.fn(async () => undefined) },
    configurable: true,
  });
});
afterEach(() => {
  vi.clearAllMocks();
});

describe("Fix 1: every reason line on Settings reads in both schemes", () => {
  const REASON_TOKEN = "text.secondary";

  /** A reason line's colour, its warning mark, and no dimming above it. */
  function expectReasonLine(line, list) {
    expect(getComputedStyle(line).color).toBe(rgb(LIGHT.text.secondary));
    const icon = line.querySelector("svg");
    expect(icon).not.toBeNull();
    // The row's dimming (a disabled row) never fades the reason itself.
    for (let node = line; node && node !== list; node = node.parentElement) {
      expect(["", "1"]).toContain(getComputedStyle(node).opacity);
    }
  }

  it("R7-REASON-CONTRAST: the token passes 4.5:1 on background.paper in light and dark", () => {
    const [group, key] = REASON_TOKEN.split(".");
    for (const p of [LIGHT, DARK]) {
      expect(
        contrast(p[group][key], p.background.paper),
      ).toBeGreaterThanOrEqual(4.5);
      // The one alert colour (the reason mark and the form error).
      expect(
        contrast(p.status.warning.fg, p.background.paper),
      ).toBeGreaterThanOrEqual(4.5);
    }
  });

  it("R7-REASON-CONTRAST: kept rows, disabled rows and the section error share one style (sizes)", async () => {
    const caps = refusedCaps("size", { sizes: COLIMA_SIZES });
    const view = settingsView({
      caps,
      settings: { sizes: ["large", "xl"], defaultSize: "large" },
    });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps, view) });
    await screen.findByTestId("sandbox-settings");
    const list = screen.getByTestId("settings-size");
    const kept = ["large", "xl"].map((id) =>
      screen.getByTestId(`settings-size-${id}-detail`),
    );
    kept.forEach((line) => expectReasonLine(line, list));
    // Remove XL: it becomes a disabled row, with the same reason style.
    fireEvent.click(screen.getByTestId("settings-size-xl"));
    expectReasonLine(screen.getByTestId("settings-size-xl-detail"), list);
    // The section error names the fix, in the one alert colour.
    const error = screen.getByTestId("settings-sizes-error");
    expect(error).toHaveTextContent(KEEP_SMALL);
    expect(getComputedStyle(error).color).toBe(rgb(LIGHT.status.warning.fg));
    const mark = kept[0].querySelector("svg");
    expect(getComputedStyle(mark).color).toBe(rgb(LIGHT.status.warning.fg));
  });

  it("R7-REASON-CONTRAST: a disabled row (not stored) uses the same style as a kept one (templates)", async () => {
    // R8: a host refusal's row shows the template's own customer reason (or
    // none), so Omega agent carries one here.
    const caps = refusedCaps("template", {
      templates: CAPS_V2.templates.map((template) =>
        template.id === "omega-agent"
          ? {
              ...template,
              refusedBy: "host",
              reason: "Its image is larger than this deployment allows.",
            }
          : template,
      ),
    });
    const view = settingsView({
      caps,
      settings: { templates: ["base", "omega-agent"] },
    });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps, view) });
    await screen.findByTestId("sandbox-settings");
    const sizes = screen.getByTestId("settings-size");
    // XL is a disabled row here (the host can't run it, nobody stored it).
    expectReasonLine(screen.getByTestId("settings-size-xl-detail"), sizes);
    expectReasonLine(
      screen.getByTestId("settings-template-omega-agent-detail"),
      screen.getByTestId("settings-template"),
    );
  });

  it("R7-REASON-CONTRAST: a shared reason for unavailable sizes uses the same style", async () => {
    const caps = refusedCaps(
      "size",
      { sizes: NO_SIZES },
      { reason: STORED_SIZES_REASON },
    );
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps) });
    await screen.findByTestId("sandbox-settings");
    const card = screen.getByTestId("settings-sizes");
    expectReasonLine(within(card).getByText(HOST_REASON).parentElement, card);
  });
});

describe("Fix 2: a non-host cause gets its own title", () => {
  it("R7-REASON-TITLE: with the deployment's reason, the title says not available, the reason is the body, no Details line", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: fakeApi({
        list: vi.fn(async () =>
          offList(true, "Sandboxes are paused for maintenance."),
        ),
      }),
    });
    const state = await findRecoveryPanel("REASON");
    expect(within(state).getByRole("heading", { level: 2 })).toHaveTextContent(
      NOT_AVAILABLE_TITLE,
    );
    expect(state).not.toHaveTextContent(OFF_TITLE);
    expect(state).not.toHaveTextContent("Details:");
    const finding = within(state).getByText(
      "Sandboxes are paused for maintenance.",
      { selector: "p" },
    );
    expect(finding).toBeVisible();
    expect(
      within(state).getAllByText(/Sandboxes are paused for maintenance\./),
    ).toEqual([finding]);
    expectNoSetup(state);
    expect(
      within(state).getByRole("button", {
        name: "Copy request for your deployment admin",
      }),
    ).toHaveClass("MuiButton-contained");
    expect(
      within(state).getByRole("button", { name: "Check again" }),
    ).toBeInTheDocument();
  });

  it("R7-REASON-TITLE: a member with a reason keeps Copy request, under the same title", async () => {
    reader.user.organization_role = "Member";
    try {
      renderSandboxes(<SandboxesListPage />, {
        api: fakeApi({
          list: vi.fn(async () =>
            offList(false, "Sandboxes are paused for maintenance."),
          ),
        }),
      });
      const state = await findRecoveryPanel("REASON");
      expect(within(state).getByRole("heading", { level: 2 })).toHaveTextContent(
        NOT_AVAILABLE_TITLE,
      );
      expect(
        within(state).getByRole("button", {
          name: "Copy request for your workspace admin",
        }),
      ).toBeInTheDocument();
    } finally {
      reader.user.organization_role = "Owner";
    }
  });

  it("R7-REASON-TITLE: an answer from an error (503) gets the not-available title; no reason keeps the no-host title", async () => {
    const failed = renderSandboxes(<SandboxSettingsPage />, {
      api: fakeApi({
        settings: vi.fn(async () =>
          Promise.reject(offError("Sandboxes are paused for maintenance.")),
        ),
      }),
    });
    const state = await screen.findByTestId("sandboxes-unavailable");
    expect(within(state).getByRole("heading", { level: 2 })).toHaveTextContent(
      NOT_AVAILABLE_TITLE,
    );
    expect(
      within(state).getByText("Sandboxes are paused for maintenance."),
    ).toBeInTheDocument();
    failed.unmount();
    renderSandboxes(<SandboxesListPage />, {
      api: fakeApi({ list: vi.fn(async () => offList(true)) }),
    });
    const host = await findRecoveryPanel("HOST");
    expect(within(host).getByRole("heading", { level: 2 })).toHaveTextContent(
      OFF_TITLE,
    );
  });

  it("R7-REASON-TITLE: after a check, the absolute check time sits under the actions with the next step", async () => {
    const clock = vi
      .spyOn(Date, "now")
      .mockReturnValue(Date.parse("2026-11-27T14:32:15Z"));
    try {
      renderSandboxes(<SandboxesListPage />, {
        api: fakeApi({
          list: vi.fn(async () =>
            offList(true, "Sandboxes are paused for this region."),
          ),
        }),
      });
      // The confirmed-off answer's noncanonical reason is not shown verbatim.
      const state = await findRecoveryPanel("NEUTRAL");
      const panel = within(state);
      expect(panel.getByText("No reason was confirmed.")).toBeVisible();
      expect(state).not.toHaveTextContent(
        "Sandboxes are paused for this region.",
      );
      const result = panel.getByRole("status", {
        name: "Sandboxes availability check",
      });
      expect(result).toHaveAttribute("data-outcome", "");
      fireEvent.click(panel.getByRole("button", { name: "Check again" }));
      await waitFor(() =>
        expect(result).toHaveAttribute("data-outcome", "same"),
      );
      const stamp = within(result).getByText("27 Nov 2026, 14:32:15 UTC");
      expect(stamp.parentElement).toHaveTextContent(
        /^Still unavailable — checked 27 Nov 2026, 14:32:15 UTC$/,
      );
      expect(stamp).toHaveStyle({ whiteSpace: "nowrap" });
      expect(getComputedStyle(stamp.closest("p")).color).toBe(
        rgb(LIGHT.text.primary),
      );
      const next = within(result).getByText(
        "Share the request with your deployment admin.",
      );
      expect(getComputedStyle(next).color).toBe(rgb(LIGHT.text.secondary));
      expect(panel.getByTestId("recovery-actions").nextElementSibling).toBe(
        result,
      );
    } finally {
      clock.mockRestore();
    }
  });

  it.each([
    ["EE's default", undefined],
    ["a stock 503 line", "Service unavailable."],
  ])(
    "R7-503-BODY (%s): a generic 503 shows the unknown cause, deployment admin guidance and the status",
    async (_name, message) => {
      renderSandboxes(<SandboxesListPage />, {
        api: fakeApi({
          list: vi.fn(() =>
            listAnswer(503, {
              code: "sandboxes_unavailable",
              message:
                message ?? "Sandboxes are not enabled on this deployment.",
            }),
          ),
        }),
      });
      const state = await findRecoveryPanel("SERVICE");
      const panel = within(state);
      expect(
        panel.getByRole("heading", {
          level: 2,
          name: "Sandboxes are unavailable",
        }),
      ).toBeInTheDocument();
      expect(
        panel.getByText(
          "We don't know what's preventing Sandboxes from opening.",
        ),
      ).toBeVisible();
      expect(
        panel.getByText(
          "Ask your deployment admin (the person who runs Future AGI for your organization) to check Sandboxes and restore access.",
        ),
      ).toBeVisible();
      const status = panel.getByTestId("recovery-visible-status");
      expect(status).toHaveTextContent(/^Status: 503 — unavailable$/);
      expect(status).toBeVisible();
      const preview = panel.getByRole("button", {
        name: "Show what will be copied",
      });
      expect(preview).toHaveAttribute("aria-expanded", "false");
      expect(panel.queryByTestId("recovery-preview")).not.toBeInTheDocument();
      expect(state).not.toHaveTextContent("Details:");
      fireEvent.click(preview);
      const details = panel.getByTestId("recovery-preview");
      expect(details).toHaveTextContent("For: your deployment admin");
      expect(
        within(details).getByText("Sandboxes availability", { selector: "dd" }),
      ).toBeVisible();
      expect(details).not.toHaveTextContent(/Status|503/);
      expect(panel.getAllByText(/^Status: 503 — unavailable$/)).toEqual([
        status,
      ]);
    },
  );

  it("R7-SETTINGS-SUBTITLE: Settings in the off state never mentions a host in its subtitle", async () => {
    renderSandboxes(<SandboxSettingsPage />, {
      api: fakeApi({
        settings: vi.fn(async () =>
          settingsView({ caps: offCaps(true, null) }),
        ),
      }),
    });
    await screen.findByTestId("sandboxes-unavailable");
    const heading = screen.getByRole("heading", { level: 1 });
    const header = heading.parentElement;
    await waitFor(() => expect(header).toHaveTextContent(OFF_SUBTITLE));
    expect(header).not.toHaveTextContent(/host/i);
  });
});

describe("Fix 3: the off state's buttons keep their look", () => {
  it.each(["light", "dark"])(
    "R7-PRIMARY-HOVER (%s): the primary uses themed rest and hover fills, and keyboard focus still shows a ring",
    async (mode) => {
      renderThemed(<SandboxesListPage />, {
        api: fakeApi({ list: vi.fn(async () => offList(true)) }),
        mode,
      });
      const state = await findRecoveryPanel("HOST");
      const primary = within(state).getByRole("button", {
        name: "Copy request for your deployment admin",
      });
      // DS D1: light uses #7857FC (LIGHT.primary), dark uses #EFEFF1 (DARK.primary).
      const fill = mode === "dark" ? DARK.primary : LIGHT.primary;
      expect(primary).toHaveClass("MuiButton-contained");
      expect(getComputedStyle(primary).backgroundColor).toBe(rgb(fill.main));
      const rules = rulesFor(emotionClass(primary));
      const hover = lastBackground(
        rules,
        (rule) => rule.selector.includes(":hover") && !rule.media,
      );
      expect(hover).toBe(rgb(fill.dark));
      expect(
        rules.some(
          (rule) =>
            rule.selector.includes("Mui-focusVisible") &&
            /solid/.test(rule.style.getPropertyValue("outline")),
        ),
      ).toBe(true);
    },
  );

  it.each(["light", "dark"])(
    "R7-CHECK-AGAIN-OUTLINED (%s): Check again is outlined and keeps its rest fill on touch",
    async (mode) => {
      renderThemed(<SandboxesListPage />, {
        api: fakeApi({ list: vi.fn(async () => offList(true)) }),
        mode,
      });
      const state = await findRecoveryPanel("HOST");
      const button = within(state).getByRole("button", { name: "Check again" });
      expect(button).toHaveClass("MuiButton-outlined", "MuiButton-sizeMedium");
      const idle = getComputedStyle(button).backgroundColor;
      const rules = rulesFor(emotionClass(button));
      expect(rules.length).toBeGreaterThan(0);
      const touchHover = lastBackground(
        rules,
        (rule) =>
          rule.selector.includes(":hover") &&
          rule.media &&
          /hover:\s*none/.test(rule.media),
      );
      expect(touchHover).not.toBeNull();
      expect(touchHover).toBe(idle);
    },
  );

  it("R7-CHECK-AGAIN-OUTLINED: busy, a 16px spinner sits in the start-icon slot, the same box as the idle icon", async () => {
    let pending = null;
    const list = vi.fn(async () => {
      if (pending) await pending.promise;
      return offList(true);
    });
    renderSandboxes(<SandboxesListPage />, { api: fakeApi({ list }) });
    const state = await findRecoveryPanel("HOST");
    const button = within(state).getByRole("button", { name: "Check again" });
    const idleSlot = button.querySelector(".MuiButton-startIcon");
    expect(idleSlot).not.toBeNull();
    const idleBox = idleSlot.firstElementChild;
    expect(idleBox).toHaveStyle({ width: "16px", height: "16px" });
    expect(within(idleSlot).queryByRole("progressbar")).not.toBeInTheDocument();
    pending = deferred();
    try {
      fireEvent.click(button);
      const busy = await within(state).findByRole("button", {
        name: "Checking…",
      });
      expect(busy).toBe(button);
      expect(busy).toHaveAttribute("aria-busy", "true");
      expect(busy).toHaveAttribute("aria-disabled", "true");
      const slot = busy.querySelector(".MuiButton-startIcon");
      const spinner = within(slot).getByRole("progressbar");
      expect(slot.firstElementChild).toHaveStyle({
        width: "16px",
        height: "16px",
        display: "inline-flex",
      });
      expect(busy).toHaveClass("MuiButton-outlined");
      expect(spinner).toHaveStyle({ width: "16px", height: "16px" });
    } finally {
      await act(async () => pending.resolve());
    }
  });
});

describe("Fix 4: the refusal names what can't run", () => {
  it("R7-NAMED-TITLE (sizes, plural): Settings names Large and XL and leaves each reason on the Sizes card", async () => {
    const caps = refusedCaps("size", { sizes: COLIMA_SIZES });
    const view = settingsView({
      caps,
      settings: { sizes: ["large", "xl"], defaultSize: "large" },
    });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps, view) });
    const banner = await screen.findByTestId("sandbox-settings-refusal");
    expect(banner).toHaveTextContent(
      "Large and XL can't run on this deployment",
    );
    expect(banner).not.toHaveTextContent(HOST_REASON);
    expect(banner).not.toHaveTextContent(CEILING_REASON);
    const sizes = screen.getByTestId("settings-sizes");
    expect(sizes).toHaveTextContent(HOST_REASON);
    expect(sizes).toHaveTextContent(CEILING_REASON);
    expect(banner).not.toHaveTextContent("This workspace offers only");
    expect(banner).not.toHaveTextContent("This size isn't available here");
  });

  it("R7-NAMED-TITLE (sizes, singular): one size, with its reason on the Sizes card", async () => {
    const caps = refusedCaps("size", { sizes: COLIMA_SIZES });
    const view = settingsView({
      caps,
      settings: { sizes: ["large"], defaultSize: "large" },
    });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps, view) });
    const banner = await screen.findByTestId("sandbox-settings-refusal");
    expect(banner).toHaveTextContent("Large can't run on this deployment");
    expect(within(banner).queryByText(HOST_REASON)).not.toBeInTheDocument();
    expect(screen.getByTestId("settings-sizes")).toHaveTextContent(HOST_REASON);
  });

  it("R7-NAMED-TITLE (sizes, three): A, B and C", async () => {
    const caps = refusedCaps("size", { sizes: THREE_SIZES });
    const view = settingsView({
      caps,
      settings: { sizes: ["medium", "large", "xl"] },
    });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps, view) });
    const banner = await screen.findByTestId("sandbox-settings-refusal");
    expect(banner).toHaveTextContent(
      "Medium, Large and XL can't run on this deployment",
    );
  });

  it("R7-NAMED-TITLE (templates): Settings names Omega agent with its own reason", async () => {
    const caps = refusedCaps("template");
    const view = settingsView({
      caps,
      settings: { templates: ["base", "omega-agent"] },
    });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps, view) });
    const banner = await screen.findByTestId("sandbox-settings-refusal");
    expect(banner).toHaveTextContent(
      "Omega agent can't run on this deployment",
    );
    // R8: EE's reason for Omega agent is for the people who run the
    // deployment, so there is no reason line, and none that restates the title.
    expect(banner).not.toHaveTextContent(TEMPLATE_HOST_REASON);
    expect(banner).not.toHaveTextContent("This workspace offers only");
  });

  it("R7-NAMED-TITLE (list): the list names them too from the same settings read", async () => {
    const caps = refusedCaps("size", { sizes: COLIMA_SIZES });
    const view = settingsView({
      caps,
      settings: { sizes: ["large", "xl"], defaultSize: "large" },
    });
    renderSandboxes(<SandboxesListPage />, { api: apiFor(caps, view) });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await waitFor(() =>
      expect(banner).toHaveTextContent(
        "Large and XL can't run on this deployment",
      ),
    );
  });

  it("R7-NAMED-TITLE (fallback): with no settings view, the generic title and EE's reason", async () => {
    const caps = refusedCaps("size", { sizes: COLIMA_SIZES });
    const api = fakeApi({
      list: vi.fn(async () => ({ schemaVersion: SCHEMA, sandboxes: [], caps })),
      settings: vi.fn(async () =>
        Promise.reject(
          new OmegaError({ state: "refused", status: 403, code: "forbidden" }),
        ),
      ),
    });
    renderSandboxes(<SandboxesListPage />, { api });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await waitFor(() => expect(api.settings).toHaveBeenCalled());
    await settle();
    // R9: no stored list to say what is offered; Small and Medium can run.
    expect(banner).toHaveTextContent(
      "This workspace's sizes can't run on this deployment",
    );
    expect(banner).toHaveTextContent(
      "This workspace offers only Large and XL, and none of them can run here.",
    );
  });

  it("R7-NO-THIRD-PERSON-ADMIN: an admin is never sent to a workspace admin, on the list, Settings or the drawer", async () => {
    const caps = refusedCaps("size", { sizes: COLIMA_SIZES });
    const failing = () =>
      fakeApi({
        list: vi.fn(async () => ({
          schemaVersion: SCHEMA,
          sandboxes: [],
          caps,
        })),
        settings: vi.fn(async () =>
          Promise.reject(
            new OmegaError({
              state: "refused",
              status: 403,
              code: "forbidden",
            }),
          ),
        ),
      });
    // No settings view: EE's reason without its sentence about admins.
    const list = renderSandboxes(<SandboxesListPage />, { api: failing() });
    let banner = await screen.findByTestId("sandboxes-create-refusal");
    await settle();
    expect(banner.textContent).not.toMatch(THIRD_PERSON_ADMIN);
    expect(banner).not.toHaveTextContent("Details:");
    list.unmount();

    const drawer = renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={caps}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
      { api: failing() },
    );
    banner = await screen.findByTestId("create-sandbox-drawer");
    await settle();
    expect(banner.textContent).not.toMatch(THIRD_PERSON_ADMIN);
    drawer.unmount();

    renderSandboxes(<SandboxSettingsPage />, {
      api: apiFor(
        caps,
        settingsView({
          caps,
          settings: { sizes: ["large", "xl"], defaultSize: "large" },
        }),
      ),
    });
    banner = await screen.findByTestId("sandbox-settings-refusal");
    expect(banner.textContent).not.toMatch(THIRD_PERSON_ADMIN);
    // Never pointed at the page it is on.
    expect(banner).not.toHaveTextContent("Sandbox settings");
    expect(
      within(banner).queryByTestId("sandbox-settings-refusal-action"),
    ).not.toBeInTheDocument();
  });

  it("R7-NO-THIRD-PERSON-ADMIN: on Settings with no runnable size, there is no Go to", async () => {
    const caps = refusedCaps("size", { sizes: NO_SIZES });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps) });
    const banner = await screen.findByTestId("sandbox-settings-refusal");
    expect(within(banner).queryByText(/^Go to/)).toBeNull();
    expect(banner.textContent).not.toMatch(THIRD_PERSON_ADMIN);
    expect(banner).not.toHaveTextContent("Sandbox settings");
  });

  it("R7-OPONLY-CONSISTENT: the banner never names a template the Settings card doesn't show", async () => {
    const templates = CAPS_V2.templates.map((template) =>
      template.id === "browser"
        ? {
            ...template,
            available: false,
            refusedBy: "host",
            reason: "Not on the host.",
          }
        : template,
    );
    const caps = refusedCaps("template", { templates });
    const view = settingsView({
      caps,
      operator: {
        ...settingsView().operator,
        templates: ["base", "python-data", "browser"],
      },
      settings: { templates: ["omega-agent", "browser"] },
    });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps, view) });
    const banner = await screen.findByTestId("sandbox-settings-refusal");
    expect(banner).toHaveTextContent("Browser can't run on this deployment");
    expect(banner).not.toHaveTextContent("Omega agent");
    expect(screen.getByTestId("settings-templates")).not.toHaveTextContent(
      "Omega agent",
    );
  });

  it("R7-OPONLY-CONSISTENT: with nothing the card shows, the generic title and EE's reason", async () => {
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
    // R8: one stored template the card can't show: the singular title.
    expect(banner).toHaveTextContent(
      "This template can't run on this deployment",
    );
    expect(banner).toHaveTextContent(
      "This workspace offers only Omega agent, and it can't run here.",
    );
  });
});

describe("Fix 5: nothing-runnable banners", () => {
  it("R7-NOTHING-RUNNABLE-ACTIONS: an admin gets Learn more and Check again", async () => {
    const caps = refusedCaps("size", { sizes: NO_SIZES });
    const api = apiFor(caps);
    renderSandboxes(<SandboxesListPage />, { api });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await waitFor(() => expect(api.settings).toHaveBeenCalled());
    await settle();
    expect(
      within(banner).getByRole("link", { name: /Learn more/ }),
    ).toHaveAttribute("href", SELF_HOST_DOCS);
    const check = within(banner).getByRole("button", { name: "Check again" });
    expect(check).toHaveClass("MuiButton-outlined");
    expect(banner).toHaveTextContent(DEPLOYMENT_ADMIN);
    expect(banner).not.toHaveTextContent(/whoever/i);
    fireEvent.click(check);
    await waitFor(() => expect(api.list).toHaveBeenCalledTimes(2));
  });

  it("R7-NOTHING-RUNNABLE-ACTIONS: a member can copy a request and check again", async () => {
    const caps = refusedCaps("size", { sizes: NO_SIZES }, { canEdit: false });
    const api = apiFor(caps, settingsView({ caps, canEdit: false }));
    renderSandboxes(<SandboxesListPage />, { api });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await waitFor(() => expect(api.settings).toHaveBeenCalled());
    await settle();
    expect(
      within(banner).getByRole("link", { name: /Learn more/ }),
    ).toBeInTheDocument();
    expect(
      within(banner).getByRole("button", { name: /Copy request/ }),
    ).toBeInTheDocument();
    expect(
      within(banner).getByRole("button", { name: "Check again" }),
    ).toBeInTheDocument();
    expect(banner).toHaveTextContent(DEPLOYMENT_ADMIN);
  });

  it("R7-NOTHING-RUNNABLE-ACTIONS: New sandboxes can't be created appears once; the empty state says No sandboxes", async () => {
    const caps = refusedCaps("size", { sizes: NO_SIZES });
    renderSandboxes(<SandboxesListPage />, { api: apiFor(caps) });
    await screen.findByTestId("sandboxes-create-refusal");
    const empty = await screen.findByTestId("sandboxes-empty");
    expect(within(empty).getByRole("heading", { level: 2 })).toHaveTextContent(
      /^No sandboxes$/,
    );
    const count = document.body.textContent.split(CREATE_BLOCKED_LINE).length;
    expect(count - 1).toBe(1);
    expect(screen.getByTestId("new-sandbox")).toHaveAttribute(
      "aria-describedby",
      "sandboxes-create-refusal",
    );
  });
});

describe("Fix 6: Settings", () => {
  it("R7-DEFAULTS-PLACEHOLDER: with nothing runnable the default selects are disabled and say so", async () => {
    const caps = refusedCaps("size", {
      sizes: NO_SIZES,
      templates: NO_TEMPLATES,
    });
    renderSandboxes(<SandboxSettingsPage />, { api: apiFor(caps) });
    await screen.findByTestId("sandbox-settings");
    const sizeSelect = within(screen.getByTestId("settings-sizes")).getByRole(
      "combobox",
    );
    expect(sizeSelect).toHaveAccessibleDescription("No size can run here");
    expect(sizeSelect).toHaveAttribute("aria-disabled", "true");
    const templateSelect = within(
      screen.getByTestId("settings-templates"),
    ).getByRole("combobox");
    expect(templateSelect).toHaveAccessibleDescription(
      "No template can run here",
    );
    expect(templateSelect).toHaveAttribute("aria-disabled", "true");
  });

  it("R7-SUBTITLE-NARROW: no 'You can narrow them here' when every item is disabled", async () => {
    const caps = refusedCaps("size", {
      sizes: NO_SIZES,
      templates: NO_TEMPLATES,
    });
    const view = settingsView({
      caps,
      operator: { ...settingsView().operator, images: [] },
    });
    const page = renderSandboxes(<SandboxSettingsPage />, {
      api: apiFor(caps, view),
    });
    await screen.findByTestId("sandbox-settings");
    const header = screen.getByRole("heading", { level: 1 }).parentElement;
    await waitFor(() =>
      expect(header).toHaveTextContent("What people in this workspace"),
    );
    expect(header).not.toHaveTextContent(NARROW);
    page.unmount();

    renderSandboxes(<SandboxSettingsPage />);
    await screen.findByTestId("sandbox-settings");
    await waitFor(() =>
      expect(
        screen.getByRole("heading", { level: 1 }).parentElement,
      ).toHaveTextContent(NARROW),
    );
  });
});

describe("Fix 7: Copied", () => {
  it("R7-COPIED-CENTRED: the Copied label and icon stay in place; the icon passes 3:1 in dark", async () => {
    reader.user.organization_role = "Member";
    try {
      renderThemed(<SandboxesListPage />, {
        api: fakeApi({ list: vi.fn(async () => offList(false)) }),
        mode: "dark",
      });
      const state = await findRecoveryPanel("HOST");
      const panel = within(state);
      const request = "Copy request for your workspace admin";
      const button = panel.getByRole("button", { name: request });
      const idleLabel = within(button).getByText(request);
      const copiedLabel = within(button).getByText("Copied");
      const startIcon = button.querySelector(".MuiButton-startIcon");
      const iconBox = startIcon.firstElementChild;
      const idleGlyph = iconBox.querySelector("svg").innerHTML;
      expect(copiedLabel).not.toBeVisible();
      expect(iconBox).toHaveStyle({ width: "16px", height: "16px" });
      fireEvent.click(button);
      const status = panel.getByTestId("recovery-copy-status");
      await waitFor(() =>
        expect(status).toHaveTextContent(
          /^Request copied\. Paste it to your workspace admin\.$/,
        ),
      );
      expect(status).toHaveAttribute("aria-live", "polite");
      expect(panel.getByRole("button", { name: "Copied" })).toBe(button);
      expect(button).toHaveClass("MuiButton-outlined");
      expect(copiedLabel).toBeVisible();
      expect(idleLabel).not.toBeVisible();
      // Overlaying the labels reserves the widest label even when it is hidden.
      expect(idleLabel.parentElement).toBe(copiedLabel.parentElement);
      expect(copiedLabel.parentElement).toHaveStyle({ display: "grid" });
      for (const label of [idleLabel, copiedLabel]) {
        expect(getComputedStyle(label).getPropertyValue("grid-area")).toMatch(
          /^1\s*\/\s*1$/,
        );
      }
      expect(button.querySelector(".MuiButton-startIcon").firstElementChild).toBe(
        iconBox,
      );
      expect(iconBox.querySelector("svg").innerHTML).not.toBe(idleGlyph);
      // Iconify paints the glyph with currentColor; the start slot sets it.
      expect(
        contrast(
          getComputedStyle(startIcon).color,
          getComputedStyle(button).backgroundColor,
        ),
      ).toBeGreaterThanOrEqual(3);
    } finally {
      reader.user.organization_role = "Owner";
    }
  });
});

describe("Fix 8: the empty state's title", () => {
  it("R7-EMPTY-TITLE: the off state's title is drawn at m1", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: fakeApi({ list: vi.fn(async () => offList(true)) }),
    });
    const state = await findRecoveryPanel("HOST");
    const title = within(state).getByRole("heading", {
      level: 2,
      name: OFF_TITLE,
    });
    expect(title).toHaveClass("MuiTypography-m1");
  });
});
