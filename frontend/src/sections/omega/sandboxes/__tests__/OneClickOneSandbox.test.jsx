import React, { useState } from "react";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  MALFORMED_RESPONSE,
  createOmegaClient,
} from "src/sections/omega/shared/omegaClient";
import { OmegaError, OMEGA_STATE } from "src/sections/omega/shared/omegaStates";
import { resetSignInProbe } from "src/sections/omega/shared/signInProbe";
import axios from "src/utils/axios";

import { isUnanswered, makeErrorText, maySendAgain } from "../api/makeOnce";
import { createSandboxesApi } from "../api/sandboxesApi";
import CreateSandboxDrawer from "../create/CreateSandboxDrawer";
import DetailActions from "../detail/DetailActions";
import SnapshotsTab from "../detail/SnapshotsTab";
import { leftBefore, sayNotSent } from "../lib/notSent";
import { PLACE_CHANGED } from "../lib/requestPlace";
import { CAPS_V2, fakeApi, renderSandboxes, sandboxView } from "./helpers";

// Without this the drawer asks whatever runs on this machine, and an answer
// "not signed in" clears the workspace in the middle of a test.
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useCapabilities: () => ({ data: undefined, isLoading: false }),
}));

beforeEach(() => vi.useFakeTimers({ shouldAdvanceTime: true }));
afterEach(() => {
  resetSignInProbe();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

const lost = () =>
  new OmegaError({
    state: OMEGA_STATE.UNAVAILABLE,
    code: "network_error",
    message: "Your browser couldn't reach Omega.",
  });
const tooLong = () =>
  new OmegaError({
    state: OMEGA_STATE.UNAVAILABLE,
    status: 504,
    code: "omega_remote_timeout",
    message: "Omega took too long to answer. Try again in a moment.",
  });
const full = () =>
  new OmegaError({
    state: OMEGA_STATE.UNAVAILABLE,
    status: 503,
    code: "capacity_exhausted",
    message: "This server is busy right now, so the sandbox was not started.",
  });
const refused = () =>
  new OmegaError({
    state: OMEGA_STATE.ERROR,
    status: 409,
    code: "quota_exceeded",
    message: "This workspace is at its limit of running sandboxes.",
  });
/** The server's own "too many", which it keeps for the key as well. */
const tooMany = () =>
  new OmegaError({
    state: OMEGA_STATE.ERROR,
    status: 429,
    code: "rate_limited",
    message: "Many sandboxes are being made right now. Try again shortly.",
  });
/** The answer began and then broke off: the client passes this on as it is. */
const brokenOff = () => new TypeError("network error");
/** The connection is down, so not even a sign-in key can be fetched. */
const noSignInKey = () =>
  new OmegaError({
    state: OMEGA_STATE.UNAVAILABLE,
    status: null,
    code: "session_exchange_unavailable",
    message: "Omega isn't available in this workspace right now.",
  });
const gatewayRestarts = () =>
  new OmegaError({
    state: OMEGA_STATE.UNAVAILABLE,
    status: 503,
    code: "omega_gateway_draining",
    message: "Omega is restarting. Try again in a moment.",
  });
const stillWorking = () =>
  new OmegaError({
    state: OMEGA_STATE.ERROR,
    status: 409,
    code: "idempotency_conflict",
    message: "A request with this Idempotency-Key is already in progress.",
  });

/**
 * It was made at the first send, and the server started anew since then: the
 * server's own answer, as the page's client passes it on.
 */
const readNoLongerKept = () =>
  createOmegaClient({
    mintAssertion: async () => ({ token: "omega_delegate_x" }),
    fetchImpl: async () =>
      new Response(
        JSON.stringify({
          error: "idempotency_conflict",
          message:
            "A request with this Idempotency-Key was already carried out, and its answer is not available to you any more. Nothing ran again. Look up what it made or changed, or send a new key to do it once more.",
          reason: "answer_not_kept",
        }),
        { status: 409, headers: { "content-type": "application/json" } },
      ),
  })
    .omegaJson("/workspace/sandboxes/sbx_1/fork", { method: "POST" })
    .catch((error) => error);
const noLongerKept = await readNoLongerKept();

/**
 * A server that remembers keys, as the real one does: a key it has seen gets
 * the first answer again, also when that was a refusal. `answers` lists what
 * happens to each send in turn. "lost" does the work and drops the reply.
 * "slow" does the work too, but the gateway stops waiting for it, and then
 * the server has forgotten the key. "full" does nothing and keeps no key.
 * "broken" and "too many, lost" lose the answer in other ways. "no key" and
 * "restarts" never come as far as this server.
 */
function server(answers, make) {
  const seen = new Map();
  const made = [];
  const call = vi.fn(async (...args) => {
    const { idempotencyKey } = args[args.length - 1];
    const next = answers.shift() ?? "ok";
    if (next === "busy") throw stillWorking();
    if (next === "not kept") throw noLongerKept;
    if (next === "full") throw full();
    if (next === "no key") throw noSignInKey();
    if (next === "restarts") throw gatewayRestarts();
    if (next === "slow") {
      made.push(idempotencyKey);
      throw tooLong();
    }
    if (!seen.has(idempotencyKey)) {
      if (next === "refused") seen.set(idempotencyKey, refused());
      else if (next === "too many, lost") seen.set(idempotencyKey, tooMany());
      else {
        made.push(idempotencyKey);
        seen.set(idempotencyKey, make(made.length));
      }
    }
    if (next === "lost" || next === "too many, lost") throw lost();
    if (next === "broken") throw brokenOff();
    const answer = seen.get(idempotencyKey);
    if (answer instanceof Error) throw answer;
    return answer;
  });
  return { call, made };
}

/** Every send of one press fails: the connection stays away. */
const AWAY = ["lost", ...Array(5).fill("no key")];
/** Longer than the page goes on asking after a lost connection. */
const giveUp = () => act(() => vi.advanceTimersByTimeAsync(12_000));

const copy = (n) => sandboxView({ id: `sbx_${String(n).padStart(24, "0")}` });
const sandbox = sandboxView();
const SNAPSHOT = {
  id: "snap_0123456789abcdef01234567",
  sandboxId: sandbox.id,
  createdAt: "2026-10-31T12:00:00.000Z",
  kind: "files",
  statement: "Files only.",
  contentAddress: { artifactId: "art_1", sha256: "a".repeat(64) },
};

describe("one click makes one thing", () => {
  it("Fork: a lost answer gives the same copy, not a second one", async () => {
    const { call, made } = server(["lost"], copy);
    renderSandboxes(<DetailActions sandbox={sandbox} />, {
      api: fakeApi({ fork: call }),
    });
    fireEvent.click(screen.getByTestId("sandbox-fork"));
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(copy(1).id),
    );
    expect(call).toHaveBeenCalledTimes(2);
    expect(made).toHaveLength(1);
  });

  it("Fork: waits for a copy that is still being made", async () => {
    const { call, made } = server(["lost", "busy", "busy"], copy);
    renderSandboxes(<DetailActions sandbox={sandbox} />, {
      api: fakeApi({ fork: call }),
    });
    fireEvent.click(screen.getByTestId("sandbox-fork"));
    await waitFor(
      () =>
        expect(screen.getByTestId("location")).toHaveTextContent(copy(1).id),
      { timeout: 6000 },
    );
    expect(call).toHaveBeenCalledTimes(4);
    expect(made).toHaveLength(1);
  }, 10_000);

  it("Fork: a connection that is away for some seconds gives the same copy", async () => {
    const { call, made } = server(["lost", "no key", "restarts", "lost"], copy);
    renderSandboxes(<DetailActions sandbox={sandbox} />, {
      api: fakeApi({ fork: call }),
    });
    fireEvent.click(screen.getByTestId("sandbox-fork"));
    await waitFor(() => expect(call).toHaveBeenCalled());
    await giveUp();
    expect(screen.getByTestId("location")).toHaveTextContent(copy(1).id);
    expect(call).toHaveBeenCalledTimes(5);
    expect(made).toHaveLength(1);
  });

  it("Fork: says that it may have worked when no answer came at all", async () => {
    const { call } = server([...AWAY], copy);
    renderSandboxes(<DetailActions sandbox={sandbox} />, {
      api: fakeApi({ fork: call }),
    });
    fireEvent.click(screen.getByTestId("sandbox-fork"));
    await waitFor(() => expect(call).toHaveBeenCalled());
    await giveUp();
    expect(
      await screen.findByText(/The copy may have been made all the same/),
    ).toHaveTextContent("look in the list");
    expect(call).toHaveBeenCalledTimes(6);
  });

  it("Fork: says nothing about a copy when the request never went out", async () => {
    const { call, made } = server(["no key", "no key"], copy);
    renderSandboxes(<DetailActions sandbox={sandbox} />, {
      api: fakeApi({ fork: call }),
    });
    fireEvent.click(screen.getByTestId("sandbox-fork"));
    expect(
      await screen.findByText(/isn't available in this workspace/),
    ).not.toHaveTextContent(/may have been made/);
    expect(call).toHaveBeenCalledTimes(2);
    expect(made).toHaveLength(0);
  });

  it("Fork: a copy that takes longer than the gateway waits is made once", async () => {
    const { call, made } = server(["slow"], copy);
    renderSandboxes(<DetailActions sandbox={sandbox} />, {
      api: fakeApi({ fork: call }),
      route: `/dashboard/sandboxes/${sandbox.id}`,
    });
    fireEvent.click(screen.getByTestId("sandbox-fork"));
    expect(
      await screen.findByText(/The copy is taking longer than usual/),
    ).toHaveTextContent("try again only if it is not there");
    // Longer than the wait before a second send.
    await act(() => new Promise((resolve) => setTimeout(resolve, 600)));
    expect(call).toHaveBeenCalledTimes(1);
    expect(made).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Open the list" }));
    expect(screen.getByTestId("location")).toHaveTextContent(
      /^\/dashboard\/sandboxes$/,
    );
  });

  it("Fork: says why a sandbox is too large to copy, and tries only once", async () => {
    const fork = vi.fn(async () => {
      throw new OmegaError({
        state: OMEGA_STATE.UNAVAILABLE,
        status: 502,
        code: "provider_failed",
        message: "The sandbox provider refused the request.",
        detail: { managedCode: "content_too_large" },
      });
    });
    renderSandboxes(<DetailActions sandbox={sandbox} />, {
      api: fakeApi({ fork }),
    });
    fireEvent.click(screen.getByTestId("sandbox-fork"));
    expect(
      await screen.findByText(/holds more files than can be copied/),
    ).toHaveTextContent("Delete large files");
    expect(fork).toHaveBeenCalledTimes(1);
  });

  it("Fork: says at once that the copy was made when only its answer is gone", async () => {
    const { call, made } = server(["lost", "not kept"], copy);
    renderSandboxes(<DetailActions sandbox={sandbox} />, {
      api: fakeApi({ fork: call }),
    });
    fireEvent.click(screen.getByTestId("sandbox-fork"));
    expect(
      await screen.findByText(
        /^The copy was made, but the answer did not arrive here\. Look in the list of sandboxes\./,
        {},
        { timeout: 3000 },
      ),
    ).toBeInTheDocument();
    await act(() => vi.advanceTimersByTimeAsync(30_000));
    expect(call).toHaveBeenCalledTimes(2);
    expect(made).toHaveLength(1);
    expect(
      makeErrorText(noLongerKept, {
        what: "The snapshot",
        where: "this list",
      }),
    ).toBe(
      "The snapshot was made, but the answer did not arrive here. Look in this list.",
    );
  });

  it("Fork: stops asking before the server can have forgotten the request", async () => {
    const { call, made } = server(["lost", ...Array(40).fill("busy")], copy);
    renderSandboxes(<DetailActions sandbox={sandbox} />, {
      api: fakeApi({ fork: call }),
    });
    fireEvent.click(screen.getByTestId("sandbox-fork"));
    await waitFor(() => expect(call).toHaveBeenCalledTimes(2));
    const now = Date.now();
    vi.spyOn(Date, "now").mockImplementation(() => now + 24_000);
    const notice = await screen.findByText(
      /taking longer than usual/,
      {},
      {
        timeout: 3000,
      },
    );
    expect(notice).not.toHaveTextContent(/key/i);
    const sent = call.mock.calls.length;
    await act(() => new Promise((resolve) => setTimeout(resolve, 1000)));
    expect(call).toHaveBeenCalledTimes(sent);
    expect(made).toHaveLength(1);
  }, 10_000);

  it("Fork: is not sent again when the connection comes back much later", async () => {
    const { call, made } = server(["lost"], copy);
    renderSandboxes(<DetailActions sandbox={sandbox} />, {
      api: fakeApi({ fork: call }),
    });
    fireEvent.click(screen.getByTestId("sandbox-fork"));
    await waitFor(() => expect(call).toHaveBeenCalledTimes(1));
    // The laptop sleeps before the second send.
    await act(async () => {});
    const now = Date.now();
    vi.spyOn(Date, "now").mockImplementation(() => now + 600_000);
    expect(
      await screen.findByText(/may have been made all the same/),
    ).toBeInTheDocument();
    expect(call).toHaveBeenCalledTimes(1);
    expect(made).toHaveLength(1);
  });

  it("Fork: two clicks before the page has drawn the first make one", async () => {
    const { call, made } = server([], copy);
    renderSandboxes(<DetailActions sandbox={sandbox} />, {
      api: fakeApi({ fork: call }),
    });
    const button = screen.getByTestId("sandbox-fork");
    act(() => {
      button.click();
      button.click();
    });
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(copy(1).id),
    );
    expect(made).toHaveLength(1);
  });

  it("Fork: somebody who has left the page is told, not moved", async () => {
    let answer;
    const fork = vi.fn(() => new Promise((resolve) => (answer = resolve)));
    function Page() {
      const [here, setHere] = useState(true);
      return here ? (
        <>
          <DetailActions sandbox={sandbox} />
          <button type="button" onClick={() => setHere(false)}>
            leave
          </button>
        </>
      ) : null;
    }
    renderSandboxes(<Page />, { api: fakeApi({ fork }) });
    fireEvent.click(screen.getByTestId("sandbox-fork"));
    await waitFor(() => expect(fork).toHaveBeenCalled());
    fireEvent.click(screen.getByText("leave"));
    await act(async () => answer(copy(1)));
    const open = await screen.findByRole("button", { name: "Open the copy" });
    expect(screen.getByTestId("location")).not.toHaveTextContent(copy(1).id);
    fireEvent.click(open);
    expect(screen.getByTestId("location")).toHaveTextContent(copy(1).id);
  });

  it("Snapshot in the header: one that takes long is taken once", async () => {
    const { call, made } = server(["slow"], (n) => ({ id: `snap_${n}` }));
    renderSandboxes(<DetailActions sandbox={sandbox} />, {
      api: fakeApi({ snapshot: call }),
    });
    fireEvent.click(screen.getByTestId("sandbox-quick-snapshot"));
    expect(
      await screen.findByText(/The snapshot is taking longer than usual/),
    ).toHaveTextContent("the Snapshots tab");
    await act(() => new Promise((resolve) => setTimeout(resolve, 600)));
    expect(made).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Open the tab" }));
    expect(screen.getByTestId("location")).toHaveTextContent(
      `/dashboard/sandboxes/${sandbox.id}/snapshots`,
    );
  });

  it("Take snapshot: one that takes long appears in the list by itself", async () => {
    const list = [];
    const snapshot = vi.fn(async () => {
      throw tooLong();
    });
    renderSandboxes(<SnapshotsTab sandbox={sandbox} />, {
      api: fakeApi({ snapshots: vi.fn(async () => [...list]), snapshot }),
    });
    fireEvent.click(await screen.findByTestId("snapshot-take"));
    expect(
      await screen.findByText(/Look in this list in a few minutes/),
    ).toBeInTheDocument();
    list.push(SNAPSHOT);
    await act(() => vi.advanceTimersByTimeAsync(16_000));
    expect(await screen.findByTestId("snapshot-restore")).toBeInTheDocument();
    expect(snapshot).toHaveBeenCalledTimes(1);
  });

  it("Snapshot in the header: a lost answer takes one snapshot, a second click takes another", async () => {
    const { call, made } = server(["lost"], (n) => ({ id: `snap_${n}` }));
    renderSandboxes(<DetailActions sandbox={sandbox} />, {
      api: fakeApi({ snapshot: call }),
    });
    fireEvent.click(screen.getByTestId("sandbox-quick-snapshot"));
    expect(await screen.findByText("Snapshot taken")).toBeInTheDocument();
    expect(made).toHaveLength(1);
    await waitFor(() =>
      expect(screen.getByTestId("sandbox-quick-snapshot")).toBeEnabled(),
    );
    fireEvent.click(screen.getByTestId("sandbox-quick-snapshot"));
    await waitFor(() => expect(made).toHaveLength(2));
  });
});

describe("pressing a button again after no answer came", () => {
  const taken = (n) => ({ ...SNAPSHOT, id: `snap_${n}` });
  const header = <DetailActions sandbox={sandbox} />;
  const tab = <SnapshotsTab sandbox={sandbox} />;
  const press = async (id) => {
    await waitFor(() => expect(screen.getByTestId(id)).toBeEnabled());
    fireEvent.click(screen.getByTestId(id));
  };
  const keys = (call) => [
    ...new Set(call.mock.calls.map((args) => args.at(-1).idempotencyKey)),
  ];
  /** Presses `id` and gets no answer, however often the page asks. */
  const pressWithoutAnswer = async (page, id, api) => {
    renderSandboxes(page, { api: fakeApi(api) });
    await screen.findByTestId(id);
    await press(id);
    await giveUp();
    expect(
      await screen.findByText(/may have been made all the same/),
    ).toBeInTheDocument();
  };

  it("Fork says from when the copy is that was made, and then makes a newer one", async () => {
    const { call, made } = server([...AWAY], copy);
    await pressWithoutAnswer(header, "sandbox-fork", { fork: call });
    // Work goes on in the sandbox meanwhile: the copy does not have it.
    await press("sandbox-fork");
    expect(
      await screen.findByText(
        /^The copy is there, made .*20\d\d.*\. What you changed since is not in it\. Press Fork again for a new one\.$/,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/^Forked/)).toBeNull();
    expect(screen.getByTestId("location")).not.toHaveTextContent(copy(1).id);
    expect(made).toHaveLength(1);
    expect(keys(call)).toHaveLength(1);

    await press("sandbox-fork");
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(copy(2).id),
    );
    expect(await screen.findByText(/^Forked/)).toBeInTheDocument();
    expect(made).toHaveLength(2);
  });

  it("Fork leads to the copy that was made", async () => {
    const { call } = server([...AWAY], copy);
    await pressWithoutAnswer(header, "sandbox-fork", { fork: call });
    await press("sandbox-fork");
    fireEvent.click(
      await screen.findByRole("button", { name: "Open the copy" }),
    );
    expect(screen.getByTestId("location")).toHaveTextContent(copy(1).id);
  });

  it.each([
    ["is marked as deleted", async () => ({ ...copy(1), state: "destroyed" })],
    [
      "is not found any more",
      async () => {
        throw new OmegaError({ state: OMEGA_STATE.NOT_FOUND, status: 404 });
      },
    ],
  ])("Fork makes a new copy when the first one %s", async (_, get) => {
    const { call, made } = server([...AWAY], copy);
    await pressWithoutAnswer(header, "sandbox-fork", { fork: call, get });
    await press("sandbox-fork");
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(copy(2).id),
    );
    expect(await screen.findByText(/^Forked/)).toBeInTheDocument();
    expect(made).toHaveLength(2);
    expect(keys(call)).toHaveLength(2);
  });

  it("Fork of another sandbox is a request of its own", async () => {
    const { call, made } = server([...AWAY], copy);
    const other = sandboxView({ id: copy(9).id, name: "other" });
    function Page() {
      const [shown, setShown] = useState(sandbox);
      return (
        <>
          <DetailActions sandbox={shown} />
          <button type="button" onClick={() => setShown(other)}>
            other sandbox
          </button>
        </>
      );
    }
    await pressWithoutAnswer(<Page />, "sandbox-fork", { fork: call });
    fireEvent.click(screen.getByText("other sandbox"));
    await press("sandbox-fork");
    await waitFor(() => expect(made).toHaveLength(2));
    expect(call.mock.lastCall[0]).toBe(other.id);
    expect(call.mock.lastCall[1]).toEqual({ name: "other-fork" });
    expect(keys(call)).toHaveLength(2);
  });

  it("Fork asks for the same copy when the sandbox got another name", async () => {
    const { call, made } = server([...AWAY], copy);
    function Page() {
      const [name, setName] = useState("first");
      return (
        <>
          <DetailActions sandbox={{ ...sandbox, name }} />
          <button type="button" onClick={() => setName("second")}>
            rename
          </button>
        </>
      );
    }
    await pressWithoutAnswer(<Page />, "sandbox-fork", { fork: call });
    fireEvent.click(screen.getByText("rename"));
    await press("sandbox-fork");
    await waitFor(() => expect(call).toHaveBeenCalledTimes(7));
    expect(call.mock.lastCall[1]).toEqual({ name: "first-fork" });
    expect(made).toHaveLength(1);
  });

  it.each([
    ["Snapshot in the header", header, "sandbox-quick-snapshot"],
    ["Take snapshot", tab, "snapshot-take"],
  ])(
    "%s shows the one that was taken and from when it is, and then takes another",
    async (_, page, id) => {
      const { call, made } = server([...AWAY], taken);
      // The list has it, but the page has not read it anew yet.
      const isAsked = () => call.mock.calls.length > AWAY.length;
      const snapshots = async () =>
        isAsked() ? made.map((_key, n) => taken(n + 1)) : [];
      await pressWithoutAnswer(page, id, { snapshot: call, snapshots });
      await press(id);
      expect(
        await screen.findByText(
          /^The snapshot is there, taken .*2026.*\. Press again if you need a newer one\.$/,
        ),
      ).toBeInTheDocument();
      expect(screen.queryByText("Snapshot taken")).toBeNull();
      expect(made).toHaveLength(1);
      expect(keys(call)).toHaveLength(1);
      await press(id);
      expect(await screen.findByText("Snapshot taken")).toBeInTheDocument();
      expect(made).toHaveLength(2);
    },
  );

  it.each([
    ["Snapshot in the header", header, "sandbox-quick-snapshot"],
    ["Take snapshot", tab, "snapshot-take"],
  ])(
    "%s takes a new one when the first was deleted meanwhile",
    async (_, page, id) => {
      const { call, made } = server([...AWAY], taken);
      await pressWithoutAnswer(page, id, {
        snapshot: call,
        snapshots: async () => [],
      });
      await press(id);
      expect(await screen.findByText("Snapshot taken")).toBeInTheDocument();
      expect(screen.queryByText(/The snapshot is there/)).toBeNull();
      expect(made).toHaveLength(2);
      expect(keys(call)).toHaveLength(2);
    },
  );

  it("Take snapshot takes a new one when the list has shown the first", async () => {
    const { call, made } = server([...AWAY], taken);
    await pressWithoutAnswer(tab, "snapshot-take", {
      snapshot: call,
      snapshots: async () => made.map((_key, n) => taken(n + 1)),
    });
    expect(await screen.findByTestId("snapshot-restore")).toBeInTheDocument();
    await press("snapshot-take");
    expect(await screen.findByText("Snapshot taken")).toBeInTheDocument();
    expect(made).toHaveLength(2);
    expect(keys(call)).toHaveLength(2);
  });

  it("Fork makes a new copy after two minutes", async () => {
    const { call, made } = server([...AWAY], copy);
    await pressWithoutAnswer(header, "sandbox-fork", { fork: call });
    await act(() => vi.advanceTimersByTimeAsync(121_000));
    await press("sandbox-fork");
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(copy(2).id),
    );
    expect(made).toHaveLength(2);
    expect(keys(call)).toHaveLength(2);
  });

  it("Fork still asks for the first copy after two minutes when the server may be at work", async () => {
    const { call, made } = server(["slow", "busy"], copy);
    renderSandboxes(header, { api: fakeApi({ fork: call }) });
    await press("sandbox-fork");
    await screen.findByText(/taking longer than usual/);
    await act(() => vi.advanceTimersByTimeAsync(121_000));
    await press("sandbox-fork");
    await waitFor(() => expect(call).toHaveBeenCalledTimes(2));
    expect(keys(call)).toHaveLength(1);
    expect(made).toHaveLength(1);
  });

  it("Snapshot in the header takes a new one after a look at the Snapshots tab", async () => {
    const { call, made } = server([...AWAY], taken);
    await pressWithoutAnswer(header, "sandbox-quick-snapshot", {
      snapshot: call,
    });
    fireEvent.click(screen.getByRole("button", { name: "Open the tab" }));
    await press("sandbox-quick-snapshot");
    expect(await screen.findByText("Snapshot taken")).toBeInTheDocument();
    expect(made).toHaveLength(2);
  });

  it("Fork makes another copy once the page has said that the first was made", async () => {
    const { call, made } = server(["lost", "not kept"], copy);
    renderSandboxes(header, { api: fakeApi({ fork: call }) });
    await press("sandbox-fork");
    await screen.findByText(/^The copy was made/, {}, { timeout: 3000 });
    await press("sandbox-fork");
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(copy(2).id),
    );
    expect(made).toHaveLength(2);
    expect(keys(call)).toHaveLength(2);
  });

  it("Fork goes on saying that it may still come while the server works", async () => {
    const { call, made } = server(["slow", "busy"], copy);
    renderSandboxes(header, { api: fakeApi({ fork: call }) });
    await press("sandbox-fork");
    await screen.findByText(/taking longer than usual/);
    const now = Date.now();
    vi.spyOn(Date, "now").mockImplementation(() => now + 40_000);
    await press("sandbox-fork");
    await waitFor(() =>
      expect(screen.getAllByText(/may still come/)).toHaveLength(2),
    );
    expect(call).toHaveBeenCalledTimes(2);
    expect(keys(call)).toHaveLength(1);
    expect(made).toHaveLength(1);
  });
});

