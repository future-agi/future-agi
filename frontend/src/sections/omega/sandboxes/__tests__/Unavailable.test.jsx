import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared";
import { OmegaError } from "src/sections/omega/shared/omegaStates";

import { createSandboxesApi } from "../api/sandboxesApi";
import { errorCopy } from "../components/SandboxErrorState";
import FilesTab from "../detail/FilesTab";
import {
  CAPS,
  CAPS_V2,
  PROVIDER,
  fakeApi,
  renderSandboxes,
  sandboxView,
} from "./helpers";
import { session, workspace } from "./session-mock";

let viewerRole;

vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useSafeAuthContext: () => ({ authenticated: false, role: viewerRole }),
}));
vi.mock("src/components/iconify", async (importOriginal) => {
  const { default: Iconify } = await importOriginal();
  const { createElement, forwardRef } = await import("react");
  // Preserve the real SVG and record the glyph name on its DOM element.
  const TracedIcon = forwardRef((props, ref) =>
    createElement(Iconify, { ...props, ref, "data-glyph": props.icon }),
  );
  TracedIcon.propTypes = Iconify.propTypes;
  TracedIcon.displayName = "TracedIcon";
  return { default: TracedIcon };
});
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { default: SandboxesListPage } = await import("../SandboxesListPage");
const { default: SandboxDetailPage } = await import("../SandboxDetailPage");
const { default: SandboxSettingsPage } = await import(
  "../settings/SandboxSettingsPage"
);

beforeEach(() => {
  Object.assign(session, {
    state: "ready",
    code: null,
    title: null,
    message: null,
    retryAfter: null,
  });
});

const SCHEMA = "omega-workspace-sandboxes/v1";
const OFF_TITLE = "Sandboxes are off on this deployment";
const OFF_NEEDS = "No sandbox host is connected.";
const OFF_NEEDS_MEMBER =
  "Agents can't run code in sandboxes. Ask your workspace admin (an Owner or Admin of this workspace) to get Sandboxes working.";
const MEMBER_SHOWN =
  "Agents can't run code in sandboxes. Ask your workspace admin";
const EE_DEFAULT_REASON = "Sandboxes are not enabled on this deployment.";
// R7: with the deployment's reason (or an older EE's 503), the title is
// "not available on this deployment" instead of the no-host title; the reason
// is the body, or for a 503 with none, where the answer came from.
const OFF_RIGHT_NOW = "Sandboxes are unavailable on this deployment";
const SERVICE_TITLE = "Sandboxes service is unavailable";
const SERVICE_OFF_TITLE = "Sandboxes are unavailable";
const SERVICE_FINDING =
  "We don't know what's preventing Sandboxes from opening.";
const NEUTRAL_FINDING = "No reason was confirmed.";
const ARTIFACT_REASON =
  "Sandboxes need the artifact store and the accounts plane; this deployment has neither wired.";
const ARTIFACT_FINDING =
  "Sandboxes need file storage and account services, and neither is connected.";
const HOST_BLOCK = "Can't create sandboxes: no sandbox host is connected.";
const SERVICE_BLOCK = "Can't create sandboxes: Sandboxes are unavailable.";

/**
 * EE's caps on an install with no sandbox backend: nothing on offer,
 * network off only, the built-in running limit, and a create refusal coded
 * `sandboxes_unavailable` with the deployment's reason.
 */
function offCaps(reason = EE_DEFAULT_REASON, { canEdit = false } = {}) {
  return {
    ...CAPS,
    defaultImage: null,
    images: [],
    sizes: [],
    defaultSize: null,
    templates: [],
    defaultTemplate: null,
    customLimits: false,
    limits: {
      default: { cpus: 0.1, memoryMb: 64, pidsLimit: 16 },
      min: { cpus: 0.1, memoryMb: 64, pidsLimit: 16 },
      max: { cpus: 0.1, memoryMb: 64, pidsLimit: 16 },
    },
    networkModes: ["none"],
    defaultNetwork: "none",
    networkUnavailableReason: null,
    networkUnavailableCode: null,
    maxActiveSandboxes: 10,
    settings: { canEdit },
    createRefusal: {
      field: "deployment",
      code: "sandboxes_unavailable",
      reason,
    },
  };
}

/** `GET /workspace/sandboxes` there: 200, no sandboxes, no provider. */
const offList = (reason, options) => ({
  schemaVersion: SCHEMA,
  sandboxes: [],
  caps: offCaps(reason, options),
});

/** `GET /workspace/sandboxes/settings` there: 200, nothing anyone can save. */
const offSettings = (reason, { canEdit = false } = {}) => ({
  schemaVersion: SCHEMA,
  settings: {},
  operator: {
    templates: [],
    defaultTemplate: null,
    images: [],
    sizes: [],
    defaultSize: null,
    allowNetwork: false,
    maxActivePerWorkspace: 10,
    idleTtlSeconds: 1800,
    customLimits: false,
  },
  canEdit,
  caps: offCaps(reason, { canEdit }),
});

/** Every other route there: 409 with the same body the old 503 carried. */
const OFF_409_BODY = {
  schemaVersion: SCHEMA,
  error: { code: "sandboxes_unavailable", message: EE_DEFAULT_REASON },
};

/**
 * EE's 503 when this deployment runs its sandboxes on a separate sandbox
 * machine and that machine is out: the same code, with the cause in
 * `detail.reason`.
 */
const machineOut = (reason, message) => ({
  schemaVersion: SCHEMA,
  error: { code: "sandboxes_unavailable", message, detail: { reason } },
});
const UNREACHABLE = machineOut(
  "sandbox_host_unreachable",
  "Sandboxes are unavailable right now: this deployment could not reach its sandbox machine. Try again shortly.",
);
const REFUSED = machineOut(
  "sandbox_host_refused",
  "Sandboxes are unavailable right now: this deployment's sandbox machine did not accept its requests. The reason is in the server log for an operator.",
);
/** Sandboxes off, with a reason that is not a sandbox machine being out. */
const OFF_OTHER_REASON = {
  schemaVersion: SCHEMA,
  error: {
    code: "sandboxes_unavailable",
    message: EE_DEFAULT_REASON,
    detail: { reason: "sandboxes_not_configured" },
  },
};
const CANT_BE_REACHED = "Sandboxes can't be reached right now.";
const TEMPORARILY_UNAVAILABLE = "Sandboxes are temporarily unavailable.";

