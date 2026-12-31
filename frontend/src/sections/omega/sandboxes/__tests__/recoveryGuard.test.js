import { describe, expect, it } from "vitest";

import { resolveRecovery } from "../lib/recovery";
import { guardRecovery } from "../lib/recoveryGuard";
import {
  admin,
  c1,
  c3,
  c4,
  c5,
  confirmed,
  evidence,
  failureEvidence,
  member,
  readReady,
  updater,
} from "./recoveryFixtures";

const fallback = { model: null, fallback: true };
const edit = (fn) => (input, viewer) => fn(resolveRecovery(input, viewer));

describe("Recovery model guard", () => {
  it.each([
    ["host with a guide", evidence(c1), admin],
    ["member handoff", evidence(c1), member],
    ["service diagnostic with Updates", confirmed(c3), updater],
    ["scoped size repair", confirmed(c4, { component: "creation" }), admin],
    ["mixed size evidence with a verified pair", evidence(c5), admin],
    ["confirmed ready list", confirmed(readReady("list")), admin],
    ["confirmed ready Settings", confirmed(readReady("settings")), admin],
    ["open record", confirmed(readReady("record")), member],
    [
      "held diagnostic with signed-out action",
      failureEvidence(c3, "signed-out"),
      admin,
    ],
    [
      "held diagnostic while a recent sign-in check is missing",
      failureEvidence(c3, "reauth-required"),
      admin,
    ],
  ])("BS-RESOLVER-FROZEN accepts %s", (_name, input, viewer) => {
    expect(guardRecovery(input, viewer)).toEqual({
      model: resolveRecovery(input, viewer),
      fallback: false,
    });
  });

  it("BS-RESOLVER-FROZEN fails closed when the resolver throws", () => {
    expect(
      guardRecovery(evidence(c1), admin, () => {
        throw new Error("Synthetic resolver fault");
      }),
    ).toEqual(fallback);
  });

  it.each([
    ["partial model", () => ({ cause: "HOST" })],
    [
      "missing check component",
      edit((model) => ({
        ...model,
        check: { lines: [], outcome: null, secondary: null },
      })),
    ],
    [
      "multiple primary actions",
      edit((model) => ({ ...model, primary: [model.primary, model.primary] })),
    ],
    [
      "mismatched target",
      edit((model) => ({
        ...model,
        primary: { ...model.primary, target: "sizes" },
      })),
    ],
    [
      "unrecognized action",
      edit((model) => ({
        ...model,
        primary: { ...model.primary, id: "open-admin-directory" },
      })),
    ],
    [
      "inconsistent eligibility and reason",
      edit((model) => ({ ...model, createReason: null })),
    ],
    [
      "unsupported creation grant",
      edit((model) => ({ ...model, canCreateNow: true, createReason: null })),
    ],
  ])("BS-RESOLVER-FROZEN rejects %s", (_name, resolve) => {
    expect(guardRecovery(evidence(c1), admin, resolve)).toEqual(fallback);
  });

  it.each([
    ["guide from previous edit authority", evidence(c1), admin, member],
    ["Settings from previous edit authority", evidence(c4), admin, member],
    ["diagnostic from previous edit authority", evidence(c3), admin, member],
    ["Updates from previous Updates authority", evidence(c3), updater, admin],
    [
      "Updates with edit authority revoked",
      evidence(c3),
      updater,
      { ...member, canOpenUpdates: true },
    ],
  ])("BS-RESOLVER-FROZEN rejects %s", (_name, input, previous, viewer) => {
    expect(
      guardRecovery(input, viewer, (current) =>
        resolveRecovery(current, previous),
      ),
    ).toEqual(fallback);
  });

  it("BS-RESOLVER-FROZEN rejects a Sign in action for a session that only has to confirm", () => {
    const signedOut = resolveRecovery(failureEvidence(c3, "signed-out"), admin);
    expect(
      guardRecovery(
        failureEvidence(c3, "reauth-required"),
        admin,
        (input, viewer) => {
          const model = resolveRecovery(input, viewer);
          return {
            ...model,
            check: { ...model.check, secondary: signedOut.check.secondary },
          };
        },
      ),
    ).toEqual(fallback);
  });

  it("BS-RESOLVER-FROZEN rejects the model from a retired workspace or generation", () => {
    const prior = evidence(c1);
    const resolve = () => resolveRecovery(prior, admin);
    expect(guardRecovery({ ...prior, generation: 2 }, admin, resolve)).toEqual(
      fallback,
    );
    expect(
      guardRecovery(
        { ...prior, scope: { ...prior.scope, workspaceId: "ws_other" } },
        admin,
        resolve,
      ),
    ).toEqual(fallback);
  });

  it("BS-RESOLVER-FROZEN rejects a previous workspace's HOST model despite fresh HOST evidence", () => {
    const prior = resolveRecovery(confirmed(c1), admin);
    const current = confirmed(
      { ...c1, scope: { ...c1.scope, workspaceId: "ws_new" } },
      { completedAt: c1.checkedAt + 60_000 },
    );
    const viewer = { ...admin, workspaceName: "Current Lab" };
    const fresh = resolveRecovery(current, viewer);

    expect(guardRecovery(current, viewer, () => fresh)).toEqual({
      model: fresh,
      fallback: false,
    });
    expect(guardRecovery(current, viewer, () => prior)).toEqual(fallback);
  });

  it.each([
    ["workspace name", { ...admin, workspaceName: "Previous Lab" }, 0],
    ["supporting answer time", admin, -60_000],
  ])(
    "BS-RESOLVER-FROZEN rejects a request with stale %s",
    (_name, priorViewer, offset) => {
      const current = evidence(c1);
      const prior = resolveRecovery(
        evidence({ ...c1, checkedAt: c1.checkedAt + offset }),
        priorViewer,
      );
      expect(
        guardRecovery(
          current,
          admin,
          edit((model) => ({ ...model, request: prior.request })),
        ),
      ).toEqual(fallback);
    },
  );

  it("BS-RESOLVER-FROZEN rejects a stale workspace in the body even when the request is current", () => {
    const current = evidence(c1);
    const prior = resolveRecovery(current, {
      ...member,
      workspaceName: "Previous Lab",
    });
    expect(
      guardRecovery(
        current,
        member,
        edit((model) => ({ ...model, body: prior.body })),
      ),
    ).toEqual(fallback);
  });

  it("BS-RESOLVER-FROZEN rejects a stale check time on otherwise current copy", () => {
    const current = failureEvidence(c1, "timeout");
    const prior = resolveRecovery(
      failureEvidence(c1, "timeout", { completedAt: c1.checkedAt - 60_000 }),
      admin,
    );
    expect(
      guardRecovery(
        current,
        admin,
        edit((model) => ({ ...model, check: prior.check })),
      ),
    ).toEqual(fallback);
  });

  it("BS-RESOLVER-FROZEN rejects a ready result not bound to the current answer", () => {
    const ready = confirmed(readReady("list"));
    expect(
      guardRecovery(
        { ...ready, check: { ...ready.check, answerIdentity: "previous" } },
        admin,
        () => resolveRecovery(ready, admin),
      ),
    ).toEqual(fallback);
  });

  it("BS-RESOLVER-FROZEN rejects a runnable mixed offer without a verified current pair", () => {
    const mixed = evidence(c5);
    const accepted = resolveRecovery(mixed, admin);
    expect(accepted.canCreateNow).toBe(true);
    const current = { ...c5, candidates: { ...c5.candidates, pairs: [] } };
    expect(guardRecovery(evidence(current), admin, () => accepted)).toEqual(
      fallback,
    );
  });
});
