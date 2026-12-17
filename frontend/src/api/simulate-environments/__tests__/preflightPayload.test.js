import { describe, it, expect } from "vitest";
import { apiPath } from "src/api/contracts/api-surface";
import {
  validateContractedRequestConfig,
  validateContractedResponse,
} from "src/api/contracts/openapi-contract";
import {
  PREFLIGHT_CONNECTOR,
  PROVIDER_TO_CONNECTOR,
  environmentNameFor,
  draftToPreflightPayload,
  isValidSubfolder,
} from "../preflightPayload";

const repoDraft = (over = {}) => ({
  kind: "repo",
  provider: "github",
  value: "acme/support-bot",
  ref: "main",
  visibility: "public",
  installationId: null,
  egress: null,
  secretFiles: [],
  ...over,
});

describe("PREFLIGHT_CONNECTOR / PROVIDER_TO_CONNECTOR", () => {
  it("exposes the HarnessAgent connector enum", () => {
    expect(PREFLIGHT_CONNECTOR).toEqual({
      AUTO: "auto",
      VAPI: "vapi",
      RETELL: "retell",
      RETELL_CHAT: "retell_chat",
      CHAT_ENDPOINT: "http",
      LIVEKIT: "livekit",
      PHONE: "phone",
      CUA_ENDPOINT: "cua_endpoint",
    });
  });

  it("maps the roster providers to a connector (retell_chat is the chat one)", () => {
    expect(PROVIDER_TO_CONNECTOR).toEqual({
      vapi: "vapi",
      retell: "retell",
      retell_chat: "retell_chat",
      chat_endpoint: "http",
      others: "http",
      livekit: "livekit",
      other: "phone",
    });
  });
});

describe("draftToPreflightPayload — repo", () => {
  it("maps the canonical owner/repo draft to the §5.1 example", () => {
    const { payload, skipped } = draftToPreflightPayload(repoDraft());
    expect(skipped).toBeUndefined();
    expect(payload).toStrictEqual({
      schema_version: "futureagi.harness-job.v1",
      source: {
        kind: "github",
        repository: "acme/support-bot",
        ref: "main",
        visibility: "public",
      },
      agent: { connector: "auto", config: {}, secret_refs: {} },
      scenario_count: 10,
      artifacts: {
        level: "full",
        retention_days: 30,
        allow_bundle_download: false,
      },
      metadata: { name: "support-bot", authoring_key: "support-bot" },
    });
  });

  it("uses the draft's scenarioCount when set, else defaults to 10", () => {
    expect(draftToPreflightPayload(repoDraft({ scenarioCount: 25 })).payload.scenario_count).toBe(25);
    expect(draftToPreflightPayload(repoDraft()).payload.scenario_count).toBe(10);
  });

  it("lets a pasted tree URL ref win over the panel's default main", () => {
    const { payload } = draftToPreflightPayload(
      repoDraft({ value: "https://github.com/acme/support-bot/tree/release", ref: "main" }),
    );
    expect(payload.source.repository).toBe("acme/support-bot");
    expect(payload.source.ref).toBe("release");
  });

  it("lets an explicit typed branch win over the URL ref", () => {
    const { payload } = draftToPreflightPayload(
      repoDraft({ value: "https://github.com/acme/support-bot/tree/release", ref: "hotfix" }),
    );
    expect(payload.source.ref).toBe("hotfix");
  });

  it("omits ref when both the URL and draft ref are empty", () => {
    const { payload } = draftToPreflightPayload(repoDraft({ value: "acme/support-bot", ref: "" }));
    expect("ref" in payload.source).toBe(false);
  });

  it("carries installation_id only for a private repo", () => {
    const priv = draftToPreflightPayload(
      repoDraft({ visibility: "private", installationId: "123" }),
    ).payload;
    expect(priv.source.visibility).toBe("private");
    expect(priv.source.installation_id).toBe("123");

    const pub = draftToPreflightPayload(
      repoDraft({ visibility: "public", installationId: "123" }),
    ).payload;
    expect("installation_id" in pub.source).toBe(false);
  });

  it("sends the agent folder as source.subfolder, trimmed of ./ and trailing slashes", () => {
    const { payload } = draftToPreflightPayload(repoDraft({ subfolder: " ./agents/support/ " }));
    expect(payload.source.subfolder).toBe("agents/support");
    expect("subfolder" in draftToPreflightPayload(repoDraft({ subfolder: "  " })).payload.source).toBe(false);
  });

  it.each([
    ["", true],
    ["agents/support", true],
    ["agents/support/", true],
    ["/agents", false],
    ["agents/../secrets", false],
    ["agents/./support", false],
    ["agents//support", false],
    ["agents/sup port", false],
  ])("accepts %j as an agent folder: %s", (value, valid) => {
    expect(isValidSubfolder(value)).toBe(valid);
  });

  it("adds security only when egress yields at least one public domain", () => {
    const { payload } = draftToPreflightPayload(
      repoDraft({ egress: "api.acme.com, localhost" }),
    );
    expect(payload.security).toStrictEqual({
      untrusted_source: true,
      read_only_source: true,
      allow_privileged: false,
      allow_host_runtime_control: false,
      allowed_egress_domains: ["api.acme.com"],
    });
  });

  it("never emits security for an empty egress", () => {
    const { payload } = draftToPreflightPayload(repoDraft());
    expect("security" in payload).toBe(false);
  });

  it("carries exchanged credential refs into agent.secret_refs", () => {
    const secretRefs = { OPENAI_API_KEY: "secret-value://ref-9" };
    const { payload } = draftToPreflightPayload(repoDraft({ secret_refs: secretRefs }));
    expect(payload.agent.secret_refs).toStrictEqual(secretRefs);
  });

  it("skips an unparseable repo string", () => {
    const { payload, skipped } = draftToPreflightPayload(repoDraft({ value: "not a repo" }));
    expect(payload).toBeUndefined();
    expect(skipped).toBe("Repository must be owner/repo");
  });

  it("skips an invalid subfolder instead of silently dropping it", () => {
    const { payload, skipped } = draftToPreflightPayload(
      repoDraft({ subfolder: "agents/../secrets" }),
    );
    expect(payload).toBeUndefined();
    expect(skipped).toBe("Subfolder must be a relative path inside the repository");
  });
});