const BASE = "/omega/api";
const LIST = `${BASE}/workspace/sandboxes`;
const mintAssertion = vi.fn(async () => ({
  token: "omega_delegate_test.a.b",
  expiresAt: Date.now() + 45_000,
}));
const json = (status, body) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });

/** The real client and sandboxes API over a fetch that answers like EE. */
function realApi(answer) {
  const fetchImpl = vi.fn(async (url) => answer(String(url)));
  const { omegaJson, omegaFetch } = createOmegaClient({
    basePath: BASE,
    fetchImpl,
    mintAssertion,
  });
  return { api: createSandboxesApi({ omegaJson, omegaFetch }), fetchImpl };
}

/** The real client over a fetch that answers the sandbox list with `body`. */
function listAnswering(status, body) {
  return realApi((url) => {
    if (url === LIST) return json(status, body);
    throw new TypeError(`Unexpected request to ${url}`);
  });
}

const advance = (ms) => act(() => vi.advanceTimersByTimeAsync(ms));

/** No warning, error or creation path. List off states still show the disabled entry. */
function expectCalm(createReason) {
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByTestId("sandbox-error-state")).toBeNull();
  expect(screen.queryByTestId("sandboxes-create-refusal")).toBeNull();
  expect(screen.queryByTestId("sandbox-settings-refusal")).toBeNull();
  if (createReason) {
    const [entry] = screen.getAllByTestId("new-sandbox");
    expect(screen.getAllByTestId("new-sandbox")).toHaveLength(1);
    expect(entry).toBeDisabled();
    expect(entry).toHaveAccessibleDescription(createReason);
    fireEvent.click(entry);
  } else {
    expect(screen.queryByTestId("new-sandbox")).toBeNull();
  }
  expect(screen.queryByTestId("create-sandbox-drawer")).toBeNull();
}

describe("Sandboxes list on a deployment with no sandboxes set up", () => {
  it("renders the unavailable state as the page's normal answer: disabled New sandbox, no warning, no error", async () => {
    const { api, fetchImpl } = listAnswering(200, offList());
    renderSandboxes(<SandboxesListPage />, { api });
    const state = await findRecoveryPanel("HOST");
    expect(
      within(state).getByRole("heading", { name: OFF_TITLE }),
    ).toBeVisible();
    expect(within(state).getByText(OFF_NEEDS)).toBeVisible();
    expect(
      within(state).getByText(
        "Send the copied request to your workspace admin (an Owner or Admin of this workspace) so they can ask the person who runs Future AGI for your organization to connect a sandbox host to this deployment.",
      ),
    ).toBeVisible();
    expect(state).not.toHaveTextContent(/Omega|operator|try again/i);
    expect(
      within(state).queryByRole("button", { name: /try again|new sandbox/i }),
    ).toBeNull();
    expectCalm(HOST_BLOCK);
    expect(screen.queryByTestId("sandboxes-empty")).toBeNull();
    expect(screen.queryByText("No sandboxes yet")).toBeNull();
    expect(screen.queryByTestId("sandboxes-active-count")).toBeNull();
    expect(screen.queryByTestId("sandbox-settings-link")).toBeNull();
    expect(screen.getByTestId("omega-tab-sandboxes")).toHaveTextContent(
      "Sandboxes",
    );
    expect(fetchImpl).toHaveBeenCalledTimes(1);
  });

  it.each([
    [
      "names the canonical cause for a recognized deployment reason",
      ARTIFACT_REASON,
      ARTIFACT_FINDING,
      OFF_RIGHT_NOW,
      "Can't create sandboxes: file storage and account services aren't connected.",
    ],
    [
      "never shows a reason meant for the operator",
      "No container binding is configured. An operator sets OMEGA_SANDBOX_BINDING.",
      NEUTRAL_FINDING,
      OFF_TITLE,
      SERVICE_BLOCK,
    ],
  ])("%s", async (_name, reason, shown, title, createReason) => {
    const { api } = listAnswering(200, offList(reason));
    renderSandboxes(<SandboxesListPage />, { api });
    const state = await findRecoveryPanel();
    expect(within(state).getByRole("heading", { name: title })).toBeVisible();
    expect(within(state).getByText(shown)).toBeVisible();
    expect(state).not.toHaveTextContent(reason);
    expect(state).not.toHaveTextContent(/operator|binding|OMEGA_/i);
    expectCalm(createReason);
  });

  it("reads EE's real 200 answer, which carries no provider, through the Omega client", async () => {
    const { api, fetchImpl } = realApi((url) => {
      if (url === `${BASE}/workspace/sandboxes`) return json(200, offList());
      throw new TypeError(`Unexpected request to ${url}`);
    });
    renderSandboxes(<SandboxesListPage />, { api });
    const state = await screen.findByTestId("sandboxes-recovery");
    expect(state).toHaveAttribute("data-cause", "HOST");
    expect(
      within(state).getByRole("heading", { level: 2, name: OFF_TITLE }),
    ).toBeInTheDocument();
    expect(within(state).getByText(OFF_NEEDS)).toBeInTheDocument();
    expect(screen.queryByTestId("sandboxes-unavailable")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByTestId("sandbox-error-state")).toBeNull();
    expect(screen.queryByTestId("sandboxes-create-refusal")).toBeNull();
    expect(screen.queryByTestId("sandbox-settings-refusal")).toBeNull();
    const create = screen.getByTestId("new-sandbox");
    expect(create).toBeDisabled();
    expect(create).toHaveAccessibleDescription(
      "Can't create sandboxes: no sandbox host is connected.",
    );
    expect(screen.queryByTestId("create-sandbox-drawer")).toBeNull();
    expectCalm(HOST_BLOCK);
    expect(fetchImpl).toHaveBeenCalledTimes(1);
  });

  it("decides from the refusal's code, never from the running limit or the sizes", async () => {
    const reason = "This workspace offers only XL, and it cannot run here.";
    const api = fakeApi({
      list: vi.fn(async () => ({
        sandboxes: [],
        caps: {
          ...CAPS_V2,
          sizes: [],
          maxActiveSandboxes: 1,
          createRefusal: { field: "size", reason },
        },
        provider: PROVIDER,
      })),
    });
    renderSandboxes(<SandboxesListPage />, { api });
    const refusal = await screen.findByTestId("sandboxes-create-refusal");
    expect(refusal).toHaveTextContent(reason);
    expect(screen.getByTestId("sandboxes-empty")).toBeInTheDocument();
    expect(screen.queryByTestId("sandboxes-unavailable")).toBeNull();
    expect(screen.queryByTestId("sandboxes-recovery")).toBeNull();
  });

  it("renders the service off state for an older EE that answers 503", async () => {
    const { api } = listAnswering(503, OFF_409_BODY);
    renderSandboxes(<SandboxesListPage />, { api });
    const state = await findRecoveryPanel("SERVICE");
    expect(
      within(state).getByRole("heading", { name: SERVICE_OFF_TITLE }),
    ).toBeVisible();
    expect(state).not.toHaveTextContent(OFF_TITLE);
    expect(within(state).getByText(SERVICE_FINDING)).toBeVisible();
    expectCalm(SERVICE_BLOCK);
  });

  it("still lists the workspace's sandboxes when sandboxes are set up", async () => {
    const api = fakeApi({
      list: vi.fn(async () => ({
        sandboxes: [sandboxView()],
        caps: CAPS,
        provider: PROVIDER,
      })),
    });
    renderSandboxes(<SandboxesListPage />, { api });
    expect(await screen.findAllByTestId("sandbox-row")).toHaveLength(1);
    expect(screen.queryByTestId("sandboxes-unavailable")).toBeNull();
    expect(screen.queryByTestId("sandboxes-recovery")).toBeNull();
  });
});

