// The Sandboxes pages when the last sign-in check is too old for Omega: they
// say so, let the person confirm in place, and keep what was loaded and typed.
// Gate, minter, client and host axios instance are the real ones; the network
// is played (shared/reauth/__tests__/server.jsx).
import React from "react";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";

import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import {
  STATUS,
  logout,
  realGateway,
  startServer,
  typePassword,
} from "src/sections/omega/shared/reauth/__tests__/server";
import { resetSignInProbe } from "src/sections/omega/shared/signInProbe";

import { createSandboxesApi } from "../api/sandboxesApi";
import SessionGate from "../components/SessionGate";
import DetailActions from "../detail/DetailActions";
import SandboxDetailPage from "../SandboxDetailPage";
import SandboxesListPage from "../SandboxesListPage";
import SandboxSettingsPage from "../settings/SandboxSettingsPage";
import {
  CAPS_V2,
  PROVIDER,
  fakeApi,
  renderSandboxes,
  sandboxView,
  settingsView,
} from "./helpers";
import { workspace } from "./session-mock";

vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => {
  const { logout: signOut } = await import(
    "src/sections/omega/shared/reauth/__tests__/server"
  );
  return {
    ...(await importOriginal()),
    useSafeAuthContext: () => ({
      role: "Owner",
      user: { id: "u1" },
      authenticated: true,
      logout: signOut,
    }),
  };
});
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useCapabilities: () => ({ data: undefined, isLoading: false }),
}));

const NEEDS =
  "Future AGI needs a recent check that it's you before it can go on.";
const sandbox = sandboxView();
const ROOT = "/workspace/sandboxes";
const ONE = `${ROOT}/${sandbox.id}`;
const AT = "2026-10-31T12:00:00.000Z";

let server;
/** The gateway. `loses`: it does what it is asked, and the answer is lost. */
let omega;
const READS = {
  [ROOT]: () => ({
    schemaVersion: "omega-workspace-sandboxes/v1",
    sandboxes: [sandbox],
    caps: CAPS_V2,
    provider: PROVIDER,
  }),
  [`${ROOT}/settings`]: () => settingsView(),
  [ONE]: () => ({ sandbox }),
  [`${ONE}/activity`]: () => ({
    activity: [
      {
        at: AT,
        verb: "sandbox.exec",
        actor: "user-a",
        outcome: "ok",
        detail: {},
      },
    ],
  }),
  [`${ONE}/snapshots`]: () => ({
    snapshots: [
      {
        id: "snap_0123456789abcdef01234567",
        sandboxId: sandbox.id,
        createdAt: AT,
        kind: "files",
        statement: "Files only.",
        contentAddress: { artifactId: "art_1", sha256: "a".repeat(64) },
      },
    ],
  }),
  [`${ONE}/files`]: () => ({
    path: "",
    entries: [{ name: "notes.txt", size: 5, type: "file" }],
  }),
  [`${ONE}/files/notes.txt`]: () => ({
    file: {
      path: "notes.txt",
      encoding: "utf8",
      content: "hello",
      bytes: 5,
      truncated: false,
      modifiedAt: AT,
    },
  }),
};
const answer = (route, init) => {
  const path = route.split("?")[0];
  if (init?.method && init.method !== "GET") {
    if (omega.loses) throw new TypeError("Failed to fetch");
    if (path === `${ROOT}/settings`) return [200, settingsView()];
    return [200, { sandbox: sandboxView({ id: `sbx_${"9".repeat(24)}` }) }];
  }
  return READS[path]
    ? [200, READS[path]()]
    : [404, { error: { code: "not_found", message: "Not found." } }];
};

let gateway;
/** The real client for what these tests are about; the rest stays quiet. */
const REAL = [
  "list",
  "get",
  "create",
  "fork",
  "activity",
  "snapshots",
  "listFiles",
  "readFile",
  "writeFile",
  "settings",
  "saveSettings",
];
const open = (page, route = "/dashboard/sandboxes") => {
  gateway = realGateway(answer);
  const real = createSandboxesApi({
    omegaJson: gateway.omegaJson,
    omegaFetch: gateway.omegaFetch,
  });
  const api = fakeApi(
    Object.fromEntries(REAL.map((name) => [name, real[name]])),
  );
  return renderSandboxes(page, { api, route });
};
const refresh = ({ queryClient }) =>
  act(async () => {
    await queryClient.invalidateQueries();
  });
const strip = () => screen.queryByTestId("omega-reauth-notice");
const confirmWith = async (testId) => {
  fireEvent.click(screen.getByTestId(testId));
  await typePassword();
  await waitFor(() => expect(strip()).toBeNull());
};
const cancelPrompt = async () => {
  const password = await screen.findByLabelText("Password");
  const prompt = password.closest('[role="dialog"]');
  fireEvent.click(within(prompt).getByRole("button", { name: "Cancel" }));
  await waitFor(() => expect(screen.queryByLabelText("Password")).toBeNull());
};
const click = (testId) =>
  act(async () => {
    fireEvent.click(screen.getByTestId(testId));
  });