describe("pressing a form's button again", () => {
  const openRestore = async (call) => {
    const api = fakeApi({
      snapshots: vi.fn(async () => [SNAPSHOT]),
      restore: call,
    });
    renderSandboxes(<SnapshotsTab sandbox={sandbox} />, { api });
    fireEvent.click(await screen.findByTestId("snapshot-restore"));
  };
  const pressRestore = async () => {
    await waitFor(() =>
      expect(screen.getByTestId("restore-confirm")).toBeEnabled(),
    );
    fireEvent.click(screen.getByTestId("restore-confirm"));
  };

  it("Restore asks anew after a refusal, instead of hearing the old one again", async () => {
    const { call, made } = server(["refused"], copy);
    await openRestore(call);
    await pressRestore();
    expect(await screen.findByTestId("restore-error")).toHaveTextContent(
      "at its limit",
    );
    await pressRestore();
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(copy(1).id),
    );
    expect(made).toHaveLength(1);
  });

  it("Restore opens the sandbox it already made when no answer had come", async () => {
    const { call, made } = server([...AWAY], copy);
    await openRestore(call);
    await pressRestore();
    await giveUp();
    expect(await screen.findByTestId("restore-error")).toHaveTextContent(
      "may have been made all the same",
    );
    await pressRestore();
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(copy(1).id),
    );
    expect(made).toHaveLength(1);
  });

  it("Restore still opens it when the connection was away for two presses", async () => {
    const { call, made } = server([...AWAY, ...Array(6).fill("no key")], copy);
    await openRestore(call);
    for (let presses = 0; presses < 2; presses += 1) {
      await pressRestore();
      await giveUp();
      expect(await screen.findByTestId("restore-error")).toHaveTextContent(
        "may have been made all the same",
      );
    }
    await pressRestore();
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(copy(1).id),
    );
    expect(made).toHaveLength(1);
  });

  it("Restore opens it when the answers broke off on the way", async () => {
    const { call, made } = server(Array(6).fill("broken"), copy);
    await openRestore(call);
    await pressRestore();
    await giveUp();
    expect(await screen.findByTestId("restore-error")).toHaveTextContent(
      "The answer did not arrive complete. The new sandbox may have been made all the same: look in the list of sandboxes in a few minutes, before you try again.",
    );
    await pressRestore();
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(copy(1).id),
    );
    expect(made).toHaveLength(1);
  });

  it.each([
    [16, 14],
    [20, 14],
    [27, 2],
  ])(
    "Restore pressed again after %i s, while the first one still works, is made once",
    async (second, away) => {
      // The gateway waits 30 s; the server forgets the key then, but works on.
      const begun = new Map();
      const made = [];
      let start = null;
      const call = vi.fn(async (...args) => {
        const { idempotencyKey } = args[args.length - 1];
        const at = Date.now();
        start ??= at;
        if (at > start && at - start < away * 1000) throw noSignInKey();
        if (at - begun.get(idempotencyKey) < 30_000) throw stillWorking();
        begun.set(idempotencyKey, at);
        made.push(idempotencyKey);
        throw lost();
      });
      await openRestore(call);
      await pressRestore();
      await act(() => vi.advanceTimersByTimeAsync(second * 1000));
      await pressRestore();
      await act(() => vi.advanceTimersByTimeAsync(60_000));
      expect(made).toHaveLength(1);
      expect(screen.getByTestId("restore-error")).toHaveTextContent(
        "taking longer than usual",
      );
    },
  );

  it("Restore that takes long is made once, and the page points to the list", async () => {
    const { call, made } = server(["slow"], copy);
    await openRestore(call);
    await pressRestore();
    const error = await screen.findByTestId("restore-error");
    expect(error).toHaveTextContent(
      "The new sandbox is taking longer than usual and may still come. Look in the list of sandboxes in a few minutes",
    );
    expect(made).toHaveLength(1);
  });

  it("Restore with another name is another sandbox", async () => {
    const { call, made } = server([...AWAY], copy);
    await openRestore(call);
    await pressRestore();
    await giveUp();
    await screen.findByTestId("restore-error");
    fireEvent.change(screen.getByTestId("restore-name"), {
      target: { value: "second try" },
    });
    await pressRestore();
    await waitFor(() => expect(made).toHaveLength(2));
  });

  it("Create opens the sandbox it already made when no answer had come", async () => {
    const { call, made } = server([...AWAY], copy);
    const onCreated = vi.fn();
    renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={CAPS_V2}
        onClose={() => {}}
        onCreated={onCreated}
      />,
      { api: fakeApi({ create: call }) },
    );
    const form = await screen.findByTestId("create-sandbox-drawer");
    fireEvent.submit(form);
    await giveUp();
    expect(await screen.findByTestId("create-error")).toHaveTextContent(
      "may have been made all the same",
    );
    fireEvent.submit(form);
    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    expect(made).toHaveLength(1);
  });

  it("Create asks anew after a refusal whose first answer was lost", async () => {
    const { call, made } = server(["too many, lost"], copy);
    const onCreated = vi.fn();
    renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={CAPS_V2}
        onClose={() => {}}
        onCreated={onCreated}
      />,
      { api: fakeApi({ create: call }) },
    );
    const form = await screen.findByTestId("create-sandbox-drawer");
    fireEvent.submit(form);
    await giveUp();
    const error = await screen.findByTestId("create-error");
    expect(error).toHaveTextContent("Many sandboxes are being made right now.");
    expect(error).not.toHaveTextContent("may have been made");
    fireEvent.submit(form);
    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    expect(made).toHaveLength(1);
  });

  it("Create says nothing about a sandbox when the server had no room for one", async () => {
    const { call, made } = server(["full", "full"], copy);
    renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={CAPS_V2}
        onClose={() => {}}
        onCreated={() => {}}
      />,
      { api: fakeApi({ create: call }) },
    );
    fireEvent.submit(await screen.findByTestId("create-sandbox-drawer"));
    const error = await screen.findByTestId("create-error");
    expect(error).toHaveTextContent("so the sandbox was not started.");
    expect(error).not.toHaveTextContent(/may have been made|longer than/);
    expect(made).toHaveLength(0);
  });
});