describe("Sandbox settings on a deployment with no sandboxes set up", () => {
  it("shows the same unavailable state, with no form, no role notice and no Save", async () => {
    const api = fakeApi({ settings: vi.fn(async () => offSettings()) });
    renderSandboxes(<SandboxSettingsPage />, { api });
    const state = await screen.findByTestId("sandboxes-unavailable");
    expect(state).toHaveTextContent(OFF_TITLE);
    expect(state).toHaveTextContent(MEMBER_SHOWN);
    expect(screen.queryByTestId("sandbox-settings")).toBeNull();
    expect(screen.queryByTestId("sandbox-settings-readonly")).toBeNull();
    expect(screen.queryByText(/Only workspace owners and admins/)).toBeNull();
    expect(screen.queryByRole("button", { name: /save/i })).toBeNull();
    expectCalm();
  });

  it("shows the same state for an older EE that answers 503", async () => {
    const api = fakeApi({
      settings: vi.fn(async () => {
        throw new OmegaError({
          state: "unavailable",
          status: 503,
          code: "sandboxes_unavailable",
          message: EE_DEFAULT_REASON,
        });
      }),
    });
    renderSandboxes(<SandboxSettingsPage />, { api });
    const state = await screen.findByTestId("sandboxes-unavailable");
    // R7: an older EE's 503 is titled not available.
    expect(state).toHaveTextContent(SERVICE_TITLE);
    expect(screen.queryByTestId("sandbox-settings")).toBeNull();
    expectCalm();
  });

  it("keeps the form when sandboxes are set up", async () => {
    renderSandboxes(<SandboxSettingsPage />);
    expect(await screen.findByTestId("sandbox-settings")).toBeInTheDocument();
    expect(screen.queryByTestId("sandboxes-unavailable")).toBeNull();
  });
});

/** EE's reason when it runs sandboxes on its sandbox machine only. */
const REMOTE_ONLY_REASON =
  "Sandboxes are not available on this deployment: it runs sandboxes on its sandbox machine only, and builds no local container engine.";
const OLD_OFF_NEEDS =
  "An administrator enables a sandbox host for this deployment.";
const SELF_HOST_DOCS = "https://docs.futureagi.com/docs/self-hosting";
const OPEN_SETTINGS = "Open Sandboxes settings";
const SET_UP = "Set up a sandbox host";
const COPY_REQUEST = "Copy request for your workspace admin";
const SETTINGS_PATH = "/dashboard/settings/sandboxes";

/**
 * The one primary next step under the off state: the setup docs for someone
 * who can edit (no link to Settings, which shows this same state), else a
 * copyable request with "Learn more" beside it.
 */
function expectOneNextStep(state, { canEdit }) {
  const copy = within(state).queryAllByRole("button", { name: COPY_REQUEST });
  const open = within(state).queryAllByRole("link", { name: OPEN_SETTINGS });
  const setUp = within(state).queryAllByRole("link", { name: SET_UP });
  const learn = within(state).queryAllByRole("link", { name: /Learn more/ });
  expect(open).toHaveLength(0);
  expect(state.querySelector(`a[href="${SETTINGS_PATH}"]`)).toBeNull();
  if (canEdit) {
    expect(copy).toHaveLength(0);
    expect(learn).toHaveLength(0);
    expect(setUp).toHaveLength(1);
    expect(setUp[0]).toHaveAttribute("href", SELF_HOST_DOCS);
    expect(setUp[0]).toHaveAttribute("target", "_blank");
    expect(setUp[0].getAttribute("rel")).toMatch(/\bnoopener\b/);
  } else {
    expect(setUp).toHaveLength(0);
    expect(copy).toHaveLength(1);
    expect(learn).toHaveLength(1);
    expect(learn[0]).toHaveAttribute("href", SELF_HOST_DOCS);
    expect(learn[0]).toHaveAttribute("target", "_blank");
    expect(learn[0].getAttribute("rel")).toMatch(/\bnoopener\b/);
  }
}

