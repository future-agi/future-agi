import axios from "axios";
import { afterEach, describe, expect, it, vi } from "vitest";
import prototypePaths from "src/launch/__fixtures__/registry-prototype-paths-705.json";
import { SURFACE_BY_ID } from "src/launch/launchSurfaces";

const claims = vi.hoisted(() => ({ paths: [] }));
vi.mock("src/launch/madeReal", async (importOriginal) => ({
  ...(await importOriginal()),
  madeRealPathTemplates: () => new Set(claims.paths),
}));
// Exercise the guarded launch profile without changing the shipped all-on switch.
vi.mock("src/launch/launchSwitch", async (importOriginal) => ({
  ...(await importOriginal()),
  SHOW_UNRELEASED_PARTS: false,
}));

// Independent inventory: publication must not silently release any of these doors.
const ROUTES = [
  [
    "result reviews",
    "datasetRuns.resultReviews",
    "/model-hub/datasets/{dataset_id}/result-reviews/",
    "COLLAB",
    "dataset.collab.reviews",
  ],
  [
    "iterate runs",
    "r2.iterate",
    "/model-hub/experiments/v2/{experiment_id}/runs/",
    "RES",
    "exp.results.iterateDock",
  ],
  [
    "code sessions",
    "r2.codeSession",
    "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/session/",
    "RES",
    "exp.results.iterateDock",
  ],
  [
    "imports",
    "r2.imports",
    "/model-hub/datasets/imports/",
    "IN",
    "dataset.imports.sources",
  ],
  [
    "import jobs",
    "r2.importJob",
    "/model-hub/datasets/imports/jobs/{job_id}/",
    "IN",
    "dataset.imports.sources",
  ],
  [
    "import sources",
    "r2.importSources",
    "/model-hub/datasets/{dataset_id}/sources/",
    "IN",
    "dataset.imports.sources",
  ],
  [
    "import source",
    "r2.importSource",
    "/model-hub/datasets/{dataset_id}/sources/{source_id}/",
    "IN",
    "dataset.imports.sources",
  ],
  [
    "source refresh",
    "r2.importSourceRefresh",
    "/model-hub/datasets/{dataset_id}/sources/{source_id}/refresh/",
    "IN",
    "dataset.imports.sources",
  ],
  [
    "connect machines",
    "r4.connectMachines",
    "/model-hub/r4/connect/machines/",
    "SRC",
    "runners.connect",
  ],
  [
    "run activity",
    "r4.runActivity",
    "/model-hub/r4/runs/{run_id}/activity/",
    "SRC",
    "runners.connect",
  ],
  [
    "run control",
    "r4.runControl",
    "/model-hub/r4/runs/{run_id}/control/",
    "SRC",
    "runners.connect",
  ],
  [
    "corrections",
    "w4.corrections",
    "/model-hub/datasets/{dataset_id}/corrections/",
    "COLLAB",
    "dataset.collab.corrections",
  ],
  [
    "correction",
    "w4.correction",
    "/model-hub/datasets/{dataset_id}/corrections/{correction_id}/",
    "COLLAB",
    "dataset.collab.corrections",
  ],
  [
    "review invites",
    "w4.invites",
    "/model-hub/annotation-queues/{queue_id}/invites/",
    "COLLAB",
    "dataset.collab.sendToQa",
  ],
  [
    "review invite",
    "w4.invite",
    "/model-hub/annotation-queues/{queue_id}/invites/{invite_id}/",
    "COLLAB",
    "dataset.collab.sendToQa",
  ],
  [
    "review links",
    "w4.reviewLink",
    "/model-hub/review-links/{token}/",
    "COLLAB",
    "dataset.collab.reviews",
  ],
  [
    "review link items",
    "w4.reviewLinkItem",
    "/model-hub/review-links/{token}/items/{item_id}/",
    "COLLAB",
    "dataset.collab.reviews",
  ],
].map(([name, endpoint, template, group, owner]) => {
  const params = Object.fromEntries(
    [...template.matchAll(/\{([^}]+)\}/g)].map(([, key]) => [
      key,
      `${key}/one ?#`,
    ]),
  );
  const url = template.replace(/\{([^}]+)\}/g, (_, key) =>
    encodeURIComponent(params[key]),
  );
  return { name, endpoint, template, group, owner, params, url };
});

let resetLaunch;
let previousLog;

async function launchFixture(paths = [], owners = []) {
  claims.paths = paths;
  vi.resetModules();
  const launch = await import("src/launch/launchSwitch");
  resetLaunch = launch.setLaunchOverrideForTest;
  resetLaunch({ launch: true, madeReal: owners, showUnreleased: false });
  previousLog = window.__dsxLaunchAbsent;
  window.__dsxLaunchAbsent = [];
  const guard = await import("src/launch/absentPathGuard");
  const { routeOffered } = await import(
    "src/sections/common/Collab/routeOffer"
  );
  const adapter = vi.fn(async (config) => ({
    data: {},
    status: 200,
    statusText: "OK",
    headers: {},
    config,
  }));
  const client = axios.create({ baseURL: "https://api.example.test", adapter });
  expect(guard.installAbsentPathGuard(client)).toBe(true);
  return { guard, routeOffered, launch, client, adapter };
}