describe("draftToPreflightPayload — platform", () => {
  const platformDraft = (over = {}) => ({
    kind: "platform",
    agentType: "voice",
    provider: "vapi",
    agentId: "asst_1",
    ...over,
  });

  it("maps vapi to assistant_id and drops source", () => {
    const { payload } = draftToPreflightPayload(platformDraft());
    expect(payload.source).toBeUndefined();
    expect(payload.agent).toStrictEqual({
      connector: "vapi",
      mode: "connect_only",
      config: { assistant_id: "asst_1" },
      secret_refs: {},
    });
    expect(payload.metadata.name).toBe("asst_1");
  });

  it("emits agent.call_direction when the panel collected one (inert backend-side)", () => {
    const { payload } = draftToPreflightPayload(platformDraft({ callDirection: "outbound" }));
    expect(payload.agent.call_direction).toBe("outbound");
  });

  it("omits call_direction when the draft has none", () => {
    const { payload } = draftToPreflightPayload(platformDraft());
    expect(payload.agent.call_direction).toBeUndefined();
  });

  it("maps retell to agent_id", () => {
    const retell = draftToPreflightPayload(platformDraft({ provider: "retell" })).payload;
    expect(retell.agent.connector).toBe("retell");
    expect(retell.agent.config).toStrictEqual({ agent_id: "asst_1" });
  });

  it("maps livekit to agent_name, livekit_url and the pasted prompt, without a phone number", () => {
    const { payload } = draftToPreflightPayload(
      platformDraft({
        provider: "livekit",
        agentId: "returns-agent",
        livekitUrl: " wss://demo.livekit.cloud ",
        prompt: " You handle returns. ",
        contact: { mode: "web", agentSpeaksFirst: true, countryCode: "+1", number: "4155550100" },
      }),
    );
    expect(payload.agent.connector).toBe("livekit");
    expect(payload.agent.mode).toBe("connect_only");
    expect(payload.agent.config).toStrictEqual({
      agent_name: "returns-agent",
      livekit_url: "wss://demo.livekit.cloud",
      target_system_prompt: "You handle returns.",
      inbound: true,
      target_speaks_first: true,
    });
  });

  it("maps livekit in phone mode to the number and prompt only, always inbound", () => {
    const { payload } = draftToPreflightPayload(
      platformDraft({
        provider: "livekit",
        agentId: undefined,
        agentMode: "prompt",
        prompt: " You handle returns. ",
        callDirection: "outbound",
        contact: {
          mode: "phone",
          inboundCalls: false,
          agentSpeaksFirst: true,
          countryCode: "+1",
          number: "4155550100",
        },
      }),
    );
    expect(payload.agent).toStrictEqual({
      connector: "livekit",
      mode: "connect_only",
      config: {
        phone_number: "+14155550100",
        target_system_prompt: "You handle returns.",
        inbound: true,
        target_speaks_first: true,
      },
      secret_refs: {},
      call_direction: "inbound",
    });
    expect(payload.metadata.name).toBe("phone-agent");
  });

  it("skips a livekit draft that has no system prompt", () => {
    const result = draftToPreflightPayload(
      platformDraft({ provider: "livekit", agentId: "returns-agent", prompt: "  " }),
    );
    expect(result).toStrictEqual({ skipped: "LiveKit needs the agent's system prompt" });
  });

  const phoneDraft = (contact) =>
    platformDraft({
      provider: "other",
      agentType: "voice",
      prompt: "You are a helpful phone agent.",
      contact,
    });

  it("preserves the complete Others system prompt", () => {
    const prompt = `You are the complete phone agent.\n${"Keep this rule verbatim.\n".repeat(100)}`;
    expect(prompt.length).toBeGreaterThan(310);

    const { payload } = draftToPreflightPayload({
      ...phoneDraft({ countryCode: "+1", number: "4155550100" }),
      prompt,
    });

    expect(payload.agent.config.target_system_prompt).toBe(prompt.trim());
  });

  it("prefixes a national number with the selected dial code", () => {
    // India +91 with a national number that happens to begin with 91 must not
    // be mistaken for an already-international number.
    const { payload } = draftToPreflightPayload(
      phoneDraft({ countryCode: "+91", number: "9123456789" }),
    );
    expect(payload.agent.config.phone_number).toBe("+919123456789");
  });

  it("keeps an already-international (+ prefixed) number as written", () => {
    const { payload } = draftToPreflightPayload(
      phoneDraft({ countryCode: "+1", number: "+919123456789" }),
    );
    expect(payload.agent.config.phone_number).toBe("+919123456789");
  });

  it("drops the national trunk 0 once a dial code is applied", () => {
    const uk = draftToPreflightPayload(phoneDraft({ countryCode: "+44", number: "07911 123456" }));
    expect(uk.payload.agent.config.phone_number).toBe("+447911123456");
    const india = draftToPreflightPayload(phoneDraft({ countryCode: "+91", number: "09123456789" }));
    expect(india.payload.agent.config.phone_number).toBe("+919123456789");
  });

  it("keeps Italy's leading 0, which stays in international form", () => {
    const { payload } = draftToPreflightPayload(
      phoneDraft({ countryCode: "+39", number: "06 1234 5678" }),
    );
    expect(payload.agent.config.phone_number).toBe("+390612345678");
  });

  it("sends an Others phone call as inbound even when the toggle says outbound", () => {
    const { payload } = draftToPreflightPayload({
      ...phoneDraft({
        mode: "phone",
        countryCode: "+1",
        number: "4155550100",
        inboundCalls: false,
        agentSpeaksFirst: true,
      }),
      callDirection: "outbound",
    });
    expect(payload.agent.config.inbound).toBe(true);
    expect(payload.agent.config.target_speaks_first).toBe(true);
    expect(payload.agent.call_direction).toBe("inbound");
  });

  describe.each(["vapi", "retell"])("%s phone drafts", (provider) => {
    const contact = { mode: "phone", countryCode: "+1", number: "4155550100", agentSpeaksFirst: false };

    it.each([
      ["call direction", { callDirection: "outbound", contact }],
      ["contact setting", { contact: { ...contact, inboundCalls: false } }],
    ])("refuses the saved outbound %s without changing the draft", (_, fields) => {
      const draft = platformDraft({ provider, ...fields });
      const original = structuredClone(draft);
      expect(draftToPreflightPayload(draft)).toStrictEqual({
        skipped: "The platform can only call your agent's number. Outbound phone tests aren't supported. Switch this draft to inbound or use Web.",
      });
      expect(draft).toStrictEqual(original);
    });

    it("builds an inbound payload for a new phone draft", () => {
      const { payload } = draftToPreflightPayload(platformDraft({ provider, contact }));
      expect(payload.agent).toMatchObject({
        connector: provider,
        call_direction: "inbound",
        config: { phone_number: "+14155550100", inbound: true, target_speaks_first: false },
      });
    });
  });

  it("skips a provider outside the connector enum", () => {
    const { payload, skipped } = draftToPreflightPayload(platformDraft({ provider: "bland" }));
    expect(payload).toBeUndefined();
    expect(skipped).toMatch(/bland/);
  });

  it("carries an exchanged credential reference into agent.secret_refs", () => {
    const secretRefs = {
      VAPI_API_KEY: {
        manager: "platform-vault",
        key: "harness-vapi_api_key-abc",
        version: "1",
        purpose: "target_provider",
      },
    };
    const { payload } = draftToPreflightPayload(
      platformDraft({ secret_refs: secretRefs }),
    );
    expect(payload.agent.secret_refs).toStrictEqual(secretRefs);
  });
});

