import React from "react";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { OmegaError, OMEGA_STATE } from "src/sections/omega/shared/omegaStates";

import CreateSandboxDrawer from "../create/CreateSandboxDrawer";
import DetailActions from "../detail/DetailActions";
import SnapshotsTab from "../detail/SnapshotsTab";
import { CAPS_V2, fakeApi, renderSandboxes, sandboxView } from "./helpers";

const lost = () =>
  new OmegaError({
    state: OMEGA_STATE.UNAVAILABLE,
    message: "Omega isn't responding right now. Try again in a moment.",
  });
const refused = () =>
  new OmegaError({
    state: OMEGA_STATE.ERROR,
    status: 409,
    code: "quota_exceeded",
    message: "This workspace is at its limit of running sandboxes.",
  });
const stillWorking = () =>
  new OmegaError({
    state: OMEGA_STATE.ERROR,
    status: 409,
    code: "idempotency_conflict",
    message: "A request with this Idempotency-Key is already in progress.",
  });

/**
 * A server that remembers keys, as the real one does: a key it has seen gets
 * the first answer again, also when that was a refusal. `answers` lists what
 * happens to each reply in turn: "lost" does the work and drops the reply.
 */
function server(answers, make) {
  const seen = new Map();
  const made = [];
  const call = vi.fn(async (...args) => {
    const { idempotencyKey } = args[args.length - 1];
    const next = answers.shift() ?? "ok";
    if (next === "busy") throw stillWorking();
    if (!seen.has(idempotencyKey)) {
      if (next === "refused") seen.set(idempotencyKey, refused());
      else {
        made.push(idempotencyKey);
        seen.set(idempotencyKey, make(made.length));
      }
    }
    if (next === "lost") throw lost();
    const answer = seen.get(idempotencyKey);
    if (answer instanceof Error) throw answer;
    return answer;
  });
  return { call, made };
}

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

  it("Fork: says that it may have worked when no answer came at all", async () => {
    const { call } = server(["lost", "lost"], copy);
    renderSandboxes(<DetailActions sandbox={sandbox} />, {
      api: fakeApi({ fork: call }),
    });
    fireEvent.click(screen.getByTestId("sandbox-fork"));
    expect(
      await screen.findByText(/The fork may have been made all the same/),
    ).toBeInTheDocument();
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
    const { call, made } = server(["lost", "lost"], copy);
    await openRestore(call);
    await pressRestore();
    expect(await screen.findByTestId("restore-error")).toHaveTextContent(
      "may have been made all the same",
    );
    await pressRestore();
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(copy(1).id),
    );
    expect(made).toHaveLength(1);
  });

  it("Restore with another name is another sandbox", async () => {
    const { call, made } = server(["lost", "lost"], copy);
    await openRestore(call);
    await pressRestore();
    await screen.findByTestId("restore-error");
    fireEvent.change(screen.getByTestId("restore-name"), {
      target: { value: "second try" },
    });
    await pressRestore();
    await waitFor(() => expect(made).toHaveLength(2));
  });

  it("Create opens the sandbox it already made when no answer had come", async () => {
    const { call, made } = server(["lost", "lost"], copy);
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
    expect(await screen.findByTestId("create-error")).toHaveTextContent(
      "may have been made all the same",
    );
    fireEvent.submit(form);
    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    expect(made).toHaveLength(1);
  });
});
