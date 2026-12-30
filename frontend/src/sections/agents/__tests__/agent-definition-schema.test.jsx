import { describe, expect, it, vi, beforeEach } from "vitest";

const axiosMocks = vi.hoisted(() => ({
  post: vi.fn(),
  verifyApiKey: "/simulate/agent-definitions/verify-api-key/",
}));

vi.mock("src/utils/axios", () => ({
  default: {
    post: axiosMocks.post,
  },
  endpoints: {
    agentDefinitions: {
      verifyApiKey: axiosMocks.verifyApiKey,
    },
  },
}));

const baseAgent = {
  agentType: "voice",
  agentName: "Outbound WebRTC agent",
  languages: ["en"],
  description: "An outbound LiveKit agent",
  commitMessage: "initial",
  inbound: false,
};

const liveKitFields = {
  provider: "livekit",
  livekitUrl: "wss://example.livekit.cloud",
  livekitApiKey: "APIxxxxxxxx",
  livekitApiSecret: "secretxxxxxxxx",
  livekitAgentName: "outbound-agent",
};

function errorPaths(result) {
  return result.error.issues.map((issue) => issue.path.join("."));
}

describe("createAgentDefinitionSchema — outbound LiveKit (TH-7507)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    axiosMocks.post.mockResolvedValue({ data: {} });
  });

  it("accepts an outbound LiveKit agent with no API key or Assistant ID", async () => {
    const schema = createAgentDefinitionSchema({ keysRequired: true });

    const result = await schema.safeParseAsync({
      ...baseAgent,
      ...liveKitFields,
    });

    expect(result.success ? [] : errorPaths(result)).toEqual([]);
  });

  it("still requires API key and Assistant ID for an outbound non-LiveKit agent", async () => {
    const schema = createAgentDefinitionSchema({ keysRequired: true });

    const result = await schema.safeParseAsync({
      ...baseAgent,
      provider: "vapi",
      authenticationMethod: "api_key",
    });

    expect(result.success).toBe(false);
    expect(errorPaths(result)).toEqual(
      expect.arrayContaining(["apiKey", "assistantId"]),
    );
  });

  it("still requires keys for the 'others' provider, which has no branch of its own", async () => {
    const schema = createAgentDefinitionSchema({ keysRequired: true });

    const result = await schema.safeParseAsync({
      ...baseAgent,
      provider: "others",
    });

    expect(result.success).toBe(false);
    expect(errorPaths(result)).toEqual(
      expect.arrayContaining(["apiKey", "assistantId"]),
    );
  });

  it("still requires keys for a non-voice agent, which the voice branches skip", async () => {
    const schema = createAgentDefinitionSchema({ keysRequired: true });

    const result = await schema.safeParseAsync({
      ...baseAgent,
      agentType: "text",
      provider: "vapi",
    });

    expect(result.success).toBe(false);
    expect(errorPaths(result)).toEqual(
      expect.arrayContaining(["apiKey", "assistantId"]),
    );
  });

  it("leaves an inbound LiveKit agent's own credential rules intact", async () => {
    const schema = createAgentDefinitionSchema({ keysRequired: true });

    const result = await schema.safeParseAsync({
      ...baseAgent,
      inbound: true,
      provider: "livekit",
      livekitUrl: "",
      livekitApiKey: "",
      livekitApiSecret: "",
      livekitAgentName: "",
    });

    expect(result.success).toBe(false);
    expect(errorPaths(result)).toEqual(
      expect.arrayContaining([
        "livekitUrl",
        "livekitApiKey",
        "livekitApiSecret",
        "livekitAgentName",
      ]),
    );
  });
});

