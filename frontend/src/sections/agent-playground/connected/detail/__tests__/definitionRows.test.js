import { describe, it, expect } from "vitest";
import {
  HOSTED_AGENT_DETAIL,
  HOSTED_VERSION_DETAIL,
  STORED_AGENT,
} from "src/api/agents/_fixtures/agentDetail";
import { mapAgentDetail, mapVersionDetail } from "src/api/agents/agentDetail";
import {
  factsOf,
  hostedConfigurationRows,
  identityRows,
  reachRows,
  sourceRows,
  storedAgentRows,
} from "../definitionRows";

const byLabel = (rows) => Object.fromEntries(rows.map((r) => [r.label, r]));

const agent = mapAgentDetail(HOSTED_AGENT_DETAIL);
const version = mapVersionDetail(HOSTED_VERSION_DETAIL);

describe("factsOf", () => {
  it("reads the version's own snapshot", () => {
    const facts = factsOf(
      { ...agent, name: "Renamed later" },
      { ...version, config: { ...version.config, agent_name: "Northwind" } },
    );
    expect(facts.name).toBe("Northwind");
  });

  it("never fills an older version's gaps with the agent's current values", () => {
    const facts = factsOf(agent, { ...version, config: { provider: "vapi" } });
    expect(facts.name).toBeNull();
    expect(facts.description).toBeNull();
    expect(facts.contactNumber).toBeNull();
    expect(facts.inbound).toBeNull();
    expect(facts.languages).toEqual([]);
  });

  it("takes where the agent lives from the version, else the agent", () => {
    expect(
      factsOf({ source: "github" }, { source: { kind: "archive" } }).provider,
    ).toBe("archive");
    expect(factsOf({ source: "github" }, {}).provider).toBe("github");
  });

  it("takes the type the reading stored over the snapshot taken at connect", () => {
    const connected = { config: { agent_type: "text" } };
    expect(factsOf({}, connected, { type: "voice" }).type).toBe("voice");
    expect(factsOf({}, connected, null).type).toBe("text");
  });
});

describe("identityRows", () => {
  it("names the agent, its type and languages", () => {
    const rows = byLabel(identityRows(factsOf(agent, version)));
    expect(rows.Name.value).toBe("Northwind Pharmacy");
    expect(rows.Type.value).toBe("Voice");
    expect(rows.Languages.items).toEqual(["en", "es"]);
  });

  it("leaves the prompt to Configuration, so it shows once", () => {
    const facts = factsOf(agent, version);
    expect(byLabel(identityRows(facts)).Description).toBeUndefined();
    expect(byLabel(hostedConfigurationRows(facts)).Prompt.value).toBe(
      "Callers ring you to refill a prescription.",
    );
  });

  it("leaves out what wasn't set", () => {
    const rows = byLabel(
      identityRows(
        factsOf({}, { config: { agent_name: "Bare", agent_type: "text" } }),
      ),
    );
    expect(Object.keys(rows)).toEqual(["Name", "Type"]);
    expect(rows.Type.value).toBe("Chat");
  });
});