afterEach(() => {
  resetLaunch?.(null);
  resetLaunch = undefined;
  claims.paths = [];
  if (previousLog === undefined) delete window.__dsxLaunchAbsent;
  else window.__dsxLaunchAbsent = previousLog;
  previousLog = undefined;
  vi.restoreAllMocks();
  vi.resetModules();
});

describe("contracted row route builders", () => {
  it.each(ROUTES)(
    "$name uses its static contracted template",
    async ({ endpoint, template, params, url }) => {
      const surface = await import("../api-surface");
      const contracted = vi.spyOn(surface, "apiPath");
      const uncontracted = vi.spyOn(surface, "uncontractedApiPath");
      const { endpoints } = await import("src/utils/axios");
      const [section, key] = endpoint.split(".");
      const builder = endpoints.develop[section][key];
      if (typeof builder === "function") {
        contracted.mockClear();
        uncontracted.mockClear();
        expect(builder(...Object.values(params))).toBe(url);
        expect(contracted).toHaveBeenCalledExactlyOnceWith(template, params);
        expect(uncontracted).not.toHaveBeenCalled();
        Object.keys(params).forEach((param, index) => {
          for (const missing of [undefined, null, ""]) {
            const args = Object.values(params).map((value, i) =>
              i === index ? missing : value,
            );
            expect(() => builder(...args)).toThrow(
              `Missing API path param "${param}" for ${template}`,
            );
          }
        });
      } else {
        expect(builder).toBe(url);
        expect(contracted).toHaveBeenCalledWith(template);
        expect(
          uncontracted.mock.calls.some(([path]) => path === template),
        ).toBe(false);
      }
      expect(surface.isContractedApiPath(template)).toBe(true);
      expect(surface.isApiContractExceptionPath(template)).toBe(false);
    },
  );
});

describe("contracted row route launch admission", () => {
  it.each(ROUTES)(
    "$name retains its registered owner and refusal after exception retirement",
    async ({ template, group, owner }) => {
      const { absentTemplates } = await import("src/launch/absentPathGuard");
      expect(prototypePaths.owners[template]).toEqual([owner]);
      expect(SURFACE_BY_ID[owner].madeRealBy).toBe(group);
      expect(absentTemplates({}, new Set())).toContain(template);
      expect(absentTemplates({}, new Set([template]))).not.toContain(template);
    },
  );

  it.each(ROUTES)(
    "$name is refused before transport without a path claim, whatever its owner surface shows",
    async ({ template, owner, url }) => {
      const { guard, routeOffered, launch, client, adapter } =
        await launchFixture();
      // A surface that ships shown stays shown without a claim; one that
      // ships hidden needs its claim. The route is refused either way.
      expect(launch.isSurfaceShown(owner)).toBe(
        SURFACE_BY_ID[owner].ships === "shown",
      );
      expect(routeOffered(template)).toBe(false);
      for (const requestUrl of [
        url,
        `${url.slice(0, -1)}?page=1`,
        `https://api.example.test${url}?page=1`,
      ]) {
        expect(guard.absentTemplateOf(requestUrl)).toBe(template);
        await expect(client.get(requestUrl)).rejects.toMatchObject({
          code: "ERR_LAUNCH_ABSENT",
          launchAbsent: template,
        });
      }
      expect(adapter).not.toHaveBeenCalled();
      expect(
        window.__dsxLaunchAbsent.map(({ template: path }) => path),
      ).toEqual([template, template, template]);
      // A surface override alone must not release its unclaimed API paths.
      resetLaunch({ launch: true, madeReal: [owner], showUnreleased: false });
      expect(routeOffered(template)).toBe(false);
      resetLaunch({ launch: false, madeReal: [] });
      expect(routeOffered(template)).toBe(true);
    },
  );

  it.each(ROUTES)(
    "$name is offered with its owner and explicit path claim",
    async ({ template, owner, url }) => {
      const { guard, routeOffered, launch, client, adapter } =
        await launchFixture([template], [owner]);
      expect(launch.isSurfaceShown(owner)).toBe(true);
      expect(routeOffered(template)).toBe(true);
      expect(guard.absentTemplateOf(url)).toBeNull();
      await expect(client.get(url)).resolves.toMatchObject({ status: 200 });
      expect(adapter).toHaveBeenCalledTimes(1);
      expect(window.__dsxLaunchAbsent).toEqual([]);
      // Claiming one path never releases a sibling, even under the same surface.
      for (const sibling of ROUTES.filter(
        (route) => route.template !== template,
      )) {
        expect(routeOffered(sibling.template)).toBe(false);
        expect(guard.absentTemplateOf(sibling.url)).toBe(sibling.template);
      }
    },
  );
});