/** What the site answers besides Omega's own routes: the gateway is there. */
let site;
beforeAll(loadOpenApiContract, 60_000);
beforeEach(() => {
  server = startServer();
  logout.mockClear();
  omega = { loses: false };
  site = { ready: 200, live: true };
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async (url) =>
        new Response(JSON.stringify({ live: site.live }), {
          status: String(url).endsWith("/readyz") ? site.ready : 200,
          headers: { "content-type": "application/json" },
        }),
    ),
  );
});
afterEach(() => {
  server.stop();
  resetSignInProbe();
  vi.unstubAllGlobals();
});

describe("the page's gate", () => {
  const gate = (props) => (
    <SessionGate {...props}>
      <p>the page</p>
    </SessionGate>
  );

  it("confirms in place: one panel, no strip, then the page", async () => {
    server.fresh = false;
    open(gate());
    const panel = await screen.findByTestId("sandbox-error-state");
    expect(panel).toHaveTextContent("Confirm it's you to open this page");
    expect(panel).not.toHaveTextContent(/signed out|session has ended/i);
    expect(strip()).toBeNull();
    await confirmWith("omega-reauth-action");
    expect(await screen.findByText("the page")).toBeInTheDocument();
    expect(strip()).toBeNull();
  });

  it("asks the same on an install that has a gateway, and says as before when there is none", async () => {
    server.fresh = false;
    const { unmount } = open(gate({ renderAbsent: () => <p>no gateway</p> }));
    expect(
      await screen.findByTestId("omega-reauth-action"),
    ).toBeInTheDocument();
    unmount();

    site.live = false;
    open(gate({ renderAbsent: () => <p>no gateway</p> }));
    expect(await screen.findByText("no gateway")).toBeInTheDocument();
    expect(screen.queryByTestId("omega-reauth-action")).toBeNull();
  });

  it("shows the strip also above a page that opened though the gateway check failed", async () => {
    site.ready = 503;
    const view = open(<SandboxesListPage />);
    await screen.findByText(sandbox.name);
    server.fresh = false;
    await refresh(view);
    await waitFor(() => expect(strip()).toBeInTheDocument());
    expect(screen.getByText(sandbox.name)).toBeInTheDocument();
  });
});

describe("what was loaded stays", () => {
  it("in the list, below one strip with the only button", async () => {
    const view = open(<SandboxesListPage />);
    await screen.findByText(sandbox.name);
    server.fresh = false;
    await refresh(view);
    await waitFor(() => expect(strip()).toBeInTheDocument());
    expect(screen.getByText(sandbox.name)).toBeInTheDocument();
    expect(screen.queryByTestId("sandboxes-stale-retry")).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(server.callsTo(STATUS)).toHaveLength(1);

    const reads = gateway.requests.length;
    await confirmWith("omega-reauth-action");
    await waitFor(() => expect(gateway.requests.length).toBeGreaterThan(reads));
    expect(screen.queryByTestId("sandboxes-stale-banner")).toBeNull();
  });

  it.each([
    ["activity", "activity-row"],
    ["snapshots", "snapshot-row"],
    ["files", "file-entry"],
  ])("on the %s tab", async (tab, row) => {
    const view = open(
      <SandboxDetailPage />,
      `/dashboard/sandboxes/${sandbox.id}/${tab}`,
    );
    await screen.findAllByTestId(row);
    server.fresh = false;
    await refresh(view);
    await waitFor(() => expect(strip()).toBeInTheDocument());
    await waitFor(() =>
      expect(
        view.queryClient
          .getQueryCache()
          .getAll()
          .some(
            ({ state, queryKey }) => state.error && queryKey[4] !== undefined,
          ),
      ).toBe(true),
    );
    expect(screen.getAllByTestId(row).length).toBeGreaterThan(0);
    expect(screen.queryByTestId("sandbox-error-state")).toBeNull();
    expect(server.callsTo(STATUS)).toHaveLength(1);
    await confirmWith("omega-reauth-action");
    expect(screen.getAllByTestId(row).length).toBeGreaterThan(0);
  });

  it("in an open file, and a refused save keeps the text and is not sent by itself", async () => {
    const view = open(
      <SandboxDetailPage />,
      `/dashboard/sandboxes/${sandbox.id}/files`,
    );
    fireEvent.click(await screen.findByText("notes.txt"));
    await waitFor(() =>
      expect(screen.getByTestId("file-viewer")).toHaveTextContent("hello"),
    );
    server.fresh = false;
    await refresh(view);
    await waitFor(() => expect(strip()).toBeInTheDocument());
    expect(screen.getByTestId("file-viewer")).toHaveTextContent("hello");

    await click("file-edit");
    const editor = within(screen.getByTestId("file-viewer")).getByRole(
      "textbox",
    );
    fireEvent.change(editor, { target: { value: "hello you" } });
    await click("file-save");
    const error = await screen.findByTestId("file-save-error");
    expect(error).toHaveTextContent(`${NEEDS} Your text is still here.`);
    fireEvent.click(within(error).getByRole("button"));
    await typePassword();
    await waitFor(() =>
      expect(screen.getByTestId("file-save-error")).toHaveTextContent(
        "Confirmed. Press Save to save it. Your text is still here.",
      ),
    );
    expect(
      within(screen.getByTestId("file-viewer")).getByRole("textbox"),
    ).toHaveValue("hello you");
    expect(gateway.writes()).toHaveLength(0);
  });
});