describe("sourceRows", () => {
  it("shows an old phone agent saved as others as living in Phone", () => {
    const rows = byLabel(
      sourceRows(
        factsOf(
          { source: "phone" },
          { config: { provider: "others", contact_number: "+14155550100" } },
        ),
        { isCode: false },
      ),
    );
    expect(rows["Lives in"].value).toBe("Phone");
  });

  it("shows a chat endpoint agent saved as others as living in Chat endpoint", () => {
    const rows = byLabel(
      sourceRows(
        factsOf(
          { source: "chat_endpoint" },
          {
            config: {
              provider: "others",
              websocket_url: "https://agent.acme.test/v1/chat/completions",
            },
          },
        ),
        { isCode: false },
      ),
    );
    expect(rows["Lives in"].value).toBe("Chat endpoint");
  });

  it("shows a build-made http agent as living in Chat endpoint", () => {
    const rows = byLabel(
      sourceRows(
        factsOf({ source: "chat_endpoint" }, { config: { provider: "http" } }),
        { isCode: false },
      ),
    );
    expect(rows["Lives in"].value).toBe("Chat endpoint");
  });

  it("reads where a hosted agent lives and what we read it with", () => {
    const rows = byLabel(
      sourceRows(factsOf(agent, version), { isCode: false }),
    );
    expect(rows["Lives in"].value).toBe("Vapi");
    expect(rows["Assistant ID"].value).toBe(
      "8ea1e33d-c4b7-4288-8e3c-50fa2cb539fa",
    );
    expect(rows["API key"].value).toBe("sk-a...9f2c");
  });

  it("says the key isn't saved when the server sends null", () => {
    const rows = byLabel(
      sourceRows(factsOf(agent, { ...version, apiKey: null }), {
        isCode: false,
      }),
    );
    expect(rows["API key"].value).toBe("Not saved");
    expect(rows["API key"].mono).toBe(false);
  });

  it("names the repository, branch and commit a code version points at", () => {
    const rows = byLabel(
      sourceRows(
        factsOf(
          { source: "github" },
          {
            source: {
              kind: "github",
              repository: "https://github.com/acme/uber-voice-agent",
              ref: "main",
              subfolder: "agents/voice",
              commit_sha: "3f9a2c1d8e7b6a5f4c3d2e1f0a9b8c7d6e5f4a3b",
            },
          },
        ),
        { isCode: true },
      ),
    );
    expect(Object.keys(rows)).toEqual([
      "Lives in",
      "Repository",
      "Branch",
      "Folder",
      "Commit",
    ]);
    expect(rows["Lives in"].value).toBe("GitHub");
    expect(rows.Repository.value).toBe("github.com/acme/uber-voice-agent");
    expect(rows.Branch.value).toBe("main");
    expect(rows.Folder.value).toBe("agents/voice");
    expect(rows.Commit.value).toBe("3f9a2c1");
  });

  it("has no assistant, key or repository for an upload", () => {
    const rows = byLabel(
      sourceRows(
        factsOf({ source: "archive" }, { source: { kind: "archive" } }),
        {
          isCode: true,
        },
      ),
    );
    expect(Object.keys(rows)).toEqual(["Lives in"]);
    expect(rows["Lives in"].value).toBe("Upload");
  });

  it("adds the LiveKit fields for a LiveKit agent", () => {
    const rows = byLabel(
      sourceRows(
        factsOf(
          {},
          {
            config: {
              provider: "livekit",
              livekit_url: "wss://lk.example.com",
              livekit_agent_name: "front-desk",
              livekit_api_key: "APIa...7f",
            },
          },
        ),
        { isCode: false },
      ),
    );
    expect(rows["Lives in"].value).toBe("LiveKit");
    expect(rows["LiveKit URL"].value).toBe("wss://lk.example.com");
    expect(rows["LiveKit agent"].value).toBe("front-desk");
    expect(rows["LiveKit API key"].value).toBe("APIa...7f");
  });

  it("adds the LiveKit fields for a LiveKit bridge agent", () => {
    const rows = byLabel(
      sourceRows(
        factsOf(
          {},
          {
            config: {
              provider: "livekit_bridge",
              livekit_url: "wss://lk.example.com",
              livekit_agent_name: "front-desk",
            },
          },
        ),
        { isCode: false },
      ),
    );
    expect(rows["Lives in"].value).toBe("LiveKit");
    expect(rows["LiveKit URL"].value).toBe("wss://lk.example.com");
    expect(rows["LiveKit agent"].value).toBe("front-desk");
  });
});