describe("a create that was pressed in one workspace", () => {
  const { common } = axios.defaults.headers;
  beforeEach(() => {
    common["X-Workspace-Id"] = "one";
  });
  afterEach(() => {
    delete common["X-Workspace-Id"];
  });

  it("is not sent again once the tab is in another one", async () => {
    const { call, made } = server(["lost"], copy);
    const onCreated = vi.fn();
    renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={CAPS_V2}
        onClose={() => {}}
        onCreated={onCreated}
      />,
      { api: fakeApi({ create: call }) },
    );
    fireEvent.submit(await screen.findByTestId("create-sandbox-drawer"));
    await waitFor(() => expect(call).toHaveBeenCalledTimes(1));
    common["X-Workspace-Id"] = "two";
    await giveUp();
    expect(call).toHaveBeenCalledTimes(1);
    expect(made).toHaveLength(1);
    expect(onCreated).not.toHaveBeenCalled();
  });

  it("still says that the first send may have worked", async () => {
    const create = vi.fn(async () => {
      if (create.mock.calls.length === 1) throw lost();
      // Switched while a new sign-in key was fetched for the second send.
      common["X-Workspace-Id"] = "two";
      throw new Error(PLACE_CHANGED);
    });
    renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={CAPS_V2}
        onClose={() => {}}
        onCreated={() => {}}
      />,
      { api: fakeApi({ create }) },
    );
    fireEvent.submit(await screen.findByTestId("create-sandbox-drawer"));
    await giveUp();
    expect(create).toHaveBeenCalledTimes(2);
    const error = await screen.findByTestId("create-error");
    expect(error).toHaveTextContent("may have been made all the same");
    expect(error).not.toHaveTextContent("nothing was changed");
  });

  it("still says the first send may have worked when the repeat hits an expired sign-in", async () => {
    const create = vi.fn(async () => {
      if (create.mock.calls.length === 1) throw lost();
      throw new OmegaError({
        state: OMEGA_STATE.ERROR,
        status: 200,
        code: "malformed_response",
        signInExpired: true,
      });
    });
    renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={CAPS_V2}
        onClose={() => {}}
        onCreated={() => {}}
      />,
      { api: fakeApi({ create }) },
    );
    fireEvent.submit(await screen.findByTestId("create-sandbox-drawer"));
    await giveUp();
    expect(create).toHaveBeenCalledTimes(2);
    const error = await screen.findByTestId("create-error");
    expect(error).toHaveTextContent(
      "Your sign-in to this site has expired. Reload the page.",
    );
    expect(error).toHaveTextContent("may have been made all the same");
    expect(error).not.toHaveTextContent("nothing was changed");
  });

  it.each([
    [
      "leftBefore without sign-in key",
      () =>
        leftBefore(
          new OmegaError({
            state: OMEGA_STATE.UNAVAILABLE,
            status: null,
            code: "session_exchange_unavailable",
          }),
        ),
    ],
    ["a bare broken-off error", () => new TypeError("Failed to fetch")],
    [
      "a browser DOMException",
      () => {
        // Real browser DOMException.prototype.message checks its internal slot
        // and throws Illegal invocation on an Object.create clone.
        const domError = Object.create({
          get message() {
            if (this !== domError) throw new TypeError("Illegal invocation");
            return "The operation was aborted.";
          },
        });
        return domError;
      },
    ],
  ])(
    "preserves both expired sign-in and may-have-been-made when %s is followed by expired sign-in",
    async (_label, firstFailure) => {
      const create = vi.fn(async () => {
        if (create.mock.calls.length === 1) throw firstFailure();
        throw new OmegaError({
          state: OMEGA_STATE.ERROR,
          status: 200,
          code: "malformed_response",
          signInExpired: true,
        });
      });
      renderSandboxes(
        <CreateSandboxDrawer
          open
          caps={CAPS_V2}
          onClose={() => {}}
          onCreated={() => {}}
        />,
        { api: fakeApi({ create }) },
      );
      fireEvent.submit(await screen.findByTestId("create-sandbox-drawer"));
      await giveUp();
      expect(create).toHaveBeenCalledTimes(2);
      const error = await screen.findByTestId("create-error");
      expect(error).toHaveTextContent(
        "Your sign-in to this site has expired. Reload the page.",
      );
      expect(error).toHaveTextContent("may have been made all the same");
      expect(error).not.toHaveTextContent("nothing was changed");
    },
  );

  it("drops the expired sign-in mark on a later press turned back for another reason", async () => {
    const keys = [];
    const create = vi.fn(async (_input, { idempotencyKey }) => {
      keys.push(idempotencyKey);
      if (create.mock.calls.length === 1) throw lost();
      if (create.mock.calls.length === 2) {
        throw new OmegaError({
          state: OMEGA_STATE.ERROR,
          status: 200,
          code: "malformed_response",
          signInExpired: true,
        });
      }
      throw new OmegaError({
        state: OMEGA_STATE.UNAVAILABLE,
        status: 503,
        code: "omega_gateway_draining",
      });
    });
    renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={CAPS_V2}
        onClose={() => {}}
        onCreated={() => {}}
      />,
      { api: fakeApi({ create }) },
    );
    const form = await screen.findByTestId("create-sandbox-drawer");
    fireEvent.submit(form);
    await giveUp();
    expect(await screen.findByTestId("create-error")).toHaveTextContent(
      "Your sign-in to this site has expired. Reload the page.",
    );

    fireEvent.submit(form);
    await giveUp();
    const error = await screen.findByTestId("create-error");
    expect(error).toHaveTextContent("may have been made all the same");
    expect(error).not.toHaveTextContent(
      "Your sign-in to this site has expired",
    );
    expect(new Set(keys).size).toBe(1);
  });

  const signInUnconfirmed401 = () =>
    new OmegaError({
      state: OMEGA_STATE.REFUSED,
      status: 401,
      code: null,
      message:
        "Future AGI couldn't confirm your sign-in with Omega. Try again in a moment. If it keeps happening, contact Future AGI support.",
      signInExpired: true,
    });
  const sameSiteExpired200 = () =>
    new OmegaError({
      state: OMEGA_STATE.ERROR,
      status: 200,
      code: MALFORMED_RESPONSE,
      signInExpired: true,
    });
  const plainMalformed200 = () =>
    new OmegaError({
      state: OMEGA_STATE.ERROR,
      status: 200,
      code: MALFORMED_RESPONSE,
    });

  it.each([
    ["401 proxy refusal", signInUnconfirmed401, true],
    ["same-site redirect 200 HTML", sameSiteExpired200, true],
    ["200 malformed response without expired mark", plainMalformed200, false],
  ])(
    "warns and keeps the same key across a busy retry after %s on the first send",
    async (_label, firstFailure, expectsExpiredText) => {
      const keys = [];
      const onCreated = vi.fn();
      const create = vi.fn(async (_input, { idempotencyKey }) => {
        keys.push(idempotencyKey);
        if (keys.length === 1) throw firstFailure();
        if (keys.length === 2) throw gatewayRestarts();
        return sandboxView({ id: "sbx_once", name: "once" });
      });
      renderSandboxes(
        <CreateSandboxDrawer
          open
          caps={CAPS_V2}
          onClose={() => {}}
          onCreated={onCreated}
        />,
        { api: fakeApi({ create }) },
      );
      const form = await screen.findByTestId("create-sandbox-drawer");

      // Press 1: single refusal (0 automatic retries), warns may have been made.
      fireEvent.submit(form);
      await giveUp();
      expect(create).toHaveBeenCalledTimes(1);
      const firstError = await screen.findByTestId("create-error");
      if (expectsExpiredText) {
        expect(firstError).toHaveTextContent(
          "Your sign-in to this site has expired. Reload the page.",
        );
      }
      expect(firstError).toHaveTextContent("may have been made all the same");

      // Press 2: gateway busy -> 1 call (0 automatic retries), same key,
      // warning kept, zero sign-in/reload words and no "nothing was sent".
      fireEvent.submit(form);
      await giveUp();
      expect(create).toHaveBeenCalledTimes(2);
      const secondError = await screen.findByTestId("create-error");
      expect(secondError).toHaveTextContent("may have been made all the same");
      expect(secondError).not.toHaveTextContent(/sign-in|reload/i);
      expect(secondError).not.toHaveTextContent(
        /nothing was (?:sent|changed)/i,
      );

      // Press 3: gateway free -> same key again, succeeds once.
      fireEvent.submit(form);
      await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
      expect(keys).toHaveLength(3);
      expect(new Set(keys).size).toBe(1);
    },
  );

  it.each([
    ["workspace switch", () => new Error(PLACE_CHANGED)],
    ["unreachable session exchange", () => sayNotSent(noSignInKey())],
  ])(
    "avoids contradictory not-sent words when Press 2 after 401 proxy hits %s",
    async (_label, secondFailure) => {
      const keys = [];
      const create = vi.fn(async (_input, { idempotencyKey }) => {
        keys.push(idempotencyKey);
        if (keys.length === 1) throw signInUnconfirmed401();
        throw secondFailure();
      });
      renderSandboxes(
        <CreateSandboxDrawer
          open
          caps={CAPS_V2}
          onClose={() => {}}
          onCreated={() => {}}
        />,
        { api: fakeApi({ create }) },
      );
      const form = await screen.findByTestId("create-sandbox-drawer");

      fireEvent.submit(form);
      await giveUp();
      fireEvent.submit(form);
      await giveUp();

      const error = await screen.findByTestId("create-error");
      expect(error).toHaveTextContent("may have been made all the same");
      expect(error).not.toHaveTextContent(/sign-in|reload/i);
      expect(error).not.toHaveTextContent(/nothing was (?:sent|changed)/i);
      expect(keys).toHaveLength(2);
      expect(new Set(keys).size).toBe(1);
    },
  );

  it("keeps the same key and both warnings when Press 2 is still blocked by expired sign-in", async () => {
    const keys = [];
    const create = vi.fn(async (_input, { idempotencyKey }) => {
      keys.push(idempotencyKey);
      throw signInUnconfirmed401();
    });
    renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={CAPS_V2}
        onClose={() => {}}
        onCreated={() => {}}
      />,
      { api: fakeApi({ create }) },
    );
    const form = await screen.findByTestId("create-sandbox-drawer");

    fireEvent.submit(form);
    await giveUp();
    fireEvent.submit(form);
    await giveUp();

    expect(create).toHaveBeenCalledTimes(2);
    const error = await screen.findByTestId("create-error");
    expect(error).toHaveTextContent(
      "Your sign-in to this site has expired. Reload the page.",
    );
    expect(error).toHaveTextContent("may have been made all the same");
    expect(new Set(keys).size).toBe(1);
  });

  it("clears the unanswered warning and key when Press 2 gets a definitive server refusal", async () => {
    const keys = [];
    const create = vi.fn(async (_input, { idempotencyKey }) => {
      keys.push(idempotencyKey);
      if (keys.length === 1) throw signInUnconfirmed401();
      if (keys.length === 2) throw refused();
      return sandboxView({ id: "sbx_fresh", name: "fresh" });
    });
    const onCreated = vi.fn();
    renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={CAPS_V2}
        onClose={() => {}}
        onCreated={onCreated}
      />,
      { api: fakeApi({ create }) },
    );
    const form = await screen.findByTestId("create-sandbox-drawer");

    fireEvent.submit(form);
    await giveUp();
    fireEvent.submit(form);
    await giveUp();
    const error = await screen.findByTestId("create-error");
    expect(error).toHaveTextContent("at its limit of running sandboxes");
    expect(error).not.toHaveTextContent("may have been made all the same");
    expect(keys[1]).toBe(keys[0]);

    fireEvent.submit(form);
    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    expect(keys[2]).not.toBe(keys[0]);
  });

  it("distinguishes pre-send mint expiry from post-send 401 proxy refusal through the real client", async () => {
    const opaqueRedirect = { type: "opaqueredirect", status: 0, ok: false };
    const sentKeys = [];
    let phase = "mint-expired";
    const mintAssertion = vi.fn(async () => {
      if (phase === "mint-expired") throw noSignInKey();
      return { token: "omega_delegate_x", expiresAt: 0 };
    });
    const fetchImpl = vi.fn(async (url, init) => {
      if (url === "/omega/api/healthz" && init?.redirect === "manual") {
        return opaqueRedirect;
      }
      sentKeys.push(init.headers["Idempotency-Key"]);
      if (phase === "proxy-401") {
        return new Response("Sign in", {
          status: 401,
          headers: { "content-type": "text/html" },
        });
      }
      return new Response(
        JSON.stringify({
          sandbox: sandboxView({ id: "sbx_real", name: "real" }),
        }),
        { status: 201, headers: { "content-type": "application/json" } },
      );
    });
    const realApi = createSandboxesApi(
      createOmegaClient({ fetchImpl, mintAssertion }),
    );
    const createSpy = vi.fn((input, sent) => realApi.create(input, sent));
    const onCreated = vi.fn();
    renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={CAPS_V2}
        onClose={() => {}}
        onCreated={onCreated}
      />,
      { api: fakeApi({ create: createSpy }) },
    );
    const form = await screen.findByTestId("create-sandbox-drawer");

    // Pre-send mint failure: nothing left the browser, so no may-have-been-made warning.
    fireEvent.submit(form);
    await giveUp();
    const mintError = await screen.findByTestId("create-error");
    expect(mintError).toHaveTextContent(
      "Your sign-in to this site has expired. Reload the page.",
    );
    expect(mintError).not.toHaveTextContent("may have been made all the same");
    expect(sentKeys).toHaveLength(0);

    // Post-send 401 proxy refusal: fresh key (not Press 1's), warns may have been made.
    phase = "proxy-401";
    fireEvent.submit(form);
    await giveUp();
    const proxyError = await screen.findByTestId("create-error");
    expect(proxyError).toHaveTextContent(
      "Your sign-in to this site has expired. Reload the page.",
    );
    expect(proxyError).toHaveTextContent("may have been made all the same");
    expect(sentKeys).toHaveLength(1);
    expect(createSpy.mock.calls[1][1].idempotencyKey).not.toBe(
      createSpy.mock.calls[0][1].idempotencyKey,
    );

    // Signed in again: next press reuses the exact same Idempotency-Key.
    phase = "ok";
    fireEvent.submit(form);
    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    expect(sentKeys).toHaveLength(2);
    expect(sentKeys[1]).toBe(sentKeys[0]);
    expect(createSpy.mock.calls[2][1].idempotencyKey).toBe(
      createSpy.mock.calls[1][1].idempotencyKey,
    );
  });

  it("Fork warns on a 401 proxy refusal and replays with the same key and isThere check on Press 2", async () => {
    const keys = [];
    const madeCopy = copy(1);
    const fork = vi.fn(async (_id, _input, { idempotencyKey }) => {
      keys.push(idempotencyKey);
      if (keys.length === 1) throw signInUnconfirmed401();
      return madeCopy;
    });
    const get = vi.fn(async () => madeCopy);
    renderSandboxes(<DetailActions sandbox={sandbox} />, {
      api: fakeApi({ fork, get }),
    });

    fireEvent.click(await screen.findByTestId("sandbox-fork"));
    await giveUp();
    expect(
      await screen.findByText(
        /Your sign-in to this site has expired\..*may have been made all the same/,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Open the list" }),
    ).toBeInTheDocument();

    await waitFor(() =>
      expect(screen.getByTestId("sandbox-fork")).toBeEnabled(),
    );
    fireEvent.click(screen.getByTestId("sandbox-fork"));
    expect(
      await screen.findByText(
        /^The copy is there, made .*Press Fork again for a new one\.$/,
      ),
    ).toBeInTheDocument();
    expect(get).toHaveBeenCalledWith(madeCopy.id);
    expect(keys).toHaveLength(2);
    expect(keys[1]).toBe(keys[0]);
  });

  it("is not sent there with a new sign-in key either", async () => {
    const fetchImpl = vi.fn(async () => {
      common["X-Workspace-Id"] = "two";
      return new Response(JSON.stringify({ retryable: true }), {
        status: 401,
        headers: { "content-type": "application/json" },
      });
    });
    const mintAssertion = vi.fn(async () => ({ token: "omega_delegate_x" }));
    const api = createSandboxesApi(
      createOmegaClient({ fetchImpl, mintAssertion }),
    );
    await expect(
      api.create({ size: "small" }, { idempotencyKey: "one-press" }),
    ).rejects.toThrow("You switched to another workspace");
    expect(mintAssertion).toHaveBeenCalledTimes(2);
    expect(fetchImpl).toHaveBeenCalledTimes(1);
  });
});

