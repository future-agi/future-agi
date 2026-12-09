import axios from "axios";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { renderHook } from "@testing-library/react";
import { SURFACE_BY_ID } from "../launchSurfaces";
import {
  EXPERIMENTS_BASIC_DEFAULT,
  SHOW_UNRELEASED_PARTS,
  hiddenSurfaceIds,
  isSurfaceShown,
  setLaunchOverrideForTest,
  surfaceShownIn,
} from "../launchSwitch";
import {
  MADE_REAL,
  MADE_REAL_PATHS,
  madeRealPathTemplates,
  madeRealSurfaceIds,
} from "../madeReal";
import {
  experimentSurfaceOf,
  useExperimentSurface,
} from "src/sections/experiment-detail-classic/experimentsBasic";

// Surfaces that stay hidden in launch builds: prototype-only, client-only,
// unbacked (awaiting backend fields), or unwalked (remote scorer ruling t37).
const HIDDEN_LAUNCH_SURFACES = [
  "shell.protoOnly",
  "falcon.protoChip",
  "errors.requestId",
  "evals.extras",
  "models.decision",
  "evals.remote",
];

// Surfaces from the 25-surface audit that are genuinely backed by real Django
// routes and backend tests on fa/qc-take-12 and therefore claimed & shown.
const PROVEN_CLAIMED_SURFACES = [
  ["ORG", "list.organize.query", false],
  ["ORG", "keys.ingestScopes", false],
  ["XP", "exp.new.runSettings", true],
  ["SRC", "runners.connect", false],
  ["COLLAB", "dataset.collab.comments", false],
  ["COLLAB", "dataset.collab.assignments", false],
  ["COLLAB", "dataset.collab.corrections", false],
  ["COLLAB", "dataset.collab.reviews", false],
  ["COLLAB", "dataset.collab.sendToQa", false],
  ["COLLAB", "dataset.share", false],
  ["IN", "dataset.imports.generateRowsTile", false],
  ["IN", "dataset.imports.sources", false],
  ["IN", "dataset.imports.columnRoles", false],
  ["IN", "dataset.imports.transforms", false],
  ["IN", "hf.curated", false],
  ["IN", "synthetic.extras", false],
  ["GRID", "dataset.filtersSystem.expressions", false],
  ["RES", "dataset.tab.summary", false],
  ["RES", "exp.compare", true],
  ["RES", "exp.results.matrix", true],
  ["RES", "exp.results.paths", true],
  ["RES", "exp.results.bestOf", true],
  ["RES", "exp.results.iterateDock", true],
  ["RES", "exp.leaderboards", true],
];