describe("code build entry selection", () => {
  it.each([
    repoDraft({ subfolder: "agents" }),
    { kind: "upload", archive_artifact_id: "art_1" },
  ])("sends the picked entry of a $kind source as metadata.agent_entry", (source) => {
    const result = draftToPreflightPayload({ ...source, entry: "agents/billing.py" });
    expect(result.skipped).toBeUndefined();
    expect(result.payload.metadata.agent_entry).toBe("agents/billing.py");
  });

  it.each([repoDraft(), { kind: "upload", archive_artifact_id: "art_1" }])(
    "leaves agent_entry out of a $kind source with no picked entry",
    (source) => {
      const result = draftToPreflightPayload({ ...source, entry: "" });
      expect(result.skipped).toBeUndefined();
      expect(result.payload.metadata).not.toHaveProperty("agent_entry");
    },
  );

  const twoFound = [
    { name: "support", subfolder: "agents", entry: "agents/support.py" },
    { name: "billing", subfolder: "agents", entry: "agents/billing.py" },
  ];

  it.each([
    repoDraft({ subfolder: "agents" }),
    { kind: "upload", archive_artifact_id: "art_1" },
  ])(
    "sends the picked one of two found agents on a $kind source, not the first",
    (source) => {
      const [support, billing] = twoFound;
      const result = draftToPreflightPayload({
        ...source,
        entry: billing.entry,
      });

      expect(result.skipped).toBeUndefined();
      expect(result.payload.metadata.agent_entry).toBe("agents/billing.py");
      expect(result.payload.metadata.agent_entry).not.toBe(support.entry);
    },
  );

  it.each([
    repoDraft({ subfolder: "agents" }),
    { kind: "upload", archive_artifact_id: "art_1" },
  ])(
    "builds either of two found agents on a $kind source without refusing",
    (source) => {
      const sent = twoFound.map((agent) => {
        const result = draftToPreflightPayload({
          ...source,
          entry: agent.entry,
        });
        expect(result.skipped).toBeUndefined();
        return result.payload.metadata.agent_entry;
      });

      expect(sent).toEqual(["agents/support.py", "agents/billing.py"]);
    },
  );
});