describe("when a request may be sent again", () => {
  it("goes on asking when only the repeat got no key, but not when too many were asked for", () => {
    const [none, tooManyKeys] = [
      "session_exchange_unavailable",
      "session_exchange_throttled",
    ].map((code) =>
      leftBefore(new OmegaError({ state: OMEGA_STATE.UNAVAILABLE, code })),
    );
    expect(maySendAgain(3, none, 5_000)).toBe(true);
    expect(maySendAgain(3, tooManyKeys, 5_000)).toBe(false);
    expect([none, tooManyKeys].map(isUnanswered)).toEqual([true, true]);
  });

  it("asks for another sign-in key only when the first one failed soon", () => {
    expect(maySendAgain(0, noSignInKey(), 500)).toBe(true);
    expect(maySendAgain(0, noSignInKey(), 20_000)).toBe(false);
  });

  const failure = (facts) => new OmegaError({ message: "x", ...facts });
  const { UNAVAILABLE, ERROR, REFUSED } = OMEGA_STATE;
  const machineOut = failure({
    state: UNAVAILABLE,
    status: 503,
    code: "sandboxes_unavailable",
    reason: "sandbox_host_unreachable",
  });

  it.each([
    ["a lost connection", lost(), true, true],
    ["an answer that broke off", brokenOff(), true, true],
    ["a switch to another workspace", new Error(PLACE_CHANGED), false, false],
    [
      "a refused sign-in",
      failure({ state: REFUSED, status: 401 }),
      true,
      false,
    ],
    [
      "a non-expired 403 refusal",
      failure({ state: REFUSED, status: 403 }),
      false,
      false,
    ],
    [
      "an expired 401 proxy refusal",
      failure({ state: REFUSED, status: 401, signInExpired: true }),
      false,
      true,
    ],
    [
      "an expired 403 proxy refusal",
      failure({ state: REFUSED, status: 403, signInExpired: true }),
      false,
      true,
    ],
    [
      "an expired 200 HTML proxy refusal",
      failure({
        state: ERROR,
        status: 200,
        code: MALFORMED_RESPONSE,
        signInExpired: true,
      }),
      false,
      true,
    ],
    [
      "a plain 200 malformed response",
      failure({ state: ERROR, status: 200, code: MALFORMED_RESPONSE }),
      false,
      true,
    ],
    [
      "an expired 503 Offline worker refusal",
      failure({ state: UNAVAILABLE, status: 503, signInExpired: true }),
      false,
      true,
    ],
    [
      "an expired pre-send session exchange failure",
      failure({
        state: UNAVAILABLE,
        status: null,
        code: "session_exchange_unavailable",
        signInExpired: true,
      }),
      false,
      false,
    ],
    [
      "an expired pre-send invalid session exchange response",
      failure({
        state: UNAVAILABLE,
        status: null,
        code: "invalid_session_exchange_response",
        signInExpired: true,
      }),
      false,
      false,
    ],
    [
      "an expired post-send re-mint failure",
      leftBefore(
        failure({
          state: UNAVAILABLE,
          status: null,
          code: "session_exchange_unavailable",
          signInExpired: true,
        }),
      ),
      false,
      true,
    ],
    ["a gateway that gave up", tooLong(), false, true],
    [
      "a gateway that lost the server",
      failure({
        state: UNAVAILABLE,
        status: 502,
        code: "omega_remote_unreachable",
      }),
      false,
      true,
    ],
    [
      "work that was tried and failed",
      failure({
        state: UNAVAILABLE,
        status: 502,
        code: "sandbox_provider_failed",
      }),
      false,
      false,
    ],
    ["a sandbox machine that is out", machineOut, false, true],
    ["work that still goes on", stillWorking(), true, true],
    ["work that is done, without its answer", noLongerKept, false, true],
    ["a server without room", full(), true, false],
    [
      "a refusal",
      failure({ state: ERROR, status: 409, code: "quota_exceeded" }),
      false,
      false,
    ],
  ])("%s", (_, error, again, unanswered) => {
    expect(maySendAgain(0, error, 0)).toBe(again);
    expect(maySendAgain(0, error, 26_000)).toBe(false);
    expect(isUnanswered(error)).toBe(unanswered);
  });
});

