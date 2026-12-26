import { describe, expect, it } from "vitest";
import {
  buildAgentDefinitionPayload,
  NEW_AGENT,
  NEW_VERSION,
} from "../agentDefinitionPayload";
import {
  defaultAgentDefinitionValues,
  type AgentFormOutput,
} from "../agentDefinitionSchema";

const form = (values: Partial<AgentFormOutput>): AgentFormOutput => ({
  ...defaultAgentDefinitionValues,
  observabilityEnabled: false,
  targetSpeaksFirst: false,
  voiceTransport: "webrtc",
  livekitMaxConcurrency: 5,
  agentName: "Support agent",
  description: "Answers questions",
  commitMessage: "First version",
  agentType: "voice",
  provider: "vapi",
  ...values,
});

const created = (values: Partial<AgentFormOutput>) =>
  buildAgentDefinitionPayload(form(values), { rules: NEW_AGENT });
const saved = (values: Partial<AgentFormOutput>, isSourceAgent = false) =>
  buildAgentDefinitionPayload(form(values), {
    rules: NEW_VERSION,
    isSourceAgent,
  });

describe("where creating an agent and saving a version differ", () => {
  it("keeps a typed number for a web call only in a new agent", () => {
    const web = {
      voiceTransport: "webrtc",
      countryCode: "1",
      contactNumber: "4155551234",
    } as const;

    expect(created(web)).toHaveProperty("contact_number", "+14155551234");
    expect(saved(web)).toHaveProperty("contact_number", "");
  });

  it("sends the number of a phone call from both", () => {
    const phone = {
      voiceTransport: "telephony",
      countryCode: "1",
      contactNumber: " 4155551234 ",
    } as const;

    expect(created(phone)).toHaveProperty("contact_number", "+14155551234");
    expect(saved(phone)).toHaveProperty("contact_number", "+14155551234");
  });

  it("clears a removed knowledge base only in a version", () => {
    expect(created({ knowledgeBase: "" })).not.toHaveProperty("knowledge_base");
    expect(saved({ knowledgeBase: "" })).toHaveProperty("knowledge_base", null);
  });

  it("sends the Vapi public key only in a version", () => {
    const key = { vapiPublicKey: " public-key " };

    expect(created(key)).not.toHaveProperty("vapi_public_key");
    expect(saved(key)).toHaveProperty("vapi_public_key", "public-key");
    expect(saved({ ...key, provider: "retell" })).not.toHaveProperty(
      "vapi_public_key",
    );
    expect(saved({ removeVapiPublicKey: true })).toHaveProperty(
      "vapi_public_key",
      null,
    );
    expect(saved({ vapiPublicKey: "" })).not.toHaveProperty("vapi_public_key");
  });

  it("drops half-filled headers only in a version", () => {
    const headers = [
      { key: "X-Team", value: "support" },
      { key: "X-Empty", value: " " },
    ];
    const chat = { agentType: "text", headers } as const;

    expect(created(chat)).toHaveProperty("headers", headers);
    expect(saved(chat)).toHaveProperty("headers", [headers[0]]);
  });

  it("clears the prompt only of a code agent", () => {
    expect(saved({ description: "" }, true)).toHaveProperty("description", "");
    expect(saved({ description: "" })).not.toHaveProperty("description");
    expect(created({ description: "" })).not.toHaveProperty("description");
  });

  it("sends observability for a chat agent only when it runs from code", () => {
    const chat = { agentType: "text", observabilityEnabled: true } as const;

    expect(saved(chat, true)).toHaveProperty("observability_enabled", true);
    expect(saved(chat)).not.toHaveProperty("observability_enabled");
    expect(created(chat)).not.toHaveProperty("observability_enabled");
  });
});

describe.each([
  ["creating an agent", created],
  ["saving a version", saved],
])("%s", (_name, build) => {
  it("sends LiveKit fields only for LiveKit", () => {
    const livekit = {
      livekitUrl: "wss://project.example.test",
      livekitApiKey: "key",
      livekitApiSecret: "secret",
      livekitAgentName: "support",
      livekitConfigJson: '{"region":"eu"}',
      livekitMaxConcurrency: 3,
    };

    expect(build({ ...livekit, provider: "livekit_bridge" })).toMatchObject({
      livekit_url: "wss://project.example.test",
      livekit_api_key: "key",
      livekit_api_secret: "secret",
      livekit_agent_name: "support",
      livekit_config_json: { region: "eu" },
      livekit_max_concurrency: 3,
    });
    const vapi = build({ ...livekit, provider: "vapi" });
    expect(Object.keys(vapi).filter((name) => /^livekit_/.test(name))).toEqual([
      "livekit_max_concurrency",
    ]);
  });

  it("sends no key or assistant that was left blank", () => {
    const body = build({ apiKey: "", assistantId: "" });

    expect(body).not.toHaveProperty("api_key");
    expect(body).not.toHaveProperty("assistant_id");
  });

  it("sends no voice fields for a chat agent", () => {
    const body = build({
      agentType: "text",
      apiKey: "key",
      assistantId: "asst_1",
      contactNumber: "4155551234",
    });

    for (const name of [
      "provider",
      "api_key",
      "assistant_id",
      "authentication_method",
      "contact_number",
    ]) {
      expect(body).not.toHaveProperty(name);
    }
  });
});