describe("draftToPreflightPayload — upload", () => {
  it("allows a whole-source upload without an entry selection", () => {
    const { payload, skipped } = draftToPreflightPayload({
      kind: "upload",
      archive_artifact_id: "art_1",
      entry: "",
    });
    expect(skipped).toBeUndefined();
    expect(payload.source).toStrictEqual({ kind: "archive", archive_artifact_id: "art_1" });
  });

  it("maps an uploaded archive to source.kind archive", () => {
    const { payload, skipped } = draftToPreflightPayload({
      kind: "upload",
      archive_artifact_id: "art_1",
      entry: "agent.py",
      files: [{ name: "agent.py" }],
    });
    expect(skipped).toBeUndefined();
    expect(payload.source).toStrictEqual({ kind: "archive", archive_artifact_id: "art_1" });
    expect(payload.agent).toStrictEqual({ connector: "auto", config: {}, secret_refs: {} });
  });

  it("skips an upload draft without an archive id", () => {
    const { payload, skipped } = draftToPreflightPayload({
      kind: "upload",
      files: [{ name: "agent.py" }],
    });
    expect(payload).toBeUndefined();
    expect(skipped).toBe("Code upload preflight needs the uploaded archive");
  });

  it("carries exchanged credential refs into agent.secret_refs", () => {
    const secretRefs = { STRIPE_KEY: "secret-value://ref-3" };
    const { payload } = draftToPreflightPayload({
      kind: "upload",
      archive_artifact_id: "art_1",
      entry: "agent.py",
      files: [{ name: "agent.py" }],
      secret_refs: secretRefs,
    });
    expect(payload.agent.secret_refs).toStrictEqual(secretRefs);
  });
});