describe("createAgentDefinitionSchema — voice transport", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    axiosMocks.post.mockResolvedValue({ data: {} });
  });

  // inbound: true keeps the provider-key rules out of the way so these
  // assertions are about the contact number alone.
  const voiceAgent = {
    ...baseAgent,
    inbound: true,
    provider: "vapi",
  };

  it("requires a contact number when the transport is telephony", async () => {
    const schema = createAgentDefinitionSchema();

    const result = await schema.safeParseAsync({
      ...voiceAgent,
      voiceTransport: "telephony",
    });

    expect(result.success).toBe(false);
    expect(errorPaths(result)).toEqual(
      expect.arrayContaining(["countryCode", "contactNumber"]),
    );
  });

  it.each([
    ["United States", "1", "4155551234"],
    ["Australia", "61", "412345678"],
    ["Singapore", "65", "81234567"],
    ["United Kingdom", "44", "7911123456"],
  ])(
    "accepts a telephony agent with a full %s number",
    async (_, countryCode, contactNumber) => {
      const schema = createAgentDefinitionSchema();

      const result = await schema.safeParseAsync({
        ...voiceAgent,
        voiceTransport: "telephony",
        countryCode,
        contactNumber,
      });

      expect(result.success ? [] : errorPaths(result)).toEqual([]);
    },
  );

  it("accepts an Italian landline that keeps its national trunk zero", async () => {
    const result = await createAgentDefinitionSchema().safeParseAsync({
      ...voiceAgent,
      voiceTransport: "telephony",
      countryCode: "39",
      contactNumber: "0612345678",
    });

    expect(result.success).toBe(true);
  });

  it("validates the combined number against the E.164 lower bound", async () => {
    const result = await createAgentDefinitionSchema().safeParseAsync({
      ...voiceAgent,
      voiceTransport: "telephony",
      countryCode: "61",
      contactNumber: "1234",
    });

    expect(result.success).toBe(false);
    expect(result.error.issues.map((issue) => issue.message)).toContain(
      "Contact number must contain at least 7 digits including the country code",
    );
  });

  it("validates the combined number against the E.164 upper bound", async () => {
    const result = await createAgentDefinitionSchema().safeParseAsync({
      ...voiceAgent,
      voiceTransport: "telephony",
      countryCode: "61",
      contactNumber: "12345678901234",
    });

    expect(result.success).toBe(false);
    expect(result.error.issues.map((issue) => issue.message)).toContain(
      "Contact number cannot exceed 15 digits including the country code",
    );
  });

  it("asks for no number at all when the transport is webrtc", async () => {
    const schema = createAgentDefinitionSchema();

    const result = await schema.safeParseAsync({
      ...voiceAgent,
      voiceTransport: "webrtc",
    });

    expect(result.success ? [] : errorPaths(result)).toEqual([]);
  });

  it("ignores a number left behind by a switch back to webrtc", async () => {
    const schema = createAgentDefinitionSchema();

    const result = await schema.safeParseAsync({
      ...voiceAgent,
      voiceTransport: "webrtc",
      countryCode: "1",
      contactNumber: "415",
    });

    expect(result.success ? [] : errorPaths(result)).toEqual([]);
  });

  it("still rejects a malformed number in telephony mode", async () => {
    const schema = createAgentDefinitionSchema();

    const result = await schema.safeParseAsync({
      ...voiceAgent,
      voiceTransport: "telephony",
      countryCode: "1",
      contactNumber: "abc",
    });

    expect(result.success).toBe(false);
    expect(errorPaths(result)).toEqual(
      expect.arrayContaining(["contactNumber"]),
    );
  });

  it("rejects a non-exempt Australian number with a trunk-prefix zero", async () => {
    const result = await createAgentDefinitionSchema().safeParseAsync({
      ...voiceAgent,
      voiceTransport: "telephony",
      countryCode: "61",
      contactNumber: "0412345678",
    });

    expect(result.success).toBe(false);
    expect(result.error.issues.map((issue) => issue.message)).toContain(
      "Contact number must not start with 0 after the country code",
    );
  });

  it("rejects a non-digit country code", async () => {
    const result = await createAgentDefinitionSchema().safeParseAsync({
      ...voiceAgent,
      voiceTransport: "telephony",
      countryCode: "+61",
      contactNumber: "412345678",
    });

    expect(result.success).toBe(false);
    expect(errorPaths(result)).toEqual(
      expect.arrayContaining(["countryCode"]),
    );
    expect(result.error.issues.map((issue) => issue.message)).toContain(
      "Country code must contain only digits",
    );
  });

  it("defaults to webrtc when no transport is supplied", async () => {
    const schema = createAgentDefinitionSchema();

    const result = await schema.safeParseAsync(voiceAgent);

    expect(result.success ? [] : errorPaths(result)).toEqual([]);
  });
});

