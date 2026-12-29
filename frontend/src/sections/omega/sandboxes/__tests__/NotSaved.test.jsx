import React from "react";
import { act, fireEvent, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared/omegaClient";

import { createSandboxesApi } from "../api/sandboxesApi";
import { fakeApi, renderSandboxes, sandboxView } from "./helpers";
import { session, workspace } from "./session-mock";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useCapabilities: () => ({
    data: { display_mode: "oss", features: {} },
    isLoading: false,
    isError: false,
  }),
}));

const { default: SandboxDetailPage } = await import("../SandboxDetailPage");

const ID = sandboxView().id;
const GIB = 1024 ** 3;
const NOW = Date.now();
const line = (verb, secondsAgo, detail, outcome = "ok") => ({
  at: new Date(NOW - secondsAgo * 1000).toISOString(),
  verb,
  actor: "system:idle-reaper",
  outcome,
  detail,
});
const refused = (detail, secondsAgo = 60) =>
  line(
    "sandbox.hibernate-refused",
    secondsAgo,
    { ...detail, programsStopped: true },
    "conflict",
  );

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
});

async function open(lines, view = {}, overrides = {}, tab = "") {
  const sandbox = sandboxView({
    state: "hibernated",
    hibernatesAt: undefined,
    ...view,
  });
  const api = fakeApi({
    get: vi.fn(async () => sandbox),
    activity: vi.fn(async () => lines),
    ...overrides,
  });
  renderSandboxes(<SandboxDetailPage />, {
    api,
    route: `/dashboard/sandboxes/${ID}${tab}`,
  });
  await screen.findByTestId("sandbox-state");
  return api;
}