describe("environmentNameFor", () => {
  it("names a repo by its last path segment", () => {
    expect(environmentNameFor(repoDraft())).toBe("support-bot");
    expect(
      environmentNameFor(repoDraft({ value: "https://github.com/acme/support-bot/tree/release" })),
    ).toBe("support-bot");
  });

  it("names a platform draft by its agent id", () => {
    expect(environmentNameFor({ kind: "platform", provider: "vapi", agentId: "asst_1" })).toBe(
      "asst_1",
    );
  });

  it("names an upload draft by its folder, then entry, then first file", () => {
    // The uploaded folder wins over anything inside it.
    expect(
      environmentNameFor({ kind: "upload", folderName: "ride-voice-agent", entry: "agent.py", files: [{ name: "requirements.txt" }] }),
    ).toBe("ride-voice-agent");
    // Fallbacks when there's no folder name.
    expect(environmentNameFor({ kind: "upload", entry: "agent.py", files: [] })).toBe("agent.py");
    expect(environmentNameFor({ kind: "upload", entry: "", files: [{ name: "main.py" }] })).toBe(
      "main.py",
    );
  });

  it("falls back to agent", () => {
    expect(environmentNameFor(null)).toBe("agent");
    expect(environmentNameFor({ kind: "mystery" })).toBe("agent");
  });
});

describe("draftToPreflightPayload — parallelism ceiling", () => {
  // HarnessRuntimeSerializer rejects "voice parallelism must not exceed
  // cpu_units" for livekit, vapi, retell, phone and auto — and every repo /
  // upload source is "auto". The payload never sends cpu_units, so the value
  // that applies is the serializer default of 4 (Daytona has no fixed_resources;
  // E2B's ALK_E2B_TEMPLATE_CPU_UNITS also defaults to 4). Anything above that
  // is a guaranteed 400.
  const runtimeFor = (parallelism) =>
    draftToPreflightPayload(repoDraft({ parallelism })).payload.runtime;

  it("clamps a requested parallelism to the backend's cpu_units", () => {
    expect(runtimeFor(8).parallelism).toBe(4);
  });

  it("passes a request at or under the ceiling through unchanged", () => {
    expect(runtimeFor(4).parallelism).toBe(4);
    expect(runtimeFor(2).parallelism).toBe(2);
  });

  it("omits runtime entirely for a single world", () => {
    expect(runtimeFor(1)).toBeUndefined();
  });
});

describe("draftToPreflightPayload — observability choice", () => {
  const uploadDraft = (over = {}) => ({
    kind: "upload",
    archive_artifact_id: "5b0c7a7e-2f7e-4c55-9a1f-1f3c2b8d9e10",
    folderName: "agent",
    files: [{ name: "agent.py" }],
    ...over,
  });
  const platformDraft = (over = {}) => ({
    kind: "platform",
    provider: "vapi",
    agentId: "asst_1",
    ...over,
  });

  it("sends metadata.observability_enabled true for a repo draft that asked for it", () => {
    const { payload } = draftToPreflightPayload(repoDraft({ observabilityEnabled: true }));
    expect(payload.metadata.observability_enabled).toBe(true);
  });

  it("sends metadata.observability_enabled true for an upload draft that asked for it", () => {
    const { payload } = draftToPreflightPayload(uploadDraft({ observabilityEnabled: true }));
    expect(payload.metadata.observability_enabled).toBe(true);
  });

  it("sends no key when the repo or upload draft did not ask, or left it unset", () => {
    [repoDraft, uploadDraft].forEach((make) => {
      [{ observabilityEnabled: false }, {}].forEach((over) => {
        const { payload } = draftToPreflightPayload(make(over));
        expect("observability_enabled" in payload.metadata).toBe(false);
      });
    });
  });

  it("sends no key for any value other than boolean true", () => {
    const { payload } = draftToPreflightPayload(repoDraft({ observabilityEnabled: "true" }));
    expect("observability_enabled" in payload.metadata).toBe(false);
  });

  it("a platform draft with observabilityEnabled true sends no key", () => {
    const { payload } = draftToPreflightPayload(platformDraft({ observabilityEnabled: true }));
    expect("observability_enabled" in payload.metadata).toBe(false);
  });

  // The client checks every request body against the generated contract before
  // sending it outside production; a body it refuses never leaves the browser.
  describe.each([
    ["create", "/simulate/api/harness-jobs/"],
    ["preflight", "/simulate/api/harness-jobs/preflight/"],
  ])("the %s request contract", (_name, template) => {
    it.each([
      ["a repo draft", repoDraft],
      ["an upload draft", uploadDraft],
    ])("accepts the body of %s that asked for observability", (_label, make) => {
      const { payload } = draftToPreflightPayload(make({ observabilityEnabled: true }));
      expect(payload.metadata).toHaveProperty("observability_enabled", true);

      const result = validateContractedRequestConfig({
        url: apiPath(template),
        method: "post",
        data: payload,
      });

      expect(result.skipped).toBeUndefined();
      expect(result.endpoint).toBeDefined();
      expect(result.error).toBeUndefined();
      expect(result.ok).toBe(true);
    });
  });
});

