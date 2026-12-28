import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import empties from "../empties.json";
import { createRouter } from "../router";
import { ROUTES } from "../routes";

const { answer } = createRouter(ROUTES, { empties });
const get = (path, params) => answer("get", path, params);
const post = (path, body) => answer("post", path, {}, body);
const IMAGES = "/simulate/api/harness-image-worlds";
const SECTIONS = ["tables", "tools", "personal_data", "relationships"];

describe("new environments", () => {
  beforeEach(() => vi.useFakeTimers({ toFake: ["Date"] }));
  afterEach(() => vi.useRealTimers());

  it("refuses a private image until it has a token", () => {
    const image_ref = "registry.example.com/private/desk:1";
    expect(post(`${IMAGES}/inspect/`, { image_ref })).toMatchObject({
      status: 409,
      data: { needs_registry_auth: true, failed_stage: "verify_access" },
    });
    expect(
      post(`${IMAGES}/inspect/`, {
        image_ref,
        registry_auth: { token: "sample" },
      }).status,
    ).toBe(201);
  });

  it("builds an image only once reviewed, then checks and publishes it", () => {
    const { data: world } = post(`${IMAGES}/inspect/`, {
      image_ref: "registry.example.com/desk:1",
    });
    expect(post(`${IMAGES}/${world.id}/build/`, {}).status).toBe(409);
    SECTIONS.forEach((section) =>
      post(`${IMAGES}/${world.id}/review/`, { section, approved: true }),
    );
    const before = get("/simulate/api/harness-releases/").data.results.length;
    expect(post(`${IMAGES}/${world.id}/build/`, {}).status).toBe(202);
    expect(get(`${IMAGES}/${world.id}/`).data.status).toBe("building");

    vi.setSystemTime(Date.now() + 10 * 60 * 1000);
    const built = get(`${IMAGES}/${world.id}/`).data;
    expect(built.status).toBe("published");
    expect(new Set(Object.values(built.checks))).toEqual(new Set(["passed"]));
    const releases = get("/simulate/api/harness-releases/").data.results;
    expect(releases).toHaveLength(before + 1);
    expect(releases[0].suites[0].scenario_count).toBe(built.scenario_count);
  });

  it("finds the agents in a repository and lists the one connected", () => {
    const { data } = post("/simulate/agents/scan/", {
      kind: "github",
      repository: "https://github.com/maple-lane/returns-desk",
    });
    const scan = () => get(`/simulate/agents/scan/${data.id}/`).data;
    expect(scan().status).toBe("running");
    vi.setSystemTime(Date.now() + 10 * 1000);
    expect(scan().agents).toHaveLength(2);

    const { data: agent } = post("/simulate/agents/connect/", {
      name: "Returns desk",
      source: { kind: "github", repository: "maple-lane/returns-desk" },
    });
    const page = get(`/simulate/agent-definitions/${agent.agent_id}/`);
    expect(page.status).toBe(200);
    expect(JSON.stringify(page.data)).toContain("Returns desk");
  });
});