describe("reachRows", () => {
  it("describes a voice agent's call and number", () => {
    const rows = byLabel(reachRows(factsOf(agent, version)));
    expect(rows.Voice.value).toBe("Phone call · inbound · caller speaks first");
    expect(rows["Phone number"].value).toBe("+14155550100");
    expect(rows["Phone number"].mono).toBe(true);
  });

  it("reads a code agent's numbers from the stored Agent's telephony", () => {
    const rows = byLabel(
      reachRows(
        factsOf(
          {},
          { config: { agent_type: "voice", inbound: true } },
          STORED_AGENT.agent,
        ),
      ),
    );
    expect(rows.Voice.value).toBe("Phone call · inbound");
    expect(rows["Phone number"].value).toBe("+14155550199");
  });

  it("lists every number when the stored Agent has several", () => {
    const rows = byLabel(
      reachRows(
        factsOf(
          {},
          { config: { agent_type: "voice" } },
          {
            ...STORED_AGENT.agent,
            telephony: [
              { number: "+14155550199", provider: "twilio" },
              { number: "+14155550200", provider: "twilio" },
            ],
          },
        ),
      ),
    );
    expect(rows["Phone numbers"].items).toEqual([
      "+14155550199",
      "+14155550200",
    ]);
  });

  it("calls it a web call when there is no number", () => {
    const rows = byLabel(
      reachRows(
        factsOf(
          {},
          {
            config: {
              agent_type: "voice",
              inbound: false,
              target_speaks_first: true,
            },
          },
        ),
      ),
    );
    expect(rows.Voice.value).toBe("Web call · outbound · agent speaks first");
    expect(rows["Phone number"]).toBeUndefined();
  });

  it("says nothing about inbound or outbound for a phone agent", () => {
    const rows = byLabel(
      reachRows(
        factsOf(
          { source: "phone" },
          {
            config: {
              provider: "phone",
              agent_type: "voice",
              inbound: false,
              contact_number: "+14155550100",
              target_speaks_first: true,
            },
          },
        ),
      ),
    );
    expect(rows.Voice.value).not.toMatch(/inbound|outbound/);
    expect(rows.Voice.value).toBe("Phone call · agent speaks first");
  });

  it("still says inbound for a Vapi voice agent", () => {
    const rows = byLabel(
      reachRows(
        factsOf(
          { source: "vapi" },
          {
            config: {
              provider: "vapi",
              agent_type: "voice",
              inbound: true,
              contact_number: "+14155550100",
            },
          },
        ),
      ),
    );
    expect(rows.Voice.value).toBe("Phone call · inbound");
  });

  it("describes a chat agent and how many conversations at once", () => {
    const rows = byLabel(
      reachRows(
        factsOf(
          {},
          {
            config: {
              agent_type: "text",
              inbound: true,
              target_speaks_first: true,
              livekit_max_concurrency: 2,
            },
          },
        ),
      ),
    );
    expect(rows.Chat.value).toBe("Inbound · agent writes first");
    expect(rows["At once"].value).toBe("Up to 2 conversations");
  });
});

describe("hostedConfigurationRows", () => {
  it("reads the model and prompt", () => {
    const rows = byLabel(hostedConfigurationRows(factsOf(agent, version)));
    expect(rows.Model.value).toBe("gpt-4o");
    expect(rows.Prompt.value).toBe(
      "Callers ring you to refill a prescription.",
    );
    expect(rows.Prompt.multiline).toBe(true);
  });

  it("is empty when neither was recorded", () => {
    expect(hostedConfigurationRows(factsOf({}, {}))).toEqual([]);
  });
});

