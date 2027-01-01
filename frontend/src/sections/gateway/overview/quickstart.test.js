import { describe, expect, it } from "vitest";
import {
  configuredRouteCandidates,
  discoverySnippets,
  hasUnhealthyProvider,
  quickstartChoice,
  quickstartModel,
  quickstartSnippets,
} from "./quickstart";

const URL = "https://gateway.example.test/v1";
const provider = (overrides = {}) => ({
  id: "own-provider", pushed: true, status: "healthy", request_count: 0,
  models: ["team/model"], ...overrides,
});
// One entry as the providers API returns it: every field it sends, and no
// `pushed`.
const apiProvider = (overrides = {}) => ({
  id: "openai",
  name: "openai",
  status: "healthy",
  healthy: true,
  circuit_state: "n/a",
  display_name: "OpenAI",
  base_url: "https://api.openai.com",
  api_format: "openai",
  models: ["gpt-4o", "gpt-4o-mini"],
  request_count: 0,
  avg_latency: 0,
  error_rate: 0,
  ...overrides,
});

describe("configured quickstart routes", () => {
  it("offers every model of a provider the API returns without a pushed field", () => {
    expect(
      configuredRouteCandidates([apiProvider()]).map((route) => route.id),
    ).toEqual(["openai/gpt-4o", "openai/gpt-4o-mini"]);
    expect(quickstartModel([apiProvider({ request_count: 20 })])).toBe(
      "openai/gpt-4o",
    );
  });

  it.each([
    { pushed: false },
    { models: [] },
    { healthy: false, status: "unhealthy" },
  ])("still leaves out an API provider that is not usable: %j", (overrides) => {
    expect(configuredRouteCandidates([apiProvider(overrides)])).toEqual([]);
  });

  it.each([0, 1, 4])("offers exact qualified IDs at %s requests without claiming health or Chat support", (count) => {
    const candidates = configuredRouteCandidates([provider({ request_count: count })]);
    expect(candidates).toHaveLength(1);
    expect(candidates[0]).toMatchObject({
      id: "own-provider/team/model", provider: "own-provider", model: "team/model",
      health: "too_few", healthLabel: "Too few requests", compatibility: "unverified",
    });
    for (const snippet of quickstartSnippets(URL, candidates[0].id)) {
      expect(snippet.code).toContain('"own-provider/team/model"');
      expect(snippet.code).toContain("AGENTCC_API_KEY");
      expect(snippet.code).not.toContain("YOUR_MODEL");
    }
  });

  it("prefers measured health and excludes only unpushed and explicitly unhealthy routes", () => {
    const providers = [
      provider(), provider({ id: "not-pushed", pushed: false }),
      provider({ id: "unknown-push", pushed: undefined }),
      provider({ id: "unhealthy", status: "unhealthy" }),
      provider({ id: "false-health", healthy: false }),
      provider({ id: "measured", request_count: 6 }),
    ];
    expect(configuredRouteCandidates(providers).map((route) => route.id)).toEqual([
      "measured/team/model", "own-provider/team/model", "unknown-push/team/model",
    ]);
    expect(quickstartChoice(providers)).toMatchObject({ provider: "measured", model: "team/model" });
    expect(quickstartModel(providers)).toBe("measured/team/model");
  });

  it("still offers a degraded provider, after every other route", () => {
    const candidates = configuredRouteCandidates([
      provider({ id: "degraded", status: "degraded", request_count: 20 }),
      provider({ id: "quiet" }),
      provider({ id: "measured", request_count: 6 }),
    ]);
    expect(candidates.map((route) => route.id)).toEqual([
      "measured/team/model", "quiet/team/model", "degraded/team/model",
    ]);
    expect(candidates[2]).toMatchObject({
      health: "degraded",
      healthLabel: "Degraded",
      readinessLabel: "Configured; some recent requests to this provider failed",
    });
  });

  it("knows a failing provider from one the gateway does not have", () => {
    expect(hasUnhealthyProvider([provider({ status: "unhealthy" })])).toBe(true);
    expect(hasUnhealthyProvider([provider({ pushed: false, status: "unhealthy" })])).toBe(false);
    expect(hasUnhealthyProvider([provider({ status: "degraded" })])).toBe(false);
    expect(hasUnhealthyProvider(undefined)).toBe(false);
  });

  it("keeps colliding model names distinct and never fabricates metadata from a name", () => {
    const candidates = configuredRouteCandidates([
      provider({ id: "first", models: ["shared", "looks-like-chat", "shared"] }),
      provider({ id: "second", models: ["shared"] }),
    ]);
    expect(candidates.map((route) => route.id)).toEqual([
      "first/shared", "first/looks-like-chat", "second/shared",
    ]);
    expect(candidates.every((route) => route.compatibility === "unverified")).toBe(true);
  });

  it("handles represented types without passing model objects to the route helper", () => {
    const candidates = configuredRouteCandidates([provider({ models: [
      { id: "embed", type: "embedding" }, { id: "talk", type: "chat" },
      { name: "untyped" }, null, {}, "",
    ] })]);
    expect(candidates.map((route) => route.id)).toEqual(["own-provider/talk", "own-provider/untyped"]);
    expect(candidates[0].compatibility).toBe("reported-chat");
    expect(candidates[1].compatibility).toBe("unverified");
  });

  it.each([
    { providers: undefined }, { providers: [] }, { providers: [null] },
    { providers: [provider({ pushed: false })] },
    { providers: [provider({ models: [] })] },
  ])(
    "has no ready-looking model placeholder without a usable route: %j", ({ providers }) => {
      expect(configuredRouteCandidates(providers)).toEqual([]);
      expect(quickstartChoice(providers)).toBeNull();
      expect(quickstartModel(providers)).toBeNull();
    },
  );

  it("escapes an apostrophe in the cURL request body", () => {
    const model = "own-provider/team's-model";
    const curl = quickstartSnippets(URL, model)[0].code;
    expect(curl).toContain("team'\\''s-model");
    expect(quickstartSnippets(URL, model)[1].code).toContain(JSON.stringify(model));
  });

  it("provides drop-in snippets for Anthropic, Vercel AI SDK, and Omega SDK", () => {
    const snippets = quickstartSnippets(URL, "anthropic/claude-sonnet-4-5");
    const byKey = Object.fromEntries(snippets.map((s) => [s.key, s]));
    expect(Object.keys(byKey)).toEqual([
      "curl",
      "python",
      "typescript",
      "anthropic",
      "vercel",
      "omega",
    ]);
    expect(byKey.anthropic.code).toContain('"@anthropic-ai/sdk"');
    expect(byKey.anthropic.code).toContain('baseURL: "https://gateway.example.test"');
    expect(byKey.anthropic.code).not.toContain("/v1/v1");
    expect(byKey.vercel.code).toContain('"@ai-sdk/openai"');
    expect(byKey.vercel.code).toContain("createOpenAI");
    expect(byKey.vercel.code).toContain(`baseURL: "${URL}"`);
    expect(byKey.omega.code).toContain('"@future-agi/omega-sdk"');
    expect(byKey.omega.code).toContain("import { agent, runAgent }");
    expect(byKey.omega.code).toContain("await runAgent(assistant");
    expect(byKey.omega.code).toContain(`AGENTCC_BASE_URL=${URL}`);
    expect(byKey.omega.code).not.toContain('"@future-agi/omega"');
    expect(byKey.omega.code).not.toContain("createAgent");
  });
});

describe("setup and key-scoped discovery recipes", () => {
  it.each([URL, `${URL}/`, `${URL}///`])("uses exactly one version prefix at %s", (url) => {
    const [curl, python, typescript] = discoverySnippets(url);
    expect(curl.code.match(/\/v1\/models/g)).toHaveLength(1);
    expect(curl.code).not.toContain("/v1/v1");
    for (const snippet of [curl, python, typescript]) {
      expect(snippet.code).toContain("AGENTCC_API_KEY");
      expect(snippet.code).not.toContain("/chat/completions");
      expect(snippet.code).not.toContain("YOUR_MODEL");
    }
    expect(python.code).toContain("python -m pip install openai");
    expect(python.code).toContain(`base_url="${URL}"`);
    expect(python.code).toContain("client.models.list()");
    expect(typescript.code).toContain("npm install openai");
    expect(typescript.code).toContain(`baseURL: "${URL}"`);
    expect(typescript.code).toContain("client.models.list()");
  });
});