function expectListNextStep(state, { canEdit, host = false } = {}) {
  const panel = within(state);
  const copy = panel.getByRole("button", {
    name: canEdit ? "Copy request for your deployment admin" : COPY_REQUEST,
  });
  expect(copy).toHaveClass("MuiButton-contained");
  expect(panel.getByRole("button", { name: "Check again" })).toHaveClass(
    "MuiButton-outlined",
  );
  // The redesign binds its actions as buttons: check absences by action id
  // as well as by role, so a missing link can't pass for a missing action.
  expect(panel.queryByRole("link", { name: OPEN_SETTINGS })).toBeNull();
  expect(panel.queryByRole("button", { name: OPEN_SETTINGS })).toBeNull();
  expect(panel.queryByTestId("recovery-action-open-settings")).toBeNull();
  expect(state.querySelector(`a[href="${SETTINGS_PATH}"]`)).toBeNull();
  expect(panel.queryByRole("link", { name: "Learn more" })).toBeNull();
  expect(panel.queryByRole("button", { name: "Learn more" })).toBeNull();
  if (canEdit && host) {
    expect(panel.queryAllByRole("button", { name: COPY_REQUEST })).toHaveLength(
      0,
    );
    const guide = panel.getByTestId("recovery-action-open-setup-guide");
    expect(guide).toHaveTextContent("Open setup guide");
    expect(guide).not.toHaveClass("MuiButton-contained");
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    try {
      fireEvent.click(guide);
      expect(open).toHaveBeenCalledExactlyOnceWith(
        SELF_HOST_DOCS,
        "_blank",
        expect.stringMatching(/\bnoopener\b/),
      );
    } finally {
      open.mockRestore();
    }
  } else {
    expect(panel.queryByRole("link", { name: "Open setup guide" })).toBeNull();
    expect(
      panel.queryByRole("button", { name: "Open setup guide" }),
    ).toBeNull();
    expect(panel.queryByTestId("recovery-action-open-setup-guide")).toBeNull();
  }
}

/** The redesign's panel for a confirmed off list answer, never the legacy one. */
async function findRecoveryPanel(cause) {
  const state = await screen.findByTestId("sandboxes-recovery");
  if (cause) expect(state).toHaveAttribute("data-cause", cause);
  expect(screen.queryByTestId("sandboxes-unavailable")).toBeNull();
  return state;
}

describe("Sandboxes off: who turns them on, and one next step", () => {
  it.each([
    [
      "a reason that restates the title",
      "  sandboxes are NOT available on this deployment. Ask the team that runs it.  ",
      NEUTRAL_FINDING,
    ],
    ["no reason at all", null, OFF_NEEDS],
    ["EE's default reason", EE_DEFAULT_REASON, OFF_NEEDS],
  ])("shows the supported finding for %s", async (_name, reason, finding) => {
    const { api } = listAnswering(200, offList(reason));
    renderSandboxes(<SandboxesListPage />, { api });
    const state = await findRecoveryPanel();
    expect(
      within(state).getByRole("heading", { name: OFF_TITLE }),
    ).toBeVisible();
    expect(within(state).getByText(finding)).toBeVisible();
    expect(state).not.toHaveTextContent(
      /sandbox machine only|container engine/i,
    );
    expect(state).not.toHaveTextContent(/Ask the team that runs it/);
    expect(state).not.toHaveTextContent(OLD_OFF_NEEDS);
    // The title shows once, not again as the body.
    expect(state.textContent.split(OFF_TITLE)).toHaveLength(2);
  });

  it("OME-1390: surfaces EE's remote-only sandbox machine reason instead of hiding it as neutral", async () => {
    const { api } = listAnswering(200, offList(REMOTE_ONLY_REASON));
    renderSandboxes(<SandboxesListPage />, { api });
    const state = await findRecoveryPanel("REASON");
    expect(
      within(state).getByRole("heading", { name: OFF_RIGHT_NOW }),
    ).toBeVisible();
    expect(state).toHaveTextContent(/dedicated sandbox machine only/i);
    expect(state).not.toHaveTextContent(NEUTRAL_FINDING);
  });

  it("shows the canonical artifact store and accounts cause", async () => {
    const { api } = listAnswering(200, offList(ARTIFACT_REASON));
    renderSandboxes(<SandboxesListPage />, { api });
    const state = await findRecoveryPanel("REASON");
    expect(
      within(state).getByRole("heading", { name: OFF_RIGHT_NOW }),
    ).toBeVisible();
    expect(state).not.toHaveTextContent(OFF_NEEDS);
    expect(within(state).getByText(ARTIFACT_FINDING)).toBeVisible();
    expect(state).not.toHaveTextContent(ARTIFACT_REASON);
    expectListNextStep(state, { canEdit: false });
  });

  it("no longer uses the old line anywhere it shows", () => {
    for (const message of [null, EE_DEFAULT_REASON]) {
      const copy = errorCopy({
        state: "error",
        status: 409,
        code: "sandboxes_unavailable",
        message,
      });
      expect(copy.description).toBe(OFF_NEEDS_MEMBER);
      expect(copy.description).not.toBe(OLD_OFF_NEEDS);
    }
    const remoteCopy = errorCopy({
      state: "error",
      status: 409,
      code: "sandboxes_unavailable",
      message: REMOTE_ONLY_REASON,
    });
    expect(remoteCopy.description).toMatch(/dedicated sandbox machine only/i);
    expect(remoteCopy.description).not.toBe(OLD_OFF_NEEDS);
  });

  it("offers the setup guide alongside the primary request when an admin has a confirmed missing host", async () => {
    viewerRole = "Admin";
    try {
      const { api } = listAnswering(
        200,
        offList(EE_DEFAULT_REASON, { canEdit: true }),
      );
      renderSandboxes(<SandboxesListPage />, { api });
      const state = await findRecoveryPanel("HOST");
      expectListNextStep(state, { canEdit: true, host: true });
    } finally {
      viewerRole = undefined;
    }
  });

  it("gives anyone else a request to copy for an administrator", async () => {
    const { api } = listAnswering(
      200,
      offList(REMOTE_ONLY_REASON, { canEdit: false }),
    );
    renderSandboxes(<SandboxesListPage />, { api });
    const state = await findRecoveryPanel();
    expectListNextStep(state, { canEdit: false });
  });

  it("gives a copyable request when an older EE's 503 says nothing about the reader", async () => {
    const { api } = listAnswering(503, {
      error: { code: "sandboxes_unavailable", message: EE_DEFAULT_REASON },
    });
    renderSandboxes(<SandboxesListPage />, { api });
    const state = await findRecoveryPanel("SERVICE");
    expect(
      within(state).getByRole("heading", { name: SERVICE_OFF_TITLE }),
    ).toBeVisible();
    expect(within(state).getByText(SERVICE_FINDING)).toBeVisible();
    expectListNextStep(state, { canEdit: false });
  });

  it.each([
    ["can edit", true],
    ["cannot edit", false],
  ])(
    "Settings gives the same words and next step to someone who %s",
    async (_name, canEdit) => {
      const api = fakeApi({
        settings: vi.fn(async () =>
          offSettings(EE_DEFAULT_REASON, { canEdit }),
        ),
      });
      renderSandboxes(<SandboxSettingsPage />, { api });
      const state = await screen.findByTestId("sandboxes-unavailable");
      expect(state).toHaveTextContent(OFF_TITLE);
      expect(state).toHaveTextContent(canEdit ? OFF_NEEDS : MEMBER_SHOWN);
      expectOneNextStep(state, { canEdit });
    },
  );

  it("the Files tab gives the same words and asks an administrator", async () => {
    const sandbox = sandboxView();
    const files = `${BASE}/workspace/sandboxes/${sandbox.id}/files`;
    const { api } = realApi((url) => {
      if (url.startsWith(files))
        return json(409, {
          schemaVersion: SCHEMA,
          error: { code: "sandboxes_unavailable", message: EE_DEFAULT_REASON },
        });
      throw new TypeError(`Unexpected request to ${url}`);
    });
    renderSandboxes(<FilesTab sandbox={sandbox} />, { api });
    const list = await screen.findByTestId("files-list");
    const state = await within(list).findByTestId("sandbox-error-state");
    expect(state).toHaveTextContent(OFF_TITLE);
    expect(state).toHaveTextContent(MEMBER_SHOWN);
    expectOneNextStep(state, { canEdit: false });
  });
});

