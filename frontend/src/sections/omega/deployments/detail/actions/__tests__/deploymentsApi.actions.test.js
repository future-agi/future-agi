import { describe, expect, it, vi } from "vitest";

import {
  createDeploymentsApi,
  deploymentRoutes,
} from "../../../api/deploymentsApi";
import { ID } from "../../../__tests__/helpers";
import { headerOf } from "./actionFixtures";

const make = () => {
  const omegaJson = vi.fn(async () => ({}));
  return { api: createDeploymentsApi({ omegaJson }), omegaJson };
};
const lastCall = (omegaJson) => omegaJson.mock.calls.at(-1);
const FORBIDDEN = ["by", "actor", "owner"];

describe("action routes", () => {
  it.each(["stop", "resume", "restart", "redeploy"])(
    "%s route is the deployment's own path",
    (name) => {
      expect(deploymentRoutes[name](ID)).toBe(
        `/workspace/deployments/${ID}/${name}`,
      );
    },
  );

  it.each(["stop", "resume", "restart", "redeploy"])(
    "%s route refuses a bad deployment id",
    (name) => {
      expect(() => deploymentRoutes[name]("../x")).toThrow(TypeError);
    },
  );
});

describe("action calls", () => {
  it("stop posts the trimmed reason with the key", async () => {
    const { api, omegaJson } = make();
    await api.stop(ID, { reason: "  Paused  " }, { idempotencyKey: "k-1" });
    const [route, init] = lastCall(omegaJson);
    expect(route).toBe(`/workspace/deployments/${ID}/stop`);
    expect(init.method).toBe("POST");
    expect(init.json).toEqual({ reason: "Paused" });
    expect(headerOf(init, "Idempotency-Key")).toBe("k-1");
  });

  it("resume posts the trimmed reason with the key", async () => {
    const { api, omegaJson } = make();
    await api.resume(ID, { reason: "Back" }, { idempotencyKey: "k-2" });
    const [route, init] = lastCall(omegaJson);
    expect(route).toBe(`/workspace/deployments/${ID}/resume`);
    expect(init.method).toBe("POST");
    expect(init.json).toEqual({ reason: "Back" });
    expect(headerOf(init, "Idempotency-Key")).toBe("k-2");
  });

  it.each([
    ["empty", ""],
    ["blank", "   "],
    ["missing", undefined],
  ])("stop and resume omit a %s reason", async (_n, reason) => {
    const { api, omegaJson } = make();
    await api.stop(ID, { reason }, { idempotencyKey: "k" });
    expect(lastCall(omegaJson)[1].json).toEqual({});
    await api.resume(ID, { reason }, { idempotencyKey: "k" });
    expect(lastCall(omegaJson)[1].json).toEqual({});
  });

  it("stop and resume accept no input at all", async () => {
    const { api, omegaJson } = make();
    await api.stop(ID, undefined, { idempotencyKey: "k" });
    expect(lastCall(omegaJson)[1].json).toEqual({});
    await api.resume(ID, undefined, { idempotencyKey: "k" });
    expect(lastCall(omegaJson)[1].json).toEqual({});
  });

  it("restart posts expectedRevision only, with the key", async () => {
    const { api, omegaJson } = make();
    await api.restart(ID, { expectedRevision: 2 }, { idempotencyKey: "k-3" });
    const [route, init] = lastCall(omegaJson);
    expect(route).toBe(`/workspace/deployments/${ID}/restart`);
    expect(init.method).toBe("POST");
    expect(init.json).toEqual({ expectedRevision: 2 });
    expect(headerOf(init, "Idempotency-Key")).toBe("k-3");
  });

  // Redeploy's revisionId is the revision number (EE `revision`), not a string id.
  it("redeploy posts revisionId and expectedRevision, with the key", async () => {
    const { api, omegaJson } = make();
    await api.redeploy(
      ID,
      { revisionId: 2, expectedRevision: 2 },
      { idempotencyKey: "k-4" },
    );
    const [route, init] = lastCall(omegaJson);
    expect(route).toBe(`/workspace/deployments/${ID}/redeploy`);
    expect(init.method).toBe("POST");
    expect(init.json).toEqual({ revisionId: 2, expectedRevision: 2 });
    expect(headerOf(init, "Idempotency-Key")).toBe("k-4");
  });

  it.each(["rev_2", "2", 0, -1, 1.5, null, undefined])(
    "redeploy refuses %s as a revisionId before sending anything",
    (revisionId) => {
      const { api, omegaJson } = make();
      expect(() =>
        api.redeploy(
          ID,
          { revisionId, expectedRevision: 2 },
          { idempotencyKey: "k" },
        ),
      ).toThrow(TypeError);
      expect(omegaJson).not.toHaveBeenCalled();
    },
  );

  it.each([true, false])(
    "redeploy sends keepTraffic %s only when it is given",
    async (keepTraffic) => {
      const { api, omegaJson } = make();
      await api.redeploy(
        ID,
        { revisionId: 2, expectedRevision: 2, keepTraffic },
        { idempotencyKey: "k" },
      );
      expect(lastCall(omegaJson)[1].json).toEqual({
        revisionId: 2,
        expectedRevision: 2,
        keepTraffic,
      });
    },
  );

  it("redeploy never sends keepTraffic when it is not a boolean", async () => {
    const { api, omegaJson } = make();
    for (const keepTraffic of [undefined, null, "yes", 1]) {
      await api.redeploy(
        ID,
        { revisionId: 2, expectedRevision: 2, keepTraffic },
        { idempotencyKey: "k" },
      );
      expect(lastCall(omegaJson)[1].json).not.toHaveProperty("keepTraffic");
    }
  });

  it("no action body carries by, actor or owner", async () => {
    const { api, omegaJson } = make();
    const key = { idempotencyKey: "k" };
    await api.stop(ID, { reason: "r", by: "x", actor: "y", owner: "z" }, key);
    await api.resume(ID, { reason: "r", by: "x", actor: "y", owner: "z" }, key);
    await api.restart(ID, { expectedRevision: 2, by: "x", actor: "y" }, key);
    await api.redeploy(
      ID,
      { revisionId: 2, expectedRevision: 2, by: "x", owner: "z" },
      key,
    );
    expect(omegaJson).toHaveBeenCalledTimes(4);
    for (const [, init] of omegaJson.mock.calls) {
      for (const k of FORBIDDEN) expect(init.json).not.toHaveProperty(k);
    }
  });

  it("every action throws without an Idempotency-Key", () => {
    const { api, omegaJson } = make();
    expect(() => api.stop(ID, { reason: "r" }, {})).toThrow(TypeError);
    expect(() => api.resume(ID, { reason: "r" }, {})).toThrow(TypeError);
    expect(() => api.restart(ID, { expectedRevision: 2 }, {})).toThrow(
      TypeError,
    );
    expect(() =>
      api.redeploy(ID, { revisionId: 2, expectedRevision: 2 }, {}),
    ).toThrow(TypeError);
    expect(omegaJson).not.toHaveBeenCalled();
  });
});

describe("rollbackLive", () => {
  it("rolls back through the admitted revision route", async () => {
    const { api, omegaJson } = make();
    await api.rollbackLive(ID, "rev-4", "why");
    expect(lastCall(omegaJson)[0]).toBe(deploymentRoutes.rollback(ID, 4));
  });

  it("refuses a revision with no number and never calls the unadmitted POST {D}/rollback", async () => {
    const { api, omegaJson } = make();
    await expect(api.rollbackLive(ID, "latest", "why")).rejects.toThrow(
      /has no revision number/,
    );
    expect(omegaJson).not.toHaveBeenCalled();
    expect(
      omegaJson.mock.calls.some(
        ([url]) => url === deploymentRoutes.rollbackLive(ID),
      ),
    ).toBe(false);
  });
});