describe("storedAgentRows", () => {
  const details = {
    agent: STORED_AGENT.agent,
    sdkVersion: "0.2.3",
    storedAt: "2026-10-14T11:50:22.212003Z",
    setupStale: false,
  };

  it("reads what the SDK stored", () => {
    const rows = byLabel(storedAgentRows(details));
    expect(rows.Kind.value).toBe("Source");
    expect(rows.Type.value).toBe("Voice");
    expect(rows.Model.value).toBe(
      "gpt-4.1 · temperature 0.3 · max 1024 tokens",
    );
    expect(rows.Voice.value).toBe("sonic-en · cartesia · en · speed 1");
    expect(rows.Prompts).toBeUndefined();
    expect(rows.Prompt.value).toBe(
      "# ROLE\nYou are the Uber phone-booking assistant.",
    );
    expect(rows["Tools · 2"].items).toEqual([
      "create_guest_rider",
      "get_saved_places",
    ]);
    expect(rows.Telephony.items).toEqual(["+14155550199 · twilio"]);
    expect(rows["Tracing library"].value).toBe("None");
    expect(rows.Gaps.items).toEqual(["Flow not described"]);
  });

  it("hands several behaviours to the agents section, not one joined prompt", () => {
    const behaviour = [
      { id: "main", instructions: "Greet the caller." },
      { id: "refund", instructions: "Handle the refund." },
    ];
    const rows = byLabel(
      storedAgentRows({
        ...details,
        agent: { ...details.agent, behaviour },
      }),
    );
    expect(rows.Prompt).toBeUndefined();
    expect(rows.Prompts).toBeUndefined();
    expect(rows["Agents · 2"].flow).toEqual({
      behaviour,
      gaps: ["flow_not_described"],
    });
    expect(rows.Gaps.value).toBe("None");
  });

  it("keeps other gaps on a multi-agent reading", () => {
    const rows = byLabel(
      storedAgentRows({
        ...details,
        agent: {
          ...details.agent,
          behaviour: [
            { id: "main", instructions: "Greet the caller." },
            { id: "refund", instructions: "Handle the refund." },
          ],
          gaps: ["flow_not_described", "states_not_described"],
        },
      }),
    );
    expect(rows.Gaps.items).toEqual(["States not described"]);
  });

  it("has no provider block for a code agent", () => {
    expect(byLabel(storedAgentRows(details)).Provider).toBeUndefined();
  });

  it("shows the provider when the stored Agent points at one", () => {
    const rows = byLabel(
      storedAgentRows({
        ...details,
        agent: {
          ...details.agent,
          provider_ref: { provider: "vapi", id: "asst_1", version: null },
        },
      }),
    );
    expect(rows.Provider.value).toBe("Vapi · asst_1");
  });

  it("leaves out what the code doesn't describe", () => {
    const rows = byLabel(
      storedAgentRows({
        ...details,
        agent: {
          ...details.agent,
          model: null,
          voice: null,
          telephony: [],
          gaps: [],
          instrumentation: "traceai",
        },
      }),
    );
    expect(rows.Model).toBeUndefined();
    expect(rows["Model named in the code"]).toBeUndefined();
    expect(rows.Voice).toBeUndefined();
    expect(rows.Telephony).toBeUndefined();
    expect(rows.Gaps.value).toBe("None");
    expect(rows["Tracing library"].value).toBe("traceAI");
  });

  const modelRows = (agent) =>
    byLabel(
      storedAgentRows({ ...details, agent: { ...details.agent, ...agent } }),
    );
  const fromSetting = (setting, model) =>
    modelRows({
      model,
      extension: {
        model_source: setting ? { setting, path: "agent.py", line: 19 } : null,
      },
    });
  const named = (name) => ({
    provider: null,
    name,
    temperature: null,
    max_tokens: null,
  });

  it("says which setting sets the model, where the code reads it, and the code's default", () => {
    const rows = fromSetting(
      "ANTHROPIC_MODEL",
      named("vertex_ai/gemini-3.7-flash"),
    );
    expect(rows.Model.value).toBe(
      "Set by ANTHROPIC_MODEL in agent.py:19 (default vertex_ai/gemini-3.7-flash)",
    );
    expect(rows["Model named in the code"]).toBeUndefined();
  });

  it("names the setting and where it is read when the code gives no default", () => {
    const rows = fromSetting("OPENAI_MODEL", null);
    expect(rows.Model.value).toBe("Set by OPENAI_MODEL in agent.py:19");
  });

  it("says the same for a TypeScript agent, a voice agent and a compose setting", () => {
    const at = (setting, path, line) =>
      modelRows({
        model: named("gpt-4o"),
        extension: { model_source: { setting, path, line } },
      });
    expect(at("OPENAI_MODEL", "agent.ts", 2).Model.value).toBe(
      "Set by OPENAI_MODEL in agent.ts:2 (default gpt-4o)",
    );
    // The stored agent these rows are built on is a voice agent read from its code.
    const voice = at("LLM_MODEL", "bot.py", 7);
    expect(voice.Type.value).toBe("Voice");
    expect(voice.Model.value).toBe(
      "Set by LLM_MODEL in bot.py:7 (default gpt-4o)",
    );
    expect(at("OPENAI_MODEL", "docker-compose.yml", 12).Model.value).toBe(
      "Set by OPENAI_MODEL in docker-compose.yml:12 (default gpt-4o)",
    );
  });

  it("leaves out where the setting is read when the reading has no path, and the line when it has none", () => {
    const at = (path, line) =>
      modelRows({
        model: named("gpt-4o"),
        extension: { model_source: { setting: "OPENAI_MODEL", path, line } },
      }).Model.value;
    expect(at(null, null)).toBe("Set by OPENAI_MODEL (default gpt-4o)");
    expect(at(null, 4)).toBe("Set by OPENAI_MODEL (default gpt-4o)");
    expect(at("config.yaml", null)).toBe(
      "Set by OPENAI_MODEL in config.yaml (default gpt-4o)",
    );
  });

  it("never shows the default as the model in use when a setting is known", () => {
    const rows = fromSetting("ANTHROPIC_MODEL", {
      ...named("claude-x"),
      temperature: 0.2,
    });
    expect(rows.Model.value).toBe(
      "Set by ANTHROPIC_MODEL in agent.py:19 (default claude-x) · temperature 0.2",
    );
    expect(Object.values(rows).map((r) => r.value)).not.toContain("claude-x");
  });

  // A reading with no setting may still hold a setting's default: readings
  // stored before settings were recorded, and readings whose setting the kit
  // could not confirm. So the row says only "Model", as it always has.
  it("labels a model with no setting as Model, as before", () => {
    const rows = fromSetting(null, named("gpt-4.1"));
    expect(rows.Model.value).toBe("gpt-4.1");
    expect(rows["Model named in the code"]).toBeUndefined();
  });

  it("reads an older stored reading, with no model_source, the same way", () => {
    const rows = modelRows({ model: named("gpt-4.1"), extension: undefined });
    expect(rows.Model.value).toBe("gpt-4.1");
    expect(rows["Model named in the code"]).toBeUndefined();
  });

  it("has no model row when the code names neither a model nor a setting", () => {
    const rows = fromSetting(null, null);
    expect(rows.Model).toBeUndefined();
    expect(rows["Model named in the code"]).toBeUndefined();
  });

  it("leaves an imported agent's model row as it was", () => {
    const rows = modelRows({
      kind: "hosted",
      provider_ref: { provider: "vapi", id: "asst_1", version: null },
      model: { ...named("gpt-4o"), temperature: 0.3 },
      extension: { model_source: { setting: "ANTHROPIC_MODEL" } },
    });
    expect(rows.Model.value).toBe("gpt-4o · temperature 0.3");
    expect(rows["Model named in the code"]).toBeUndefined();
  });

  const withFramework = (framework) =>
    byLabel(
      storedAgentRows({
        ...details,
        agent: { ...details.agent, extension: { framework } },
      }),
    ).Framework;

  it("shows the framework the reading found, with its version", () => {
    expect(withFramework({ name: "langchain", version: "0.3.1" }).value).toBe(
      "LangChain 0.3.1",
    );
  });

  it("names an unlisted framework by its label", () => {
    expect(
      withFramework({ name: "other", version: null, label: "Haystack" }).value,
    ).toBe("Haystack");
  });

  it("says when no framework is used or none was detected", () => {
    expect(withFramework({ name: "none", version: null }).value).toBe(
      "No agent framework",
    );
    expect(withFramework({ name: "unknown", version: null }).value).toBe(
      "Couldn't tell the framework",
    );
  });

  it("has no framework row on a document stored before frameworks were read", () => {
    expect(byLabel(storedAgentRows(details)).Framework).toBeUndefined();
    expect(withFramework(undefined)).toBeUndefined();
  });

  it("flags only non-bound tools while keeping items as tool names", () => {
    const rows = byLabel(
      storedAgentRows({
        ...details,
        agent: {
          ...details.agent,
          extension: {
            framework: { name: "omega", version: null },
            tool_binding: {
              tools: [
                {
                  name: "create_guest_rider",
                  binding: "factory_created",
                  path: "src/tools.ts",
                  line: 12,
                },
                {
                  name: "get_saved_places",
                  binding: "bound",
                  path: "src/tools.ts",
                  line: 40,
                },
              ],
            },
          },
        },
      }),
    );
    expect(rows["Tools · 2"].items).toEqual([
      "create_guest_rider",
      "get_saved_places",
    ]);
    expect(rows["Tools · 2"].flags).toEqual({
      create_guest_rider: {
        name: "create_guest_rider",
        binding: "factory_created",
        path: "src/tools.ts",
        line: 12,
      },
    });
  });

  it("omits flags when every tool is bound or tool_binding is null or absent", () => {
    const allBound = byLabel(
      storedAgentRows({
        ...details,
        agent: {
          ...details.agent,
          extension: {
            tool_binding: {
              tools: [
                {
                  name: "create_guest_rider",
                  binding: "bound",
                  path: "src/tools.ts",
                  line: 10,
                },
                {
                  name: "get_saved_places",
                  binding: "bound",
                  path: "src/tools.ts",
                  line: 20,
                },
              ],
            },
          },
        },
      }),
    );
    const nullBinding = byLabel(
      storedAgentRows({
        ...details,
        agent: {
          ...details.agent,
          extension: { tool_binding: null },
        },
      }),
    );
    expect(allBound["Tools · 2"].flags).toBeUndefined();
    expect(nullBinding["Tools · 2"].flags).toBeUndefined();
    expect(byLabel(storedAgentRows(details))["Tools · 2"].flags).toBeUndefined();
  });
});