describe("Sandboxes off: a sandbox's own pages give the same next step", () => {
  const OFF_ERROR = () =>
    new OmegaError({
      state: "error",
      status: 409,
      code: "sandboxes_unavailable",
      message: EE_DEFAULT_REASON,
    });

  it.each([
    ["an editor", true],
    ["someone who cannot edit", false],
  ])(
    "a sandbox's page gives %s the right next step",
    async (_name, canEdit) => {
      const sandbox = sandboxView();
      const api = fakeApi({
        list: vi.fn(async () => offList(EE_DEFAULT_REASON, { canEdit })),
        get: vi.fn(async () => {
          throw OFF_ERROR();
        }),
      });
      renderSandboxes(<SandboxDetailPage />, {
        api,
        route: `/dashboard/sandboxes/${sandbox.id}`,
      });
      const state = await screen.findByTestId("sandbox-error-state");
      expect(state).toHaveTextContent(OFF_TITLE);
      await waitFor(() => {
        expect(state).toHaveTextContent(canEdit ? OFF_NEEDS : MEMBER_SHOWN);
        expectOneNextStep(state, { canEdit });
      });
    },
  );

  it.each([
    ["an editor", true],
    ["someone who cannot edit", false],
  ])("the Files tab gives %s the right next step", async (_name, canEdit) => {
    const sandbox = sandboxView();
    const api = fakeApi({
      list: vi.fn(async () => offList(EE_DEFAULT_REASON, { canEdit })),
      listFiles: vi.fn(async () => {
        throw OFF_ERROR();
      }),
    });
    renderSandboxes(<FilesTab sandbox={sandbox} />, { api });
    const list = await screen.findByTestId("files-list");
    const state = await within(list).findByTestId("sandbox-error-state");
    expect(state).toHaveTextContent(OFF_TITLE);
    await waitFor(() => expectOneNextStep(state, { canEdit }));
  });
});

describe("Files tab when EE answers 409 sandboxes_unavailable", () => {
  it("says sandboxes are not available on this deployment, with nothing to retry", async () => {
    const sandbox = sandboxView();
    const files = `${BASE}/workspace/sandboxes/${sandbox.id}/files`;
    const { api } = realApi((url) => {
      if (url.startsWith(files)) return json(409, OFF_409_BODY);
      throw new TypeError(`Unexpected request to ${url}`);
    });
    renderSandboxes(<FilesTab sandbox={sandbox} />, { api });
    const list = await screen.findByTestId("files-list");
    const state = await within(list).findByTestId("sandbox-error-state");
    expect(state).toHaveTextContent(OFF_TITLE);
    expect(state).toHaveTextContent(MEMBER_SHOWN);
    expect(state).not.toHaveTextContent(
      /Refresh in a moment|right now|Try again|Omega/,
    );
    expect(
      within(state).queryByRole("button", { name: /try again|new sandbox/i }),
    ).toBeNull();
  });

  it("words the answer by its code, whatever state or status it arrives with", () => {
    for (const [state, status] of [
      ["error", 409],
      ["unavailable", 409],
      ["unavailable", 503],
    ]) {
      const copy = errorCopy({
        state,
        status,
        code: "sandboxes_unavailable",
        message: EE_DEFAULT_REASON,
      });
      // R7: an older EE's 503 is titled not available and says where the
      // answer came from, so it names no missing host; a 409 still does.
      if (status === 503) {
        expect(copy.title).toBe(OFF_RIGHT_NOW);
        expect(copy.off.reason).toBe(true);
        const { container } = render(<>{copy.description}</>);
        expect(container).toHaveTextContent(
          "The Sandboxes service answered 503 Service unavailable but did not say why.",
        );
      } else {
        expect(copy.title).toBe(OFF_TITLE);
        expect(copy.description).toBe(OFF_NEEDS_MEMBER);
      }
      expect(copy.retry).toBeFalsy();
      expect(copy.reload).toBeFalsy();
    }
  });
});

