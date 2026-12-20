// The Voice agent run source: its card, the create entry it sends (an HTTP
// source with protocol "voice", no URL), what it needs before it can run,
// and how it reaches the real create route.
import { afterEach, describe, expect, it } from "vitest";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { PROMPT_CONFIG_TYPE } from "../constants";
import { entryOfCard, newRunCard, r2RunPayload } from "../experimentFormValues";
import { configurationIssues } from "../stepIssues";
import { serverExperimentBody, withHttpSourceSettings } from "../serverBody";
import { VOICE_ISSUES, voiceIssues, voiceRunPayload } from "../voiceSource";

afterEach(() => setLaunchOverrideForTest(null));

const AGENT = "3b9d6a1e-7c2f-4e8a-9b1d-2f4c6e8a0b13";
const SCENARIO = "6e2a4c8f-1b3d-4f5a-8c7e-9d0b1a2c3e45";

const voiceCard = (voice = {}) => ({
  ...newRunCard(PROMPT_CONFIG_TYPE.VOICE),
  name: "Support line",
  voice: {
    agent_definition_id: AGENT,
    agent_name: "Support line",
    scenario_id: SCENARIO,
    scenario_name: "Refunds",
    ...voice,
  },
});

describe("a new Voice agent card", () => {
  it("starts with no agent and no scenario", () => {
    const card = newRunCard(PROMPT_CONFIG_TYPE.VOICE);
    expect(card).toMatchObject({
      targetType: "voice",
      name: "Voice agent",
      voice: { agent_definition_id: null, scenario_id: null },
    });
  });
});

describe("the entry a Voice agent card sends", () => {
  it("is an HTTP source with protocol voice and no URL", () => {
    expect(r2RunPayload(voiceCard())).toEqual({
      target_type: "http",
      name: "Support line",
      http: {
        protocol: "voice",
        agent_definition_id: AGENT,
        scenario_id: SCENARIO,
      },
      variable_mapping: {},
    });
    expect(r2RunPayload(voiceCard()).http).not.toHaveProperty("url");
  });

  it("leaves scenario_id out when none is picked", () => {
    expect(voiceRunPayload(voiceCard({ scenario_id: null })).http).toEqual({
      protocol: "voice",
      agent_definition_id: AGENT,
    });
  });

  it("names the run after the agent until it has its own name", () => {
    const card = {
      ...voiceCard(),
      name: "Voice agent",
      runName: "",
    };
    expect(voiceRunPayload(card).name).toBe("Support line");
    expect(voiceRunPayload({ ...card, voice: {} }).name).toBe("Voice agent");
  });

  it("keeps the run id on edit", () => {
    expect(r2RunPayload(voiceCard(), { run_id: "r1" })).toMatchObject({
      run_id: "r1",
      target_type: "http",
    });
  });

  it("is the entry the edit confirm reads", () => {
    expect(entryOfCard(voiceCard())).toMatchObject({
      target_type: "http",
      http: { protocol: "voice", agent_definition_id: AGENT },
    });
  });

  it("keeps an R4 voice draft on its own entry", () => {
    const legacy = { ...voiceCard(), r4: { entryId: "vapi", mode: "remote" } };
    expect(r2RunPayload(legacy).target_type).toBe("voice");
  });
});

describe("what a Voice agent card needs before it runs", () => {
  it("asks for the agent and the scenario", () => {
    const empty = newRunCard(PROMPT_CONFIG_TYPE.VOICE);
    expect(voiceIssues(empty)).toEqual([
      VOICE_ISSUES.agent,
      VOICE_ISSUES.scenario,
    ]);
    expect(voiceIssues(voiceCard({ scenario_id: null }))).toEqual([
      VOICE_ISSUES.scenario,
    ]);
    expect(voiceIssues(voiceCard())).toEqual([]);
  });

  it("blocks the Configuration step until both are picked", () => {
    const issues = (card) =>
      configurationIssues({
        name: "Voice run",
        experimentType: "llm",
        promptConfig: [card],
      });
    expect(issues(newRunCard(PROMPT_CONFIG_TYPE.VOICE))).toEqual(
      expect.arrayContaining([VOICE_ISSUES.agent, VOICE_ISSUES.scenario]),
    );
    expect(issues(voiceCard())).not.toEqual(
      expect.arrayContaining([VOICE_ISSUES.agent]),
    );
    expect(issues(voiceCard())).not.toEqual(
      expect.arrayContaining([VOICE_ISSUES.scenario]),
    );
  });
});

describe("a Voice agent run on the real create route", () => {
  const adapt = (entry, extra = {}) =>
    serverExperimentBody(
      {
        name: "Voice run",
        dataset_id: "8d3c1f7e-2b6a-4c11-9d0e-5f6a7b8c9d01",
        prompt_config: [entry],
        user_eval_metrics: [],
      },
      { columns: [], ...extra },
    );

  it("travels as it is, with no block", () => {
    const entry = voiceRunPayload(voiceCard());
    const result = adapt(entry);
    expect(result.blocks).toEqual([]);
    expect(result.body.prompt_config[0]).toEqual(entry);
  });

  it("sends no endpoint settings in a voice entry", () => {
    const entry = {
      ...voiceRunPayload(voiceCard()),
      limits: {},
      http: {
        ...voiceRunPayload(voiceCard()).http,
        url: "https://stale.test",
        method: "POST",
      },
    };
    const result = adapt(entry);
    expect(result.blocks).toEqual([]);
    expect(result.body.prompt_config[0]).toEqual(voiceRunPayload(voiceCard()));
  });

  it("is not paired with an HTTP card's stored settings", () => {
    const http = {
      ...newRunCard(PROMPT_CONFIG_TYPE.HTTP),
      http: {
        url: "https://api.acme.test/reply",
        method: "POST",
        bodyTemplate: "{}",
        outputPath: "$.reply",
      },
    };
    const voice = voiceRunPayload(voiceCard());
    const body = withHttpSourceSettings(
      {
        prompt_config: [
          voice,
          { target_type: "http", http: { url: "https://api.acme.test/reply" } },
        ],
      },
      [voiceCard(), http],
    );
    expect(body.prompt_config[0]).toEqual(voice);
    expect(body.prompt_config[1].http).toMatchObject({
      url: "https://api.acme.test/reply",
      output_path: "$.reply",
    });
  });
});