// Omega wants a recent check that it's this person: no request leaves before.
describe("a request that waits for a sign-in check", () => {
  const needsCheck = () =>
    new OmegaError({
      state: OMEGA_STATE.REAUTH,
      status: 401,
      code: "omega_reauthentication_required",
    });

  it("is not sent again by the page and says nothing of something made", () => {
    expect(isUnanswered(needsCheck())).toBe(false);
    expect(maySendAgain(0, needsCheck(), 500)).toBe(false);
    expect(
      makeErrorText(needsCheck(), { what: "The copy", where: "the list" }),
    ).not.toMatch(/may have been made/);
  });

  it("may have been made when an earlier send of it had left", () => {
    const error = leftBefore(needsCheck());
    expect(isUnanswered(error)).toBe(true);
    expect(maySendAgain(0, error, 500)).toBe(false);
    expect(
      makeErrorText(error, { what: "The copy", where: "the list" }),
    ).toMatch(/The copy may have been made all the same/);
  });

  it("does not forget the lost answer before it, and goes out under the first key", async () => {
    const { call, made } = server(["lost"], copy);
    const fork = vi.fn(async (...args) => {
      if (fork.waits) throw needsCheck();
      try {
        return await call(...args);
      } catch (error) {
        fork.waits = true;
        throw error;
      }
    });
    renderSandboxes(<DetailActions sandbox={sandbox} />, {
      api: fakeApi({ fork }),
    });
    fireEvent.click(screen.getByTestId("sandbox-fork"));
    expect(
      await screen.findByText(/The copy may have been made all the same/),
    ).toBeInTheDocument();
    const sends = fork.mock.calls.length;
    await giveUp();
    expect(fork).toHaveBeenCalledTimes(sends);

    fork.waits = false;
    await waitFor(() =>
      expect(screen.getByTestId("sandbox-fork")).toBeEnabled(),
    );
    fireEvent.click(screen.getByTestId("sandbox-fork"));
    expect(await screen.findByText(/^The copy is there/)).toBeInTheDocument();
    expect(made).toHaveLength(1);
  });
});