describe("Sandboxes list when the sandbox machine is out", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("a sandbox machine that cannot be reached reads as can't be reached right now, with Try again", async () => {
    const { api } = listAnswering(503, UNREACHABLE);
    renderSandboxes(<SandboxesListPage />, { api });
    await advance(5_000);
    const state = screen.getByTestId("sandbox-error-state");
    expect(state).toHaveTextContent(CANT_BE_REACHED);
    expect(state).not.toHaveTextContent(OFF_TITLE);
    const retry = within(state).getByRole("button", { name: "Try again" });
    expect(retry).toBeEnabled();
  });

  it("a sandbox machine that did not accept the deployment's requests shows no operator words", async () => {
    const { api } = listAnswering(503, REFUSED);
    renderSandboxes(<SandboxesListPage />, { api });
    await advance(5_000);
    const state = screen.getByTestId("sandbox-error-state");
    expect(state).toHaveTextContent(TEMPORARILY_UNAVAILABLE);
    expect(state).not.toHaveTextContent(/operator|server log|machine/i);
    expect(state).not.toHaveTextContent(OFF_TITLE);
  });

  it("sandboxes switched off on the deployment still read as not available", async () => {
    const { api, fetchImpl } = listAnswering(503, OFF_409_BODY);
    renderSandboxes(<SandboxesListPage />, { api });
    await advance(5_000);
    const state = screen.getByTestId("sandboxes-recovery");
    expect(state).toHaveAttribute("data-cause", "SERVICE");
    expect(
      within(state).getByRole("heading", {
        level: 2,
        name: SERVICE_OFF_TITLE,
      }),
    ).toBeVisible();
    expect(state).not.toHaveTextContent(OFF_TITLE);
    expect(within(state).getByText(SERVICE_FINDING)).toBeVisible();
    expect(screen.queryByTestId("sandboxes-unavailable")).toBeNull();
    fireEvent.click(within(state).getByTestId("recovery-preview-toggle"));
    expect(within(state).getByTestId("recovery-preview")).toHaveTextContent(
      "Status: 503",
    );
    expect(fetchImpl).toHaveBeenCalledTimes(1);
  });

  it("sandboxes switched off for any other reason still read as not available", async () => {
    const { api, fetchImpl } = listAnswering(503, OFF_OTHER_REASON);
    renderSandboxes(<SandboxesListPage />, { api });
    await advance(5_000);
    const state = screen.getByTestId("sandboxes-recovery");
    expect(state).toHaveAttribute("data-cause", "SERVICE");
    expect(
      within(state).getByRole("heading", {
        level: 2,
        name: SERVICE_OFF_TITLE,
      }),
    ).toBeVisible();
    expect(state).not.toHaveTextContent(OFF_TITLE);
    expect(within(state).getByText(SERVICE_FINDING)).toBeVisible();
    expect(screen.queryByTestId("sandboxes-unavailable")).toBeNull();
    fireEvent.click(within(state).getByTestId("recovery-preview-toggle"));
    expect(within(state).getByTestId("recovery-preview")).toHaveTextContent(
      "Status: 503",
    );
    expect(fetchImpl).toHaveBeenCalledTimes(1);
  });
});

describe("Sandboxes list after a failed sign-in", () => {
  it("says to try again in a moment and to contact support, not to reload, when a fresh key was refused too", async () => {
    const { api, fetchImpl } = realApi((url) => {
      if (url === `${BASE}/workspace/sandboxes`)
        return json(401, { error: "assertion_replayed", retryable: true });
      throw new TypeError(`Unexpected request to ${url}`);
    });
    renderSandboxes(<SandboxesListPage />, { api });
    const state = await screen.findByTestId(
      "sandbox-error-state",
      {},
      { timeout: 5000 },
    );
    expect(state).toHaveTextContent("Omega couldn't confirm your sign-in");
    expect(state).toHaveTextContent(
      "Future AGI couldn't confirm your sign-in with Omega. Try again in a moment. If it keeps happening, contact Future AGI support.",
    );
    expect(state).not.toHaveTextContent("Reload the page");
    // Each read already sent a fresh key once before giving up.
    expect(fetchImpl.mock.calls.length).toBeGreaterThanOrEqual(2);
  });
});

const EXAMPLE_WORKSPACE = "Example Workspace";
const INITIAL_TIME = "27 Nov 2026, 14:32:05 UTC";
const CHECK_TIME = "27 Nov 2026, 14:32:15 UTC";
const DEPLOYMENT_COPY = "Copy request for your deployment admin";
const DEPLOYMENT_DETAILS = "Copy details for your deployment admin";
const UPGRADE_SENTENCE = "Sandboxes are paused during an upgrade.";
const UPGRADE_ALIAS =
  "Sandboxes are turned off on this deployment during an upgrade.";
const MASKED_WIRE_MESSAGE = "An operator needs to review the sandbox binding.";
const RECOVERY_DISCLOSURE = "Show what will be copied";

function refusalBody(status, reason, { canEdit = true, message } = {}) {
  if (status === 200) {
    const body = offList(reason, { canEdit });
    if (reason === undefined) delete body.caps.createRefusal.reason;
    return body;
  }
  return {
    schemaVersion: SCHEMA,
    error: {
      code: "sandboxes_unavailable",
      message,
      ...(reason === undefined ? {} : { detail: { reason } }),
    },
  };
}

function selectMember() {
  viewerRole = "Member";
}

function readRefusal(status, reason, options) {
  const { api, fetchImpl } = listAnswering(
    status,
    refusalBody(status, reason, {
      canEdit: viewerRole === "Admin",
      ...options,
    }),
  );
  return { ...renderSandboxes(<SandboxesListPage />, { api }), fetchImpl };
}

async function offPanel() {
  return within(await findRecoveryPanel());
}

function requestBytes(sentence, request, facts = []) {
  return [
    `Workspace: ${EXAMPLE_WORKSPACE}`,
    sentence,
    ...facts,
    request,
    `Checked at: ${INITIAL_TIME}`,
  ].join("\n");
}

function expectBefore(first, second) {
  expect(
    first.compareDocumentPosition(second) & Node.DOCUMENT_POSITION_FOLLOWING,
  ).toBeTruthy();
}

function expectNotVisible(node) {
  if (node) expect(node).not.toBeVisible();
  else expect(node).not.toBeInTheDocument();
}

function expectNoSetup(panel) {
  expect(panel.queryByText(OFF_NEEDS)).not.toBeInTheDocument();
  for (const role of ["link", "button"])
    expect(
      panel.queryByRole(role, {
        name: /setup guide|learn more|set up a sandbox host/i,
      }),
    ).not.toBeInTheDocument();
  expect(
    panel.queryByTestId("recovery-action-open-setup-guide"),
  ).not.toBeInTheDocument();
}

const C2_FAMILIES = [
  [
    "upgrade",
    UPGRADE_SENTENCE,
    UPGRADE_SENTENCE,
    "confirm when the upgrade is complete",
  ],
  [
    "old upgrade alias",
    UPGRADE_ALIAS,
    UPGRADE_SENTENCE,
    "confirm when the upgrade is complete",
  ],
  [
    "maintenance",
    "Sandboxes are paused for maintenance.",
    "Sandboxes are paused for maintenance.",
    "confirm when maintenance is complete",
  ],
  [
    "plan",
    "Your plan includes no sandboxes.",
    "Your plan includes no sandboxes.",
    "switch to a plan that includes Sandboxes",
  ],
  [
    "file storage and account services",
    "Sandboxes need the artifact store and the accounts plane; this deployment has neither wired.",
    "Sandboxes need file storage and account services, and neither is connected.",
    "connect file storage and account services to this deployment",
  ],
];