describe("draftToPreflightPayload — cua_endpoint", () => {
  it("maps remote CUA endpoint drafts for browser and desktop surfaces and enforces https", () => {
    expect(
      draftToPreflightPayload({
        kind: "cua_endpoint",
        endpoint: "http://agent.example.com/turn",
        surface: "browser",
      }),
    ).toEqual({ skipped: "Remote CUA endpoint must use https://" });

    const cuaSecretRef = {
      manager: "platform-vault",
      key: "harness-cua_endpoint_token-abc",
      version: "1",
      purpose: "target_provider",
    };
    const browser = draftToPreflightPayload({
      kind: "cua_endpoint",
      endpoint: "https://agent.customer.example.com/turn",
      surface: "browser",
      secret_refs: { CUA_ENDPOINT_TOKEN: cuaSecretRef },
    }).payload;
    expect(browser.source).toEqual({
      kind: "remote",
      endpoint: "https://agent.customer.example.com/turn",
    });
    expect(browser.agent).toEqual({
      connector: "cua_endpoint",
      config: {},
      secret_refs: { CUA_ENDPOINT_TOKEN: cuaSecretRef },
    });
    expect(browser.metadata.surface_works_by).toBe("page");
    expect(browser.metadata.desktop_environment).toBeUndefined();
    expect(browser.metadata.name).toBe("agent.customer.example.com");

    const desktop = draftToPreflightPayload({
      kind: "cua_endpoint",
      displayName: "Ops Desktop Agent",
      endpoint: "https://cua.partner-ai.io:8443/v1/turn",
      surface: "desktop",
    }).payload;
    expect(desktop.metadata.name).toBe("Ops Desktop Agent");
    expect(desktop.metadata.surface_works_by).toBe("screen");
    expect(desktop.metadata.desktop_environment).toEqual({ width: 1280, height: 800 });

    for (const template of [
      "/simulate/api/harness-jobs/",
      "/simulate/api/harness-jobs/preflight/",
    ]) {
      for (const candidate of [browser, desktop]) {
        const result = validateContractedRequestConfig({
          url: apiPath(template),
          method: "post",
          data: candidate,
        });
        expect(result.skipped).toBeUndefined();
        expect(result.error).toBeUndefined();
        expect(result.ok).toBe(true);
      }
    }
  });
});