describe("createAgentDefinitionSchema — name and description whitespace (#1389)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    axiosMocks.post.mockResolvedValue({ data: {} });
  });

  // Same shape as the voice transport cases: inbound with a non-LiveKit
  // provider, so no key or number rules apply.
  const agent = {
    ...baseAgent,
    inbound: true,
    provider: "vapi",
  };

  function messagesFor(result, field) {
    return result.error.issues
      .filter((issue) => issue.path.join(".") === field)
      .map((issue) => issue.message);
  }

  it("trims surrounding spaces from the agent name", async () => {
    const result = await createAgentDefinitionSchema().safeParseAsync({
      ...agent,
      agentName: " support bot ",
    });

    expect(result.success ? [] : errorPaths(result)).toEqual([]);
    expect(result.data.agentName).toBe("support bot");
  });

  it("keeps spaces inside the agent name", async () => {
    const result = await createAgentDefinitionSchema().safeParseAsync({
      ...agent,
      agentName: "hello   world",
    });

    expect(result.success ? [] : errorPaths(result)).toEqual([]);
    expect(result.data.agentName).toBe("hello   world");
  });

  it("rejects an agent name that is only spaces", async () => {
    const result = await createAgentDefinitionSchema().safeParseAsync({
      ...agent,
      agentName: "   ",
    });

    expect(result.success).toBe(false);
    expect(messagesFor(result, "agentName")).toContain(
      "Agent name is required",
    );
  });

  it("trims surrounding spaces from the description", async () => {
    const result = await createAgentDefinitionSchema().safeParseAsync({
      ...agent,
      description: "  hello  ",
    });

    expect(result.success ? [] : errorPaths(result)).toEqual([]);
    expect(result.data.description).toBe("hello");
  });

  it("rejects a description that is only spaces", async () => {
    const result = await createAgentDefinitionSchema().safeParseAsync({
      ...agent,
      description: "   ",
    });

    expect(result.success).toBe(false);
    expect(messagesFor(result, "description")).toContain(
      "Description is required",
    );
  });
});

describe("createAgentDefinitionSchema — LiveKit and phone prompt", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    axiosMocks.post.mockResolvedValue({ data: {} });
  });

  const liveKitAgent = { ...baseAgent, inbound: true, ...liveKitFields };
  const phoneAgent = {
    ...baseAgent,
    inbound: true,
    provider: "others",
    voiceTransport: "telephony",
    countryCode: "1",
    contactNumber: "4155551234",
  };

  it.each([
    ["LiveKit", liveKitAgent],
    ["phone", phoneAgent],
  ])("asks a %s agent for a prompt that is not only spaces", async (_, agent) => {
    const schema = createAgentDefinitionSchema();

    const result = await schema.safeParseAsync({ ...agent, description: "   " });

    expect(result.success).toBe(false);
    expect(errorPaths(result)).toEqual(["description"]);
  });

  it.each([
    ["LiveKit", liveKitAgent],
    ["phone", phoneAgent],
  ])("refuses a %s prompt past 65,536 characters", async (_, agent) => {
    const schema = createAgentDefinitionSchema();

    const tooLong = await schema.safeParseAsync({
      ...agent,
      description: "p".repeat(65537),
    });
    const atLimit = await schema.safeParseAsync({
      ...agent,
      description: "p".repeat(65536),
    });

    expect(tooLong.success).toBe(false);
    expect(tooLong.error.issues.map((issue) => issue.message)).toEqual([
      "The prompt can be at most 65,536 characters",
    ]);
    expect(atLimit.success ? [] : errorPaths(atLimit)).toEqual([]);
  });

  it("counts a prompt in characters, as the server does", async () => {
    // Each emoji is one character but two UTF-16 units.
    const schema = createAgentDefinitionSchema();

    const atLimit = await schema.safeParseAsync({
      ...liveKitAgent,
      description: "😀".repeat(65536),
    });
    const tooLong = await schema.safeParseAsync({
      ...liveKitAgent,
      description: "😀".repeat(65537),
    });

    expect(atLimit.success ? [] : errorPaths(atLimit)).toEqual([]);
    expect(tooLong.success).toBe(false);
    expect(errorPaths(tooLong)).toEqual(["description"]);
  });

  it("leaves the prompt of an existing agent's save as it was", async () => {
    // Only a new agent is checked; saving one that exists is unchanged.
    const schema = createAgentDefinitionSchema({ agentDefinitionId: "agent-1" });

    const result = await schema.safeParseAsync({
      ...liveKitAgent,
      description: "p".repeat(65537),
    });

    expect(result.success ? [] : errorPaths(result)).toEqual([]);
  });

  it.each([
    [
      "reached over the web, as a websocket agent is",
      { voiceTransport: "webrtc", countryCode: "", contactNumber: "" },
    ],
    ["reached by its assistant ID", { assistantId: "asst-1" }],
  ])(
    "leaves the long description of an 'others' agent %s alone",
    async (_, target) => {
      const schema = createAgentDefinitionSchema();

      const result = await schema.safeParseAsync({
        ...phoneAgent,
        ...target,
        description: "p".repeat(65537),
      });

      expect(result.success ? [] : errorPaths(result)).toEqual([]);
    },
  );

  it("leaves a Vapi agent's long description alone", async () => {
    const schema = createAgentDefinitionSchema();

    const result = await schema.safeParseAsync({
      ...baseAgent,
      inbound: true,
      provider: "vapi",
      description: "p".repeat(65537),
    });

    expect(result.success ? [] : errorPaths(result)).toEqual([]);
  });
});

import { createAgentDefinitionSchema } from "../helper";