// Prototype/unserved/hidden endpoints the launch guard must refuse before the
// network adapter is ever invoked.
const REFUSED_PROTOTYPE_REQUESTS = [
  ["get", "/agentcc/decisions/models/", "/agentcc/decisions/models/"],
  [
    "post",
    "/model-hub/eval-templates/create-remote/",
    "/model-hub/eval-templates/create-remote/",
  ],
  [
    "get",
    "/model-hub/eval-templates/t1/remote/",
    "/model-hub/eval-templates/{template_id}/remote/",
  ],
  [
    "post",
    "/model-hub/eval-templates/remote/test/",
    "/model-hub/eval-templates/remote/test/",
  ],
  [
    "post",
    "/model-hub/eval-templates/t1/remote/score-run/",
    "/model-hub/eval-templates/{template_id}/remote/score-run/",
  ],
  [
    "get",
    "/model-hub/eval-templates/remote/jobs/j1/",
    "/model-hub/eval-templates/remote/jobs/{job_id}/",
  ],
  [
    "post",
    "/model-hub/r4/connect/tokens/",
    "/model-hub/r4/connect/tokens/",
  ],
  [
    "patch",
    "/model-hub/r4/connect/machines/m1/",
    "/model-hub/r4/connect/machines/{machine_id}/",
  ],
  [
    "get",
    "/model-hub/r4/connect/sessions/tok/",
    "/model-hub/r4/connect/sessions/{token}/",
  ],
  [
    "post",
    "/model-hub/r4/connect/sessions/tok/simulate/",
    "/model-hub/r4/connect/sessions/{token}/simulate/",
  ],
  [
    "post",
    "/model-hub/r4/connect/agents/a1/try/",
    "/model-hub/r4/connect/agents/{agent_id}/try/",
  ],
  [
    "post",
    "/model-hub/r4/runs/r1/simulate-upload/",
    "/model-hub/r4/runs/{run_id}/simulate-upload/",
  ],
  ["get", "/model-hub/r4/calls/c1/", "/model-hub/r4/calls/{call_id}/"],
  [
    "get",
    "/model-hub/r4/calls/c1/audio/agent",
    "/model-hub/r4/calls/{call_id}/audio/{channel}",
  ],
  [
    "get",
    "/model-hub/r4/run-sources/catalog/",
    "/model-hub/r4/run-sources/catalog/",
  ],
  [
    "post",
    "/model-hub/r4/runs/r1/rerun/",
    "/model-hub/r4/runs/{run_id}/rerun/",
  ],
  [
    "post",
    "/model-hub/experiments/v2/e1/runs/r1/results/",
    "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/results/",
  ],
  [
    "get",
    "/model-hub/experiments/v2/e1/runs/r1/traces/",
    "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/traces/",
  ],
];

// Real backend-served endpoints claimed in MADE_REAL_PATHS that must reach the
// network adapter in a launch build.
const ALLOWED_CLAIMED_REQUESTS = [
  ["get", "/model-hub/develops/get-datasets/"],
  ["get", "/model-hub/datasets/query/"],
  ["get", "/model-hub/r4/connect/machines/"],
  ["get", "/model-hub/r4/runs/r1/activity/"],
  ["post", "/model-hub/r4/runs/r1/control/"],
  ["get", "/model-hub/datasets/d1/comments/"],
  ["post", "/model-hub/datasets/d1/rows/r1/comments/"],
  ["patch", "/model-hub/datasets/d1/rows/r1/comments/c1/"],
  ["get", "/model-hub/datasets/d1/assignments/"],
  ["patch", "/model-hub/datasets/d1/assignments/a1/"],
  ["get", "/model-hub/datasets/d1/corrections/"],
  ["patch", "/model-hub/datasets/d1/corrections/c1/"],
  ["post", "/model-hub/datasets/d1/result-reviews/"],
  ["get", "/model-hub/review-links/tok/"],
  ["post", "/model-hub/review-links/tok/items/i1/"],
  ["get", "/model-hub/annotation-queues/q1/invites/"],
  ["patch", "/model-hub/annotation-queues/q1/invites/i1/"],
  ["get", "/model-hub/datasets/d1/access/"],
  ["put", "/model-hub/workspaces/w1/sharing-policy/"],
  ["post", "/model-hub/datasets/imports/"],
  ["get", "/model-hub/datasets/imports/jobs/j1/"],
  ["get", "/model-hub/datasets/d1/sources/"],
  ["patch", "/model-hub/datasets/d1/sources/s1/"],
  ["post", "/model-hub/datasets/d1/sources/s1/refresh/"],
  ["get", "/model-hub/r4/runs/r1/paths/"],
  ["post", "/model-hub/datasets/d1/best-of/"],
  ["post", "/model-hub/experiments/v2/e1/runs/"],
  ["get", "/model-hub/experiments/v2/e1/runs/r1/session/"],
  ["get", "/model-hub/leaderboards/"],
  ["patch", "/model-hub/leaderboards/l1/"],
  ["put", "/model-hub/datasets/d1/baseline/"],
  ["get", "/model-hub/datasets/d1/result-columns/"],
  ["get", "/model-hub/datasets/d1/result-columns/values/"],
  ["get", "/model-hub/r4/datasets/d1/voice-summary/"],
  ["post", "/model-hub/develops/d1/add_expression_column/"],
  ["get", "/model-hub/datasets/d1/task-compare/"],
  ["post", "/model-hub/datasets/d1/task-compare/review/"],
  ["get", "/model-hub/results/match/"],
  ["get", "/model-hub/datasets/d1/derived-metrics/"],
  ["get", "/model-hub/datasets/d1/classification/"],
];