describe("response contracts — preflight and agent scan", () => {
  it("accepts warn preflight responses with verdict, issues, missing_env_prompt, prebuild_gate, and credentials.verdict", () => {
    const result = validateContractedResponse({
      config: { url: apiPath("/simulate/api/harness-jobs/preflight/"), method: "post" },
      status: 200,
      data: {
        ready_to_submit: true,
        state: "connected",
        verdict: "warn",
        warnings: [
          {
            code: "missing_env_values",
            message: "Missing OPENAI_API_KEY.",
            fix_suggestion: "Add OPENAI_API_KEY below.",
            evidence: ["OPENAI_API_KEY"],
          },
        ],
        blocks: [],
        info_notes: [
          {
            code: "dynamic_tools_or_prompt",
            message: "Dynamic tools.",
            fix_suggestion: "",
            evidence: [],
          },
        ],
        missing_env_prompt: {
          required: ["OPENAI_API_KEY"],
          either_or_groups: [],
          optional: ["LOG_LEVEL"],
          all_required: ["OPENAI_API_KEY"],
          all_optional: ["LOG_LEVEL"],
        },
        prebuild_gate: {
          verdict: "warn",
          should_start_sandbox: true,
          agent_found: true,
          entrypoints: ["agent.py"],
          framework: "langgraph",
          framework_version: null,
          secondary_frameworks: [],
          tools: [{ name: "search", file: "agent.py" }],
          tool_names: ["search"],
          prompt: {
            has_prompt: true,
            text: "You are helpful.",
            prompt_text: "You are helpful.",
            files: [],
            prompt_files: [],
            prompt_source: "inline",
            evidence: [],
            confidence: "high",
          },
          env_vars: {
            required: ["OPENAI_API_KEY"],
            optional: [],
            either_or_groups: [],
            all_names: ["OPENAI_API_KEY"],
            evidence: {},
            confidence: "high",
          },
          run_mode: "http",
          install_command: "pip install -r requirements.txt",
          install_family: "pip",
          start_command: "python agent.py",
          confidence: { overall: "high" },
          evidence: ["agent.py:1"],
          suggested_subfolders: [],
          source_stats: {
            total_files: 3,
            total_bytes: 512,
            code_or_config_files: 2,
            skipped_oversized_files: 0,
            subfolder: "",
          },
          estimated_compute_saved: {
            sandbox_skipped: false,
            sandbox_seconds: 0,
            estimated_credits: 0,
          },
          elapsed_ms: 12.5,
        },
        checks: [
          {
            id: "credentials_present",
            label: "Required credentials",
            status: "warn",
            detail: "Missing OPENAI_API_KEY",
            missing: ["OPENAI_API_KEY"],
            fix: "Add OPENAI_API_KEY",
            reason_code: "missing_env_values",
          },
        ],
        credentials: {
          scanned_files: 3,
          detected_connectors: [],
          requirements: [],
          credential_choices: [],
          probe: [],
          verdict: "warn",
        },
        parallelism_enabled: false,
        effective_parallelism: 1,
        resource_profile: null,
        snapshot: {},
        rejected: [],
        credential_files: [],
      },
    });

    expect(result.skipped).toBeUndefined();
    expect(result.error).toBeUndefined();
    expect(result.ok).toBe(true);
  });

  it("accepts agent scan responses with null tools and tools_counted=false", () => {
    const result = validateContractedResponse({
      config: {
        url: apiPath("/simulate/agents/scan/{scan_id}/", {
          scan_id: "11111111-1111-4111-8111-111111111111",
        }),
        method: "get",
      },
      status: 200,
      data: {
        id: "11111111-1111-4111-8111-111111111111",
        status: "found",
        kind: "github",
        repository: "acme/omega",
        ref: "main",
        commit_sha: "a".repeat(40),
        agents: [
          {
            name: "omega",
            subfolder: "",
            entry: "agent.py",
            entry_options: [{ path: "agent.py", reason: "picked" }],
            framework: { name: "other", version: null, label: "Omega" },
            confidence: "high",
            evidence: ["agent.py"],
            env_names: [],
            required_env_names: [],
            required_env_choices: [],
            estimates: { tools: null, prompt_files: 1, tools_counted: false },
            connected_agent_id: null,
          },
        ],
        truncated: false,
        error: null,
        failure: null,
      },
    });

    expect(result.skipped).toBeUndefined();
    expect(result.error).toBeUndefined();
    expect(result.ok).toBe(true);
  });
});

