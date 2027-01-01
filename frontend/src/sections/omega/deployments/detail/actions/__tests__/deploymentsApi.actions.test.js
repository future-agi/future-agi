import { describe, expect, it, vi } from "vitest";

import { deploymentRequest } from "../../../../code/deploymentRequests";
import { toCurl } from "../../../../code/curl";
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

describe("keyed rollback and scaling API contracts", () => {
  it("removes dead unkeyed redeployLive and rollbackLive methods and route", () => {
    const { api } = make();
    expect(api.redeployLive).toBeUndefined();
    expect(api.rollbackLive).toBeUndefined();
    expect(deploymentRoutes.rollbackLive).toBeUndefined();
  });

  it("rollback posts expectedRevision and trimmed optional reason to revisions/{n}/rollback with Idempotency-Key", async () => {
    const { api, omegaJson } = make();
    await api.rollback(
      ID,
      1,
      { expectedRevision: 2, reason: "  Revert bad rollout  " },
      { idempotencyKey: "k-rb-1" },
    );
    const [route, init] = lastCall(omegaJson);
    expect(route).toBe(`/workspace/deployments/${ID}/revisions/1/rollback`);
    expect(init.method).toBe("POST");
    expect(init.json).toEqual({
      expectedRevision: 2,
      reason: "Revert bad rollout",
    });
    expect(headerOf(init, "Idempotency-Key")).toBe("k-rb-1");

    await api.rollback(
      ID,
      1,
      { expectedRevision: 2, reason: "   " },
      { idempotencyKey: "k-rb-2" },
    );
    expect(lastCall(omegaJson)[1].json).toEqual({ expectedRevision: 2 });
  });

  it("rollback throws without an Idempotency-Key or positive integer revision", () => {
    const { api, omegaJson } = make();
    expect(() =>
      api.rollback(ID, 1, { expectedRevision: 2 }, {}),
    ).toThrow(TypeError);
    expect(() =>
      api.rollback(ID, "rev_1", { expectedRevision: 2 }, { idempotencyKey: "k" }),
    ).toThrow(TypeError);
    expect(omegaJson).not.toHaveBeenCalled();
  });

  it("updateScaling sends strictly {min, max, expectedGeneration} with PUT and Idempotency-Key", async () => {
    const { api, omegaJson } = make();
    await api.updateScaling(
      ID,
      {
        min: 1,
        max: 8,
        expectedGeneration: 3,
        concurrencyPerReplica: 10,
        idleScaleToZeroSeconds: 300,
        minReplicas: 99,
        by: "spoof",
      },
      { idempotencyKey: "k-scale-1" },
    );
    const [route, init] = lastCall(omegaJson);
    expect(route).toBe(`/workspace/deployments/${ID}/scaling`);
    expect(init.method).toBe("PUT");
    expect(init.json).toEqual({ min: 1, max: 8, expectedGeneration: 3 });
    expect(Object.keys(init.json).sort()).toEqual([
      "expectedGeneration",
      "max",
      "min",
    ]);
    expect(headerOf(init, "Idempotency-Key")).toBe("k-scale-1");
  });

  it("updateScaling refuses missing Idempotency-Key, invalid bounds, or missing expectedGeneration", () => {
    const { api, omegaJson } = make();
    expect(() =>
      api.updateScaling(ID, { min: 1, max: 4, expectedGeneration: 0 }, {}),
    ).toThrow(TypeError);
    expect(() =>
      api.updateScaling(ID, { min: 1, max: 4, expectedGeneration: 0 }),
    ).toThrow(TypeError);
    expect(() =>
      api.updateScaling(
        ID,
        { min: 5, max: 2, expectedGeneration: 1 },
        { idempotencyKey: "k" },
      ),
    ).toThrow(TypeError);
    expect(() =>
      api.updateScaling(ID, { min: 0, max: 5 }, { idempotencyKey: "k" }),
    ).toThrow(TypeError);
    expect(() =>
      api.updateScaling(
        ID,
        { min: 0, max: 5, expectedGeneration: -1 },
        { idempotencyKey: "k" },
      ),
    ).toThrow(TypeError);
    expect(omegaJson).not.toHaveBeenCalled();
  });

  it("code/deploymentRequests updateScaling emits PUT /scaling with strict {min, max, expectedGeneration} and idempotent flag", () => {
    const req = deploymentRequest.updateScaling(ID, {
      min: 1,
      max: 6,
      expectedGeneration: 2,
      concurrencyPerReplica: 10,
    });
    expect(req.method).toBe("PUT");
    expect(req.path).toBe(`/workspace/deployments/${ID}/scaling`);
    expect(req.json).toEqual({ min: 1, max: 6, expectedGeneration: 2 });
    expect(req.idempotent).toBe("scaling");
    const cmd = toCurl(req, {
      baseUrl: "https://api.example.com/omega",
      idempotencyKey: "fa-dep-scaling-test",
    });
    expect(cmd).toContain("-X PUT");
    expect(cmd).toContain("Idempotency-Key: fa-dep-scaling-test");
  });

  it("updateTracing sends PUT /observe with Idempotency-Key and accepts an explicit key", async () => {
    expect(deploymentRoutes.observe(ID)).toBe(
      `/workspace/deployments/${ID}/observe`,
    );
    expect(() => deploymentRoutes.observe("../x")).toThrow(TypeError);

    const { api, omegaJson } = make();
    const payload = {
      enabled: true,
      captureContent: false,
      expectedRevision: 3,
    };
    // The server refuses any other field, so none is passed on.
    await api.updateTracing(ID, { ...payload, sampleRate: 0.1 });
    const [route, init] = lastCall(omegaJson);
    expect(route).toBe(`/workspace/deployments/${ID}/observe`);
    expect(init.method).toBe("PUT");
    expect(init.json).toEqual(payload);
    expect(headerOf(init, "Idempotency-Key")).toMatch(/^fa-dep-observe-/);

    await api.updateTracing(ID, payload, { idempotencyKey: "k-observe-1" });
    expect(headerOf(lastCall(omegaJson)[1], "Idempotency-Key")).toBe(
      "k-observe-1",
    );
  });
});