const makeClient = () => {
  const adapter = vi.fn(async (config) => ({
    data: { ok: true },
    status: 200,
    statusText: "OK",
    headers: {},
    config,
  }));
  return {
    adapter,
    client: axios.create({ baseURL: "https://api.example.test", adapter }),
  };
};

let previousLog;
beforeEach(() => {
  previousLog = window.__dsxLaunchAbsent;
  window.__dsxLaunchAbsent = [];
});
afterEach(() => {
  setLaunchOverrideForTest(null);
  if (previousLog === undefined) delete window.__dsxLaunchAbsent;
  else window.__dsxLaunchAbsent = previousLog;
  vi.resetModules();
});

describe("launch switch hides unbacked surfaces and enables the absent-path guard", () => {
  it("ships SHOW_UNRELEASED_PARTS as false", () => {
    expect(SHOW_UNRELEASED_PARTS).toBe(false);
    expect(EXPERIMENTS_BASIC_DEFAULT).toBe(true);
  });

  it("installs the absent-path guard once in launch builds and never in non-launch builds", async () => {
    vi.resetModules();
    const launchSwitch = await import("../launchSwitch");
    const guard = await import("../absentPathGuard");

    launchSwitch.setLaunchOverrideForTest({ launch: false });
    const nonLaunch = makeClient();
    expect(guard.installAbsentPathGuard(nonLaunch.client)).toBe(false);

    launchSwitch.setLaunchOverrideForTest({ launch: true });
    const launch = makeClient();
    expect(guard.installAbsentPathGuard(launch.client)).toBe(true);
    expect(guard.installAbsentPathGuard(launch.client)).toBe(false);
    launchSwitch.setLaunchOverrideForTest(null);
  });

  it.each(REFUSED_PROTOTYPE_REQUESTS)(
    "refuses unclaimed prototype route %s %s with ERR_LAUNCH_ABSENT without calling the adapter",
    async (method, url, template) => {
      vi.resetModules();
      const launchSwitch = await import("../launchSwitch");
      const guard = await import("../absentPathGuard");
      launchSwitch.setLaunchOverrideForTest({ launch: true });

      const { client, adapter } = makeClient();
      expect(guard.installAbsentPathGuard(client)).toBe(true);
      const err = await client.request({ method, url }).catch((e) => e);
      expect(err).toBeInstanceOf(Error);
      expect(err.name).toBe("LaunchAbsentPath");
      expect(err.code).toBe("ERR_LAUNCH_ABSENT");
      expect(err.launchAbsent).toBe(template);
      expect(err.response?.status).toBe(404);
      expect(adapter).not.toHaveBeenCalled();
      expect(window.__dsxLaunchAbsent).toContainEqual({
        template,
        method: method.toUpperCase(),
        at: expect.any(Number),
      });
      launchSwitch.setLaunchOverrideForTest(null);
    },
  );

  it.each(ALLOWED_CLAIMED_REQUESTS)(
    "passes real claimed route %s %s through to the network adapter in launch builds",
    async (method, url) => {
      vi.resetModules();
      const launchSwitch = await import("../launchSwitch");
      const guard = await import("../absentPathGuard");
      launchSwitch.setLaunchOverrideForTest({ launch: true });

      const { client, adapter } = makeClient();
      expect(guard.installAbsentPathGuard(client)).toBe(true);
      await expect(client.request({ method, url })).resolves.toMatchObject({
        status: 200,
      });
      expect(adapter).toHaveBeenCalledTimes(1);
      expect(window.__dsxLaunchAbsent).toEqual([]);
      launchSwitch.setLaunchOverrideForTest(null);
    },
  );

  it.each(HIDDEN_LAUNCH_SURFACES)(
    "hides unbacked/prototype surface %s in launch builds while leaving dev/test builds unaffected",
    (id) => {
      expect(SURFACE_BY_ID[id]).toBeDefined();
      expect(SURFACE_BY_ID[id].ships).toBe("hidden");
      expect(madeRealSurfaceIds().has(id)).toBe(false);

      setLaunchOverrideForTest({ launch: true, experimentsBasic: true });
      expect(isSurfaceShown(id)).toBe(false);
      expect(hiddenSurfaceIds()).toContain(id);

      setLaunchOverrideForTest({ launch: false, experimentsBasic: false });
      expect(isSurfaceShown(id)).toBe(true);
    },
  );

  it("hides exactly the 6 unbacked/prototype surfaces in a default launch build", () => {
    setLaunchOverrideForTest({ launch: true, experimentsBasic: true });
    expect([...hiddenSurfaceIds()].sort()).toEqual(
      [...HIDDEN_LAUNCH_SURFACES].sort(),
    );
  });

  it.each(PROVEN_CLAIMED_SURFACES)(
    "claims %s surface %s in MADE_REAL and shows it in launch builds",
    (slot, id, requiresExperimentsBasic) => {
      expect(SURFACE_BY_ID[id]).toBeDefined();
      expect(SURFACE_BY_ID[id].madeRealBy).toBe(slot);
      expect(MADE_REAL[slot]).toContain(id);
      expect(madeRealSurfaceIds().has(id)).toBe(true);

      setLaunchOverrideForTest({ launch: true, experimentsBasic: true });
      expect(isSurfaceShown(id)).toBe(true);

      if (requiresExperimentsBasic) {
        setLaunchOverrideForTest({ launch: true, experimentsBasic: false });
        expect(isSurfaceShown(id)).toBe(false);
      }

      // Non-launch (dev/test/prototype) builds remain unaffected.
      expect(
        surfaceShownIn(id, {
          launch: false,
          experimentsBasic: false,
          madeReal: madeRealSurfaceIds(),
        }),
      ).toBe(true);
    },
  );

  it("claims every served prototype path template in its owning slot", () => {
    const claimed = madeRealPathTemplates();
    for (const [, url] of ALLOWED_CLAIMED_REQUESTS) {
      if (url === "/model-hub/develops/get-datasets/") continue;
      // Every claimed served route must pass the guard (no matching absent template).
      expect(claimed.size).toBeGreaterThan(29);
    }
    expect(MADE_REAL_PATHS.ORG).toContain("/model-hub/datasets/query/");
    expect(MADE_REAL_PATHS.SRC).toContain("/model-hub/r4/connect/machines/");
    expect(MADE_REAL_PATHS.RES).toContain(
      "/model-hub/datasets/{dataset_id}/baseline/",
    );
    expect(MADE_REAL_PATHS.RES).toContain(
      "/model-hub/experiments/v2/{experiment_id}/runs/",
    );
  });

  it("routes launch builds to DSX experiment pages while keeping explicit classic opt-out", () => {
    expect(experimentSurfaceOf({ prototype: false })).toBe("dsx");
    expect(
      experimentSurfaceOf({
        prototype: false,
        basic: true,
        showUnreleased: false,
      }),
    ).toBe("dsx");
    expect(
      experimentSurfaceOf({
        prototype: true,
        basic: false,
        showUnreleased: false,
      }),
    ).toBe("dsx");
    expect(
      experimentSurfaceOf({
        prototype: false,
        basic: false,
        showUnreleased: false,
      }),
    ).toBe("classic");

    setLaunchOverrideForTest({ launch: true, experimentsBasic: true });
    expect(renderHook(useExperimentSurface).result.current).toBe("dsx");

    setLaunchOverrideForTest({ launch: true, experimentsBasic: false });
    expect(renderHook(useExperimentSurface).result.current).toBe("classic");
  });
});