describe("draftToPreflightPayload — hosted platform execution modes", () => {
  it.each([
    ["vapi", "voice", "assistant_id"],
    ["retell", "voice", "agent_id"],
    ["retell_chat", "chat", "agent_id"],
  ])(
    "maps %s provider_import with GitHub source and optional webhook routing, and validates against OpenAPI",
    (provider, agentType, idKey) => {
      const { payload } = draftToPreflightPayload({
        kind: "platform",
        agentType,
        provider,
        executionMode: "provider_import",
        agentId: "target_123",
        repoUrl: "https://github.com/acme/tool-server/tree/release",
        repoSubfolder: "services/tools",
        repoVisibility: "private",
        repoInstallationId: "9988",
        toolPath: "/provider/tools",
        eventPath: "/provider/events",
        publicCapability: "tools_api",
        ...(agentType === "voice"
          ? {
              callDirection: "inbound",
              contact: { mode: "web", inboundCalls: true, agentSpeaksFirst: true },
            }
          : {}),
      });

      expect(payload.source).toStrictEqual({
        kind: "github",
        repository: "acme/tool-server",
        ref: "release",
        subfolder: "services/tools",
        visibility: "private",
        installation_id: "9988",
      });
      expect(payload.agent).toStrictEqual({
        connector: provider,
        mode: "provider_import",
        config: {
          [idKey]: "target_123",
          tool_path: "/provider/tools",
          event_path: "/provider/events",
          public_capability: "tools_api",
          ...(agentType === "voice" ? { inbound: true, target_speaks_first: true } : {}),
        },
        secret_refs: {},
        ...(agentType === "voice" ? { call_direction: "inbound" } : {}),
      });

      for (const template of [
        "/simulate/api/harness-jobs/",
        "/simulate/api/harness-jobs/preflight/",
      ]) {
        const result = validateContractedRequestConfig({
          url: apiPath(template),
          method: "post",
          data: payload,
        });
        expect(result.error).toBeUndefined();
        expect(result.ok).toBe(true);
      }
    },
  );

  it.each(["vapi", "retell"])(
    "maps %s environment_backed with GitHub source, omits assistant/agent ID, and validates against OpenAPI",
    (provider) => {
      const { payload } = draftToPreflightPayload({
        kind: "platform",
        agentType: "voice",
        provider,
        executionMode: "environment_backed",
        repoUrl: "https://github.com/acme/voice-agent",
        repoRef: "main",
        lifecycleManifest: "config/alk.yaml",
        callDirection: "inbound",
        contact: { mode: "web", inboundCalls: true, agentSpeaksFirst: false },
      });

      expect(payload.metadata.name).toBe("voice-agent");
      expect(payload.source).toStrictEqual({
        kind: "github",
        repository: "acme/voice-agent",
        ref: "main",
        visibility: "public",
      });
      expect(payload.agent).toStrictEqual({
        connector: provider,
        mode: "environment_backed",
        config: {
          lifecycle_manifest: "config/alk.yaml",
          inbound: true,
          target_speaks_first: false,
        },
        secret_refs: {},
        call_direction: "inbound",
      });
      expect(payload.agent.config).not.toHaveProperty("assistant_id");
      expect(payload.agent.config).not.toHaveProperty("agent_id");

      for (const template of [
        "/simulate/api/harness-jobs/",
        "/simulate/api/harness-jobs/preflight/",
      ]) {
        const result = validateContractedRequestConfig({
          url: apiPath(template),
          method: "post",
          data: payload,
        });
        expect(result.error).toBeUndefined();
        expect(result.ok).toBe(true);
      }
    },
  );

  it("skips unsupported connector/mode combinations, missing repos, phone mode on repo modes, and invalid paths", () => {
    expect(
      draftToPreflightPayload({
        kind: "platform",
        provider: "retell_chat",
        executionMode: "environment_backed",
        repoUrl: "acme/repo",
      }),
    ).toEqual({ skipped: "retell_chat does not support environment_backed mode" });

    expect(
      draftToPreflightPayload({
        kind: "platform",
        provider: "livekit",
        executionMode: "provider_import",
        repoUrl: "acme/repo",
      }),
    ).toEqual({ skipped: "livekit does not support provider_import mode" });

    expect(
      draftToPreflightPayload({
        kind: "platform",
        provider: "other",
        executionMode: "provider_import",
        repoUrl: "acme/repo",
      }),
    ).toEqual({ skipped: "phone does not support provider_import mode" });

    expect(
      draftToPreflightPayload({
        kind: "platform",
        provider: "vapi",
        executionMode: "provider_import",
        agentId: "asst_1",
      }),
    ).toEqual({ skipped: "Repository must be owner/repo or a GitHub URL" });

    expect(
      draftToPreflightPayload({
        kind: "platform",
        provider: "vapi",
        executionMode: "provider_import",
        agentId: "asst_1",
        repoUrl: "acme/repo",
        contact: { mode: "phone", countryCode: "+1", number: "4155550100" },
      }),
    ).toEqual({ skipped: "Phone simulation is supported only in Connect only mode" });

    expect(
      draftToPreflightPayload({
        kind: "platform",
        provider: "retell",
        executionMode: "provider_import",
        agentId: "ag_1",
        repoUrl: "acme/repo",
        toolPath: "/provider/../admin",
      }),
    ).toEqual({ skipped: "tool_path must be an absolute safe URL path" });

    expect(
      draftToPreflightPayload({
        kind: "platform",
        provider: "retell",
        executionMode: "provider_import",
        agentId: "ag_1",
        repoUrl: "acme/repo",
        publicCapability: "Tools-API",
      }),
    ).toEqual({ skipped: "public_capability must be a lowercase identifier" });

    expect(
      draftToPreflightPayload({
        kind: "platform",
        provider: "vapi",
        executionMode: "environment_backed",
        repoUrl: "acme/repo",
        lifecycleManifest: "/etc/alk.yaml",
      }),
    ).toEqual({ skipped: "Lifecycle manifest must be repository-relative" });
  });
});