describe("List deployment recovery over real JSON responses", () => {
  let writeText;

  beforeEach(() => {
    viewerRole = "Admin";
    workspace.currentWorkspaceDisplayName = EXAMPLE_WORKSPACE;
    vi.setSystemTime(new Date("2026-11-27T14:32:05Z"));
    writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
  });

  afterEach(() => {
    viewerRole = undefined;
    delete workspace.currentWorkspaceDisplayName;
    delete navigator.clipboard;
    vi.useRealTimers();
  });

  async function copyAndExpectPreview(panel, recipient, expected) {
    const copy = panel.getByRole("button", {
      name: `Copy request for ${recipient}`,
    });
    const disclosure = panel.getByText(RECOVERY_DISCLOSURE);
    expectBefore(copy, disclosure);
    const forLine = `For: ${recipient}`;
    expectNotVisible(panel.queryByText(forLine));
    // Opening the disclosure must not be a prerequisite for writing the draft.
    fireEvent.click(copy);
    await waitFor(() =>
      expect(writeText).toHaveBeenCalledExactlyOnceWith(expected),
    );
    fireEvent.click(disclosure);
    expect(panel.getByText(forLine)).toBeVisible();
    expect(
      panel.getByText((_, node) => node?.textContent === expected),
    ).toBeVisible();
  }

  it.each(
    C2_FAMILIES.flatMap((entry) =>
      [200, 409, 503].map((status) => [entry[0], status, ...entry.slice(1)]),
    ),
  )(
    "L001 shows and copies canonical %s on HTTP %i",
    async (_family, status, wireReason, sentence, change) => {
      const { fetchImpl } = readRefusal(status, wireReason, {
        message: MASKED_WIRE_MESSAGE,
      });
      const panel = await offPanel();
      expect(panel.getByText(OFF_RIGHT_NOW)).toBeVisible();
      expect(panel.getByText(sentence)).toBeVisible();
      expect(panel.queryByText(MASKED_WIRE_MESSAGE)).not.toBeInTheDocument();
      if (wireReason !== sentence)
        expect(panel.queryByText(wireReason)).not.toBeInTheDocument();
      expectNoSetup(panel);
      const copy = panel.getByRole("button", { name: DEPLOYMENT_COPY });
      const actions = panel.getByTestId("recovery-actions");
      expect([...actions.querySelectorAll(".MuiButton-contained")]).toEqual([
        copy,
      ]);
      expect(
        within(actions).getByRole("button", { name: "Check again" }),
      ).toBeVisible();
      await copyAndExpectPreview(
        panel,
        "your deployment admin",
        requestBytes(sentence, `Please ${change}.`),
      );
      expect(fetchImpl).toHaveBeenCalledTimes(1);
    },
  );

  it("L005 previews the deployment recipient and the exact upgrade request", async () => {
    readRefusal(200, UPGRADE_SENTENCE);
    const panel = await offPanel();
    const expected = requestBytes(
      UPGRADE_SENTENCE,
      "Please confirm when the upgrade is complete.",
    );
    const copy = panel.getByRole("button", { name: DEPLOYMENT_COPY });
    fireEvent.click(panel.getByText(RECOVERY_DISCLOSURE));
    expect(panel.getByText("For: your deployment admin")).toBeVisible();
    const preview = panel.getByText(
      (_, node) => node?.textContent === expected,
    );
    expect(preview).toBeVisible();
    fireEvent.click(copy);
    await waitFor(() =>
      expect(writeText).toHaveBeenCalledExactlyOnceWith(preview.textContent),
    );
  });

  it("L007 reserves the box glyph for missing host and shows information for upgrade", async () => {
    const host = readRefusal(200, undefined);
    const hostPanel = await findRecoveryPanel("HOST");
    expect(
      hostPanel.querySelector('[data-glyph="solar:box-linear"]'),
    ).toBeInTheDocument();
    expect(
      hostPanel.querySelector('[data-glyph="solar:info-circle-linear"]'),
    ).not.toBeInTheDocument();
    host.unmount();

    readRefusal(409, UPGRADE_ALIAS, { message: MASKED_WIRE_MESSAGE });
    const upgradePanel = await findRecoveryPanel("REASON");
    expect(
      upgradePanel.querySelector('[data-glyph="solar:info-circle-linear"]'),
    ).toBeInTheDocument();
    expect(
      upgradePanel.querySelector('[data-glyph="solar:box-linear"]'),
    ).not.toBeInTheDocument();
  });

  it("L011 shows host help and a deployment handoff before disclosure", async () => {
    readRefusal(200, EE_DEFAULT_REASON);
    const panel = await offPanel();
    const copy = panel.getByRole("button", { name: DEPLOYMENT_COPY });
    const help = panel.getByText(
      "A sandbox host is a machine that gives agents an isolated place to run code.",
    );
    const handoff = panel.getByText(
      "If you run this deployment, open the setup guide to connect a host. If someone else runs it, copy the request for them.",
    );
    expect(help).toBeVisible();
    expect(handoff).toBeVisible();
    expect(copy).toBeVisible();
    expectBefore(help, copy);
    expectBefore(handoff, copy);
    expectNotVisible(panel.queryByText("For: your deployment admin"));
    const guide = panel.getByTestId("recovery-action-open-setup-guide");
    expect(guide).toBeVisible();
    expect(guide).toHaveTextContent("Open setup guide");
  });

  it("L012 puts the canonical upgrade sentence first for a member", async () => {
    selectMember();
    readRefusal(503, UPGRADE_ALIAS, { message: MASKED_WIRE_MESSAGE });
    const panel = await offPanel();
    const title = panel.getByText(OFF_RIGHT_NOW);
    const cause = panel.getByText(UPGRADE_SENTENCE);
    const forwarding = panel.getByText(
      `Send the copied request to your workspace admin (an Owner or Admin of ${EXAMPLE_WORKSPACE}) so they can ask the person who runs Future AGI for your organization to confirm when the upgrade is complete.`,
    );
    expect(cause).toBeVisible();
    expectBefore(title, cause);
    expectBefore(cause, forwarding);
    expectNoSetup(panel);
  });

  it("L014 copies a member request to confirm the upgrade is complete", async () => {
    selectMember();
    readRefusal(200, UPGRADE_ALIAS);
    const panel = await offPanel();
    await copyAndExpectPreview(
      panel,
      "your workspace admin",
      requestBytes(
        UPGRADE_SENTENCE,
        "Please pass this to the deployment admin and ask them to confirm when the upgrade is complete.",
      ),
    );
  });

  it.each([200, 409])(
    "L035 shows and copies the missing host cause for a member on HTTP %i without a reason",
    async (status) => {
      selectMember();
      readRefusal(status, undefined);
      const panel = await offPanel();
      expect(panel.getByText(OFF_TITLE)).toBeVisible();
      const cause = panel.getByText(OFF_NEEDS);
      expect(cause).toBeVisible();
      expectBefore(cause, panel.getByRole("button", { name: COPY_REQUEST }));
      await copyAndExpectPreview(
        panel,
        "your workspace admin",
        requestBytes(
          OFF_NEEDS,
          "Please pass this to the deployment admin and ask them to connect a sandbox host to this deployment.",
        ),
      );
    },
  );

  it.each(
    [["unknown reason", "Sandboxes are paused for this region."]].flatMap(
      ([kind, reason]) =>
        [200, 409, 503].map((status) => [kind, status, reason]),
    ),
  )(
    "L001 keeps %s off the page and clipboard on HTTP %i without inferring a missing host",
    async (_kind, status, wireReason) => {
      selectMember();
      // Errors put the prose in the message, not a machine-specific structured reason.
      if (status === 200) readRefusal(status, wireReason);
      else readRefusal(status, undefined, { message: wireReason });
      const panel = await offPanel();
      const service = status === 503;
      const finding = service ? SERVICE_FINDING : "No reason was confirmed.";
      expect(panel.getByText(finding)).toBeVisible();
      expect(
        panel.getByText(service ? "Sandboxes are unavailable" : OFF_TITLE),
      ).toBeVisible();
      expect(panel.queryByText(wireReason)).not.toBeInTheDocument();
      expectNoSetup(panel);
      expect(
        panel.queryByText("Status: 503 — unavailable"),
      ).not.toBeInTheDocument();
      await copyAndExpectPreview(
        panel,
        "your workspace admin",
        requestBytes(
          finding,
          "Please pass this to the deployment admin and ask them to check Sandboxes and restore access.",
          service ? ["Status: 503"] : [],
        ),
      );
    },
  );

  it.each([200, 409, 503])(
    "OME-1390 surfaces the canonical remote-only sandbox machine cause on HTTP %i for Member",
    async (status) => {
      selectMember();
      if (status === 200) readRefusal(status, REMOTE_ONLY_REASON);
      else readRefusal(status, undefined, { message: REMOTE_ONLY_REASON });
      const panel = await offPanel();
      const canonical =
        "This deployment runs sandboxes on a dedicated sandbox machine only and has no local container engine configured.";
      expect(panel.getByText(canonical)).toBeVisible();
      expect(panel.getByText(OFF_RIGHT_NOW)).toBeVisible();
      expectNoSetup(panel);
      await copyAndExpectPreview(
        panel,
        "your workspace admin",
        requestBytes(
          canonical,
          "Please pass this to the deployment admin and ask them to connect a sandbox machine to this deployment.",
        ),
      );
    },
  );

  it("L144 replaces missing host with one answered 503 status and matching copied details", async () => {
    const replies = [
      [200, refusalBody(200, undefined)],
      [503, refusalBody(503, undefined, { message: "Service unavailable." })],
    ];
    const { api, fetchImpl } = realApi((url) => {
      if (url !== LIST || !replies.length)
        throw new TypeError(`Unexpected request to ${url}`);
      return json(...replies.shift());
    });
    renderSandboxes(<SandboxesListPage />, { api });
    const initial = await offPanel();
    expect(initial.getByText(OFF_NEEDS)).toBeVisible();
    vi.setSystemTime(new Date("2026-11-27T14:32:15Z"));
    fireEvent.click(initial.getByRole("button", { name: "Check again" }));

    // The disclosed Finding row can also be mounted while hidden. The body
    // must come first and be visible before that disclosure is opened.
    const [finding] = await screen.findAllByText(SERVICE_FINDING);
    expect(finding).toBeVisible();
    const panel = await offPanel();
    expect(panel.getByText("Sandboxes are unavailable")).toBeVisible();
    expectNoSetup(panel);
    const result = panel.getByLabelText("Sandboxes availability check");
    expect(result).toHaveTextContent(
      `Availability changed — checked ${CHECK_TIME}`,
    );
    expect(result).toHaveTextContent(
      "Share the details with your deployment admin.",
    );

    const copy = panel.getByRole("button", { name: DEPLOYMENT_DETAILS });
    const statusRow = panel.getByText("Status: 503 — unavailable");
    expect(statusRow).toBeVisible();
    expectBefore(finding, statusRow);
    expectBefore(statusRow, copy);
    fireEvent.click(panel.getByText(RECOVERY_DISCLOSURE));
    expect(panel.getByText("For: your deployment admin")).toBeVisible();
    // The redesign lists the diagnostic rows in the copy preview.
    const diagnostic = within(panel.getByTestId("recovery-preview"));
    expect(diagnostic.queryByText("503 — unavailable")).not.toBeInTheDocument();
    expect(diagnostic.getByText("Not reported by the server")).toBeVisible();
    expect(panel.getAllByText("Status: 503 — unavailable")).toHaveLength(1);

    fireEvent.click(copy);
    await waitFor(() =>
      expect(writeText).toHaveBeenCalledExactlyOnceWith(
        [
          `Workspace: ${EXAMPLE_WORKSPACE}`,
          "What was checked: Sandboxes availability",
          `Finding: ${SERVICE_FINDING}`,
          "Status: 503 — unavailable",
          "Version: Not reported by the server",
          "Possible explanation: This deployment may be running an older version. This check did not confirm that.",
          `Checked at: ${CHECK_TIME}`,
          "Requested change: Please check Sandboxes and restore access.",
        ].join("\n"),
      ),
    );
    expect(fetchImpl.mock.calls.map(([url]) => url)).toEqual([LIST, LIST]);
  });
});