describe("storedAgentRows env model setting and Observe tracing hint", () => {
  it("notes when the recorded model_source setting is configured in env", () => {
    const withDefault = byLabel(
      storedAgentRows(
        {
          agent: {
            kind: "source",
            type: "chat",
            model: { name: "anthropic/claude-sonnet-4-5-20250929" },
            extension: {
              model_source: {
                setting: "MODEL",
                path: "src/react_agent/configuration.py",
                line: 21,
              },
            },
            instrumentation: "none",
          },
        },
        { configuredEnvNames: ["MODEL"] },
      ),
    );
    expect(withDefault.Model.value).toBe(
      "Set by MODEL in src/react_agent/configuration.py:21 (configured in env · default anthropic/claude-sonnet-4-5-20250929)",
    );

    const withoutDefault = byLabel(
      storedAgentRows(
        {
          agent: {
            kind: "source",
            type: "chat",
            model: null,
            extension: {
              model_source: {
                setting: "MODEL",
                path: "src/react_agent/configuration.py",
                line: 21,
              },
            },
            instrumentation: "none",
          },
        },
        { configuredEnvNames: ["MODEL"] },
      ),
    );
    expect(withoutDefault.Model.value).toBe(
      "Set by MODEL in src/react_agent/configuration.py:21 (configured in env)",
    );

    const otherEnvOnly = byLabel(
      storedAgentRows(
        {
          agent: {
            kind: "source",
            type: "chat",
            model: { name: "anthropic/claude-sonnet-4-5-20250929" },
            extension: {
              model_source: {
                setting: "MODEL",
                path: "src/react_agent/configuration.py",
                line: 21,
              },
            },
            instrumentation: "none",
          },
        },
        { configuredEnvNames: ["OPENAI_MODEL"] },
      ),
    );
    expect(otherEnvOnly.Model.value).toBe(
      "Set by MODEL in src/react_agent/configuration.py:21 (default anthropic/claude-sonnet-4-5-20250929)",
    );
  });

  it("keeps the plain model when no model_source setting was recorded, even if model-named env vars exist", () => {
    const rows = byLabel(
      storedAgentRows(
        {
          agent: {
            kind: "source",
            type: "chat",
            model: { name: "gpt-4o" },
            instrumentation: "none",
          },
        },
        {
          configuredEnvNames: [
            "MODEL_NAME",
            "MODEL",
            "GEMINI_MODEL",
            "GOOGLE_GENAI_MODEL",
          ],
        },
      ),
    );
    expect(rows.Model.value).toBe("gpt-4o");
  });

  it("keeps Tracing library as the code-reading fact and appends an Observe hint only when hasTraces is true", () => {
    const receivingTraces = byLabel(
      storedAgentRows(
        {
          agent: {
            kind: "source",
            type: "chat",
            instrumentation: "none",
          },
        },
        {
          observeProject: {
            id: "proj-1",
            name: "oss-e2e-react-agent-traceai",
            hasTraces: true,
          },
        },
      ),
    );
    expect(receivingTraces["Tracing library"].value).toBe(
      "None · traces received in oss-e2e-react-agent-traceai",
    );

    const linkedNoTraces = byLabel(
      storedAgentRows(
        {
          agent: {
            kind: "source",
            type: "chat",
            instrumentation: "none",
          },
        },
        {
          observeProject: {
            id: "proj-1",
            name: "oss-e2e-react-agent-traceai",
            hasTraces: false,
          },
        },
      ),
    );
    expect(linkedNoTraces["Tracing library"].value).toBe("None");

    const linkedUnknownTraces = byLabel(
      storedAgentRows(
        {
          agent: {
            kind: "source",
            type: "chat",
            instrumentation: "none",
          },
        },
        {
          observeProject: {
            id: "proj-1",
            name: "oss-e2e-react-agent-traceai",
            hasTraces: null,
          },
        },
      ),
    );
    expect(linkedUnknownTraces["Tracing library"].value).toBe("None");

    const detected = byLabel(
      storedAgentRows(
        {
          agent: {
            kind: "source",
            type: "chat",
            instrumentation: "traceai",
          },
        },
        {
          observeProject: {
            id: "proj-1",
            name: "oss-e2e-react-agent-traceai",
            hasTraces: true,
          },
        },
      ),
    );
    expect(detected["Tracing library"].value).toBe("traceAI");

    const unlinked = byLabel(
      storedAgentRows({
        agent: {
          kind: "source",
          type: "chat",
          instrumentation: "none",
        },
      }),
    );
    expect(unlinked["Tracing library"].value).toBe("None");
  });

  it("cleans raw Python string concatenation expressions in a single-agent source prompt", () => {
    const rows = byLabel(
      storedAgentRows({
        agent: {
          kind: "source",
          type: "chat",
          behaviour: [
            {
              id: "main",
              instructions:
                '"You are a senior Billing & Revenue Operations specialist.\\n" + _load_skill("refund-policy") + "\\nAlways check account status and 90-day credit limits before issuing credits."',
            },
          ],
          tools: [],
          telephony: [],
          gaps: [],
          instrumentation: "none",
        },
      }),
    );
    expect(rows.Prompt.value).toBe(
      "You are a senior Billing & Revenue Operations specialist.\n[Skill: refund-policy]\nAlways check account status and 90-day credit limits before issuing credits.",
    );
  });
});