describe("New sandbox", () => {
  const drawer = async () => {
    const view = open(<SandboxesListPage />);
    await screen.findByText(sandbox.name);
    fireEvent.click(screen.getAllByTestId("new-sandbox")[0]);
    fireEvent.change(await screen.findByTestId("create-name"), {
      target: { value: "etl" },
    });
    return view;
  };

  it("keeps the form through a refused poll and a refused press, and sends it once", async () => {
    const view = await drawer();
    server.fresh = false;
    await refresh(view);
    // The strip is behind the drawer, so the drawer has its own.
    expect(
      await screen.findByTestId("create-reauth-notice"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("create-name")).toHaveValue("etl");

    await click("create-submit");
    await cancelPrompt();
    const error = await screen.findByTestId("create-error");
    expect(error).toHaveTextContent(NEEDS);
    expect(error).not.toHaveTextContent(/may have been made/);
    expect(screen.queryByTestId("create-reauth-notice")).toBeNull();
    fireEvent.click(within(error).getByRole("button"));
    await typePassword();
    await waitFor(() =>
      expect(screen.getByTestId("create-error")).toHaveTextContent(
        "Confirmed. Press Launch Sandbox to send it.",
      ),
    );
    expect(screen.getByTestId("create-name")).toHaveValue("etl");
    expect(gateway.writes()).toHaveLength(0);

    await click("create-submit");
    await waitFor(() => expect(gateway.writes()).toHaveLength(1));
    expect(gateway.writes()[0].body.name).toBe("etl");
  });

  it("refused after a lost answer: still warns, offers the button, and the next press is the same request", async () => {
    await drawer();
    // The request leaves, its answer is lost, and no new key comes for a second.
    let left = false;
    const { exchange } = server;
    server.exchange = () =>
      left ? ((server.fresh = false), exchange()) : exchange();
    omega.loses = true;
    const sent = gateway.requests;
    const push = sent.push.bind(sent);
    sent.push = (request) => {
      if (request.method !== "GET") left = true;
      return push(request);
    };
    await click("create-submit");
    const error = await screen.findByTestId("create-error", undefined, {
      timeout: 5000,
    });
    await waitFor(() =>
      expect(
        within(screen.getByTestId("create-error")).getByRole("button", {
          name: "Confirm it's you",
          hidden: true,
        }),
      ).toBeInTheDocument(),
    );
    expect(error).toHaveTextContent(/may have been made all the same/);
    expect(gateway.writes()).toHaveLength(1);

    omega.loses = false;
    server.exchange = exchange;
    await cancelPrompt();
    fireEvent.click(
      within(screen.getByTestId("create-error")).getByRole("button"),
    );
    await typePassword();
    await waitFor(() =>
      expect(
        within(screen.getByTestId("create-error")).queryByRole("button"),
      ).toBeNull(),
    );
    expect(screen.getByTestId("create-error")).toHaveTextContent(
      /may have been made all the same/,
    );
    expect(gateway.writes()).toHaveLength(1);
    await click("create-submit");
    await waitFor(() => expect(gateway.writes()).toHaveLength(2));
    const [first, second] = gateway.writes();
    expect(second.key).toBe(first.key);
  });
});

it("Fork that was refused says why and makes nothing", async () => {
  open(
    <SessionGate>
      <DetailActions sandbox={sandbox} />
    </SessionGate>,
    `/dashboard/sandboxes/${sandbox.id}`,
  );
  await screen.findByTestId("sandbox-fork");
  server.fresh = false;
  await click("sandbox-fork");
  await cancelPrompt();
  expect(await screen.findByText(NEEDS)).toBeInTheDocument();
  expect(screen.queryByText(/may have been made/)).toBeNull();
  expect(gateway.writes()).toHaveLength(0);
});

it("Settings that were refused stay as they were typed, with the button beside them", async () => {
  open(<SandboxSettingsPage />);
  const toggle = await screen.findByTestId("settings-allow-network");
  fireEvent.click(toggle);
  const { checked } = toggle;
  server.fresh = false;
  await click("sandbox-settings-save");
  const error = await screen.findByTestId("sandbox-settings-error");
  expect(error).toHaveTextContent(NEEDS);
  fireEvent.click(within(error).getByRole("button"));
  await typePassword();
  await waitFor(() =>
    expect(screen.getByTestId("sandbox-settings-error")).toHaveTextContent(
      "Confirmed. Press Save to save them.",
    ),
  );
  expect(screen.getByTestId("settings-allow-network").checked).toBe(checked);
  expect(gateway.writes()).toHaveLength(0);
  await click("sandbox-settings-save");
  await waitFor(() => expect(gateway.writes()).toHaveLength(1));
});