describe("a sandbox that rests because its files could not be saved", () => {
  it.each([
    [
      { reason: "too_many_files", limit: 100000 },
      "It holds more than 100,000 files, the most that can be saved.",
      "Delete files it does not need, for example node_modules or a cache.",
    ],
    [
      { reason: "file_too_large", limit: GIB / 2 },
      "It holds a file larger than 512 MiB, the most that can be saved in one file.",
      "Delete, split or compress that file.",
    ],
    [
      { reason: "file_name" },
      "It holds a file with a backslash or a control character in its name",
      "Rename or delete that file.",
    ],
    [
      { reason: "file_name_not_text" },
      "It holds a file, folder or link whose name is not UTF-8 text, and such a name can't be saved.",
      "Rename or delete that file, folder or link.",
    ],
    [
      { reason: "too_large_when_it_wakes", limit: GIB },
      "Its files would take more than the 1 GiB it has after hibernation.",
      "Delete files it does not need",
    ],
    [
      { reason: "too_many_when_it_wakes", limit: 65536 },
      "It holds more files and folders than the 65,536 that fit into it after hibernation.",
      "Delete files it does not need",
    ],
  ])("says why and what helps: %j", async (detail, why, next) => {
    await open([refused(detail), line("sandbox.exec", 900, {})]);
    const notice = await screen.findByTestId("sandbox-not-saved");
    expect(notice).toHaveTextContent(why);
    expect(notice).toHaveTextContent(`To let it hibernate, resume it. ${next}`);
    expect(notice).toHaveTextContent("Its files are kept where they are.");
    expect(notice).not.toHaveTextContent(detail.reason);
  });

  it("names no amount that the server did not send", async () => {
    await open([refused({ reason: "too_many_files" })]);
    const notice = await screen.findByTestId("sandbox-not-saved");
    expect(notice).toHaveTextContent("It holds more files than can be saved.");
    expect(notice.textContent).not.toMatch(/\d|NaN|undefined|—/);
  });

  it.each([[{}], [{ reason: "some_new_reason", limit: 7 }]])(
    "without a reason that it knows, it says only what happened: %j",
    async (detail) => {
      await open([refused(detail)]);
      const notice = await screen.findByTestId("sandbox-not-saved");
      expect(notice).toHaveTextContent("its files could not be saved");
      expect(notice.textContent).not.toMatch(/some_new_reason|7|To let it/);
    },
  );

  it.each([
    ["it hibernated since", [line("sandbox.hibernate", 10, {})]],
    ["it was resumed since", [line("sandbox.resume", 10, {})]],
    ["it was started since", [line("sandbox.start", 10, {})]],
  ])("says nothing when %s", async (_name, newer) => {
    const api = await open(
      [...newer, refused({ reason: "file_name" })],
      {},
      {},
      "/activity",
    );
    await screen.findAllByTestId("activity-row");
    expect(api.activity).toHaveBeenCalled();
    expect(screen.queryByTestId("sandbox-not-saved")).toBeNull();
  });

  it("says nothing while the sandbox runs", async () => {
    await open(
      [refused({ reason: "file_name" })],
      { state: "active" },
      {},
      "/activity",
    );
    await screen.findAllByTestId("activity-row");
    expect(screen.queryByTestId("sandbox-not-saved")).toBeNull();
  });

  it("the page opens all the same when its activity can't be read", async () => {
    const activity = vi.fn(async () => {
      throw new Error("no answer");
    });
    await open([], {}, { activity });
    expect(await screen.findByTestId("sandbox-resume")).toBeEnabled();
    expect(activity).toHaveBeenCalled();
    expect(screen.queryByTestId("sandbox-not-saved")).toBeNull();
  });

  it("says what happened when the line has no detail", async () => {
    await open([{ ...refused({}), detail: null }]);
    expect(await screen.findByTestId("sandbox-not-saved")).toHaveTextContent(
      "its files could not be saved",
    );
    expect(screen.queryByTestId("sandbox-detail-error-boundary")).toBeNull();
  });

  it("the page opens all the same when its activity is no list", async () => {
    const api = await open({});
    await act(() => new Promise((done) => setTimeout(done, 100)));
    expect(api.activity).toHaveBeenCalled();
    expect(screen.queryByTestId("sandbox-detail-error-boundary")).toBeNull();
    expect(screen.getByTestId("sandbox-resume")).toBeEnabled();
  });

  it("Activity has words for it", async () => {
    await open([refused({ reason: "file_name" })], {}, {}, "/activity");
    const row = await screen.findByTestId("activity-row");
    expect(row).toHaveTextContent(
      "Tried to hibernate it; it was stopped, and its files stay where they are",
    );
    expect(row).not.toHaveTextContent("Other activity");
  });
});

describe("a refused Hibernate", () => {
  it.each([
    "This sandbox holds more than 100,000 files, the most that can be stored. It was left awake. Delete files it does not need, for example node_modules or a cache, and try again.",
    "This sandbox holds a file larger than 512 MB (data/dump.sql), the most that can be stored in one file. It was left awake. Delete, split or compress that file and try again.",
    "This sandbox holds a file with a backslash or a control character in its name (dir/a\\b.txt), and such a name cannot be stored. It was left awake. Rename or delete that file and try again.",
    "This sandbox's files would take 1,200 MB after a sleep, more than the 1,024 MB it has then. It was left awake. Delete files it does not need, for example node_modules, and try again.",
    "This sandbox holds 70,000 files and folders, more than the 65,536 that fit into it after a sleep. It was left awake. Delete files it does not need, for example node_modules, and try again.",
  ])("shows the server's reason once: %s", async (message) => {
    const fetchImpl = vi.fn(async () =>
      Response.json(
        {
          error: {
            code: "conflict",
            message,
            detail: { reason: "files_not_storable" },
          },
        },
        { status: 409 },
      ),
    );
    const real = createSandboxesApi(
      createOmegaClient({
        fetchImpl,
        mintAssertion: async () => ({ token: "t" }),
      }),
    );
    await open([], { state: "active" }, { hibernate: real.hibernate });
    fireEvent.click(screen.getByTestId("sandbox-hibernate"));
    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(fetchImpl).toHaveBeenCalledTimes(1);
  });
});
