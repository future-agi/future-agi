// Runs the real mixpanel-browser library (not mocked) with the app's own
// Mixpanel set-up and decodes the requests it sends, so the properties the
// library adds itself are checked too. Pages whose address carries a
// credential send no events, the library's URL properties ($current_url,
// $referrer, $initial_referrer) are never sent, and the first referrer is
// never stored.
import {
  afterAll,
  afterEach,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";

const sent = vi.hoisted(() => {
  vi.stubEnv("VITE_MIXPANEL_TOKEN", "synthetic-project-token");
  vi.stubEnv("VITE_MIXPANEL_HOST", "http://127.0.0.1:9");
  vi.useFakeTimers({
    toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval"],
  });

  const requests = [];
  // Stands in for the browser's XMLHttpRequest: records each request and
  // answers it with success.
  class RecordingXMLHttpRequest {
    constructor() {
      this.withCredentials = false;
      this.readyState = 0;
      this.status = 0;
      this.responseText = "";
      this.headers = {};
    }

    open(method, url) {
      this.method = method;
      this.url = url;
    }

    setRequestHeader(name, value) {
      this.headers[name] = value;
    }

    send(body) {
      requests.push({ method: this.method, url: this.url, body });
      this.readyState = 4;
      this.status = 200;
      this.responseText = "1";
      setTimeout(() => this.onreadystatechange?.(), 0);
    }

    abort() {}
  }
  window.XMLHttpRequest = RecordingXMLHttpRequest;

  // The page was opened from a verification link, so the library stores that
  // link as the first referrer when it starts.
  const page = {
    referrer: `${window.location.origin}/auth/jwt/verify/synthetic-user-7c1d/SYNTHETIC-LINK-CODE-2f9e`,
  };
  Object.defineProperty(document, "referrer", {
    configurable: true,
    get: () => page.referrer,
  });
  return { requests, page };
});

import mixpanel from "mixpanel-browser";
import { Events } from "../EventNames";
import { identifyUser, trackError, trackEvent } from "../mixpanel";
import { runPromptEventFields } from "src/sections/develop-detail/RunPrompt/runPromptEventFields";

const ORIGIN = window.location.origin;
const USER = "synthetic-user-7c1d";
const CODE = "SYNTHETIC-LINK-CODE-2f9e";
const SSO_VALUE = "SYNTHETIC-SSO-VALUE-81b4";
const PROMPT_TEXT = "SYNTHETIC PROMPT TEXT 5d02";
const SUPPORT_ACCESS = "SYNTHETIC-ACCESS-VALUE-6a13";
const SUPPORT_REFRESH = "SYNTHETIC-REFRESH-VALUE-9e40";
const SCHEMA_TEXT = "SYNTHETIC SCHEMA FIELD 77c1";

const TOKEN_ROUTES = [
  [`/auth/jwt/verify/${USER}/${CODE}`, "/auth/jwt/verify/:uuid/:token"],
  [
    `/auth/jwt/invitation/accept/${USER}/${CODE}`,
    "/auth/jwt/invitation/accept/:uuid/:token",
  ],
  [
    `/auth/jwt/invitation/set-password/${USER}/${CODE}`,
    "/auth/jwt/invitation/set-password/:uuid/:token",
  ],
];
const SIGN_IN_LANDING = `/dashboard/develop?sso_token=${SSO_VALUE}&is_new_user=true&tab=all`;

const URL_PROPERTIES = ["$current_url", "$referrer", "$initial_referrer"];

const expectNoUrlProperties = (properties) => {
  URL_PROPERTIES.forEach((name) => expect(properties).not.toHaveProperty(name));
};

const decodeRequest = ({ body }) => {
  const encoded = decodeURIComponent(String(body).replace(/^data=/, ""));
  const bytes = Uint8Array.from(atob(encoded), (char) => char.charCodeAt(0));
  return JSON.parse(new TextDecoder().decode(bytes));
};

// Lets the library's request queues send what they hold, then returns every
// request sent since the last call, decoded, by endpoint.
const flushSentRequests = async () => {
  await vi.advanceTimersByTimeAsync(11000);
  const requests = sent.requests.map((request) => ({
    url: request.url,
    items: [decodeRequest(request)].flat(),
  }));
  sent.requests.length = 0;
  return requests;
};

const eventsIn = (requests) =>
  requests
    .filter((request) => request.url.includes("/track"))
    .flatMap((request) => request.items);

const flushSentEvents = async () =>
  (await flushSentRequests())
    .filter((request) => request.url.includes("/track"))
    .flatMap((request) => request.items);

const sentEvent = (events, name) => {
  const matching = events.filter((event) => event.event === name);
  expect(matching).toHaveLength(1);
  return matching[0];
};

const visit = (path, referringUrl = "") => {
  window.history.replaceState({}, "", path);
  sent.page.referrer = referringUrl;
};

describe("properties sent by mixpanel-browser", () => {
  beforeEach(async () => {
    await flushSentEvents();
  });

  afterEach(() => {
    visit("/");
  });

  afterAll(() => {
    vi.useRealTimers();
    vi.unstubAllEnvs();
  });

  it.each(TOKEN_ROUTES)(
    "sends no trackEvent or trackError event from %s",
    async (path) => {
      visit(path, `${ORIGIN}${path}`);

      trackEvent("Synthetic page event", { count: 1 });
      trackError({ error: "synthetic failure" });

      const requests = await flushSentRequests();
      expect(eventsIn(requests)).toEqual([]);
      expect(JSON.stringify(requests)).not.toContain(CODE);
      expect(JSON.stringify(requests)).not.toContain(USER);
    },
  );

  it.each(TOKEN_ROUTES)(
    "keeps the link code of %s out of the next page's events",
    async (path) => {
      visit("/dashboard/develop", `${ORIGIN}${path}`);

      trackEvent("Synthetic page event", { count: 1 });

      const { properties } = sentEvent(
        await flushSentEvents(),
        "Synthetic page event",
      );
      expect(properties.count).toBe(1);
      expectNoUrlProperties(properties);
      expect(JSON.stringify(properties)).not.toContain(CODE);
      expect(JSON.stringify(properties)).not.toContain(USER);
    },
  );

  it("sends nothing from a sign-in landing, and no sign-in parameters afterwards", async () => {
    visit(SIGN_IN_LANDING, `${ORIGIN}${SIGN_IN_LANDING}`);

    trackEvent("Synthetic landing event", { count: 2 });
    trackError({ error: "synthetic failure" });

    expect(await flushSentEvents()).toEqual([]);

    visit("/dashboard/develop", `${ORIGIN}${SIGN_IN_LANDING}`);
    trackEvent("Synthetic page after sign-in", { count: 2 });

    const { properties } = sentEvent(
      await flushSentEvents(),
      "Synthetic page after sign-in",
    );
    expectNoUrlProperties(properties);
    expect(JSON.stringify(properties)).not.toContain(SSO_VALUE);
    expect(JSON.stringify(properties)).not.toContain("is_new_user");
  });

  it("names a client error by the route pattern when the caller passes the page URL", async () => {
    visit("/dashboard/develop");

    trackError(
      { error: "synthetic failure" },
      `${ORIGIN}/auth/jwt/verify/${USER}/${CODE}?sso_token=${SSO_VALUE}`,
    );

    const events = await flushSentEvents();
    sentEvent(events, `Client Error : ${ORIGIN}/auth/jwt/verify/:uuid/:token`);
    expect(JSON.stringify(events)).not.toContain(CODE);
    expect(JSON.stringify(events)).not.toContain(SSO_VALUE);
  });

  it("sends an ordinary page's events without the URL properties", async () => {
    const path = "/dashboard/develop/dataset-1?tab=data&page=2";
    visit(path, "https://docs.example.test/guide?step=3");

    trackEvent("Synthetic ordinary event", { count: 3 });
    trackError({ error: "synthetic failure" });

    const events = await flushSentEvents();
    for (const name of [
      "Synthetic ordinary event",
      "Client Error : /dashboard/develop/dataset-1",
    ]) {
      const { properties } = sentEvent(events, name);
      expectNoUrlProperties(properties);
    }
  });

  it("never stores the first referrer, so the link the page was opened from is not sent later", async () => {
    // The page was opened from a verification link (see the set-up above).
    expect(mixpanel.get_property("$initial_referrer")).toBeUndefined();

    visit("/dashboard/develop", "");
    trackEvent("Synthetic later event", { count: 4 });

    const { properties } = sentEvent(
      await flushSentEvents(),
      "Synthetic later event",
    );
    expectNoUrlProperties(properties);
    expect(JSON.stringify(properties)).not.toContain(CODE);
  });

  it("leaves sign-in parameters, link codes and the page address out of the identify event and profile updates", async () => {
    visit(SIGN_IN_LANDING);

    identifyUser({ id: "synthetic-user-id-1", email: "user@example.test" });

    const requests = await flushSentRequests();
    const events = requests
      .filter((request) => request.url.includes("/track"))
      .flatMap((request) => request.items);
    const profileUpdates = requests.filter((request) =>
      request.url.includes("/engage"),
    );
    expect(profileUpdates.length).toBeGreaterThan(0);
    // No first referrer is stored, so none is set on the profile.
    expect(JSON.stringify(profileUpdates)).not.toContain("$initial_referrer");
    expect(JSON.stringify(profileUpdates)).not.toContain(CODE);
    const { properties } = sentEvent(events, "$identify");
    expectNoUrlProperties(properties);
    expect(JSON.stringify(requests)).not.toContain(SSO_VALUE);
    expect(JSON.stringify(requests)).not.toContain(CODE);
  });

  it("sends nothing from a page whose campaign value holds a link code", async () => {
    const campaign = encodeURIComponent(`${ORIGIN}/shared/${CODE}`);
    visit(`/auth/jwt/login?utm_campaign=${campaign}`);

    trackEvent("Synthetic campaign event", { count: 5 });

    const requests = await flushSentRequests();
    expect(eventsIn(requests)).toEqual([]);
    expect(JSON.stringify(requests)).not.toContain(CODE);
  });

  it("cleans sign-in parameters from campaign values the library adds to events", async () => {
    const campaign = encodeURIComponent(
      `${ORIGIN}/dashboard/develop?saml_code=${SSO_VALUE}&tab=all`,
    );
    visit(`/auth/jwt/login?utm_campaign=${campaign}`);

    trackEvent("Synthetic campaign event", { count: 5 });

    const requests = await flushSentRequests();
    const { properties } = sentEvent(
      eventsIn(requests),
      "Synthetic campaign event",
    );
    expect(properties.utm_campaign).toBe(`${ORIGIN}/dashboard/develop?tab=all`);
    expect(JSON.stringify(requests)).not.toContain(SSO_VALUE);
    // The library keeps campaign values as super properties; later cases
    // start without it.
    mixpanel.unregister("utm_campaign");
  });

  it.each([
    "userPromptEntered",
    "GeneratePromptClicked",
    "promptEdited",
    "generatedPromptApplied",
    "runPromptInitiated",
    "improvePromptApplied",
    "improvementScopeEntered",
    "improvePromptClicked",
  ])(
    "sends nothing for the prompt drawer event %s, which has no event name",
    async (name) => {
      expect(Events[name]).toBeUndefined();

      trackEvent(Events[name], {
        form_fields: { statement: PROMPT_TEXT, newPrompt: PROMPT_TEXT },
      });

      expect(await flushSentEvents()).toEqual([]);
    },
  );

  it("sends the dataset run-prompt event without the prompt text", async () => {
    visit("/dashboard/develop/dataset-1");

    trackEvent(Events.datasetRunpromptRunClicked, {
      id: "dataset-1",
      prompt_template: [PROMPT_TEXT],
      model_name: "synthetic-model",
    });

    const { properties } = sentEvent(
      await flushSentEvents(),
      Events.datasetRunpromptRunClicked,
    );
    expect(properties.id).toBe("dataset-1");
    expect(properties.model_name).toBe("synthetic-model");
    expect(JSON.stringify(properties)).not.toContain(PROMPT_TEXT);
  });
  it("sends no error from the support sign-in page, and leaves access and refresh out of everything sent", async () => {
    const supportPage = `/sos?access=${SUPPORT_ACCESS}&refresh=${SUPPORT_REFRESH}`;
    visit(supportPage, `${ORIGIN}${supportPage}`);

    identifyUser({ id: "synthetic-user-id-2", email: "support@example.test" });
    trackError({ error: "synthetic failure" });

    const requests = await flushSentRequests();
    expect(
      eventsIn(requests).filter((event) =>
        String(event.event).startsWith("Client Error"),
      ),
    ).toEqual([]);
    expect(JSON.stringify(requests)).not.toContain(SUPPORT_ACCESS);
    expect(JSON.stringify(requests)).not.toContain(SUPPORT_REFRESH);

    visit("/dashboard/develop", `${ORIGIN}${supportPage}`);
    trackEvent("Synthetic page after support sign-in", { count: 6 });
    const later = sentEvent(
      await flushSentEvents(),
      "Synthetic page after support sign-in",
    );
    expectNoUrlProperties(later.properties);
    expect(JSON.stringify(later)).not.toContain(SUPPORT_ACCESS);
    expect(JSON.stringify(later)).not.toContain(SUPPORT_REFRESH);
  });

  it.each([
    "/dashboard/gateway/logs?request_id=req-synthetic-01&page=2",
    "/dashboard/settings/user-management?access=read",
    "/dashboard/develop?code=python&state=open",
  ])("sends events from the ordinary page %s", async (path) => {
    visit(path, `${ORIGIN}${path}`);

    trackEvent("Synthetic ordinary filter event", { count: 7 });

    const { properties } = sentEvent(
      await flushSentEvents(),
      "Synthetic ordinary filter event",
    );
    expect(properties.count).toBe(7);
    expectNoUrlProperties(properties);
  });

  it("leaves request_id, code and state out of what the authorization page sends", async () => {
    visit(
      `/mcp/authorize?request_id=${CODE}&state=${CODE}&client_id=synthetic-client`,
    );

    trackEvent("Synthetic authorize event", { count: 8 });

    const { properties } = sentEvent(
      await flushSentEvents(),
      "Synthetic authorize event",
    );
    expectNoUrlProperties(properties);
    expect(JSON.stringify(properties)).not.toContain(CODE);
  });

  it("sends text values that are not URLs, and profile names, unchanged", async () => {
    visit("/dashboard/develop");

    identifyUser({
      id: "synthetic-user-id-3",
      email: "member@example.test",
      organization: { id: "synthetic-org-1", name: "shared/platform" },
    });
    trackEvent("Synthetic team event", {
      team: "shared/platform",
      label: "Synthetic Org ?is_new_user=1",
      sign_in_label: "Synthetic Org ?sso_token=1",
    });

    const requests = await flushSentRequests();
    const { properties } = sentEvent(
      eventsIn(requests),
      "Synthetic team event",
    );
    expect(properties.team).toBe("shared/platform");
    expect(properties.label).toBe("Synthetic Org ?is_new_user=1");
    // A credential parameter is redacted in any text, URL or not.
    expect(properties.sign_in_label).toBe(
      "Synthetic Org ?sso_token=auth-secret-redacted",
    );
    const orgNames = requests
      .filter((request) => request.url.includes("/engage"))
      .flatMap((request) => request.items)
      .map((item) => item.$set_once?.["Org Name"])
      .filter(Boolean);
    expect(orgNames).toEqual(["shared/platform"]);
  });

  it("sends the run-prompt settings, tool ids and saved schema id, not the schema", async () => {
    visit("/dashboard/develop/dataset-1");

    trackEvent(
      Events.datasetRunpromptRunClicked,
      runPromptEventFields("dataset-1", {
        dataset_id: "dataset-1",
        name: "Synthetic column",
        config: {
          model: "synthetic-model",
          concurrency: 5,
          messages: [
            { role: "user", content: [{ type: "text", text: PROMPT_TEXT }] },
          ],
          tools: ["tool-1", "tool-2"],
          tool_choice: "auto",
          response_format: {
            id: "schema-1",
            name: "Synthetic schema",
            description: SCHEMA_TEXT,
            schema: { type: "object", properties: { [SCHEMA_TEXT]: {} } },
          },
          run_prompt_config: {
            model_type: "llm",
            temperature: 0.2,
            top_p: 1,
            max_tokens: 256,
            presence_penalty: 0,
          },
        },
      }),
    );

    const { properties } = sentEvent(
      await flushSentEvents(),
      Events.datasetRunpromptRunClicked,
    );
    expect(properties.tools_config).toEqual({
      toolChoice: "auto",
      tools: ["tool-1", "tool-2"],
    });
    expect(properties.model_options).toEqual({
      maxTokens: 256,
      presencePenalty: 0,
      temperature: 0.2,
      topP: 1,
      responseFormat: "json_schema",
      responseSchemaId: "schema-1",
    });
    expect(JSON.stringify(properties)).not.toContain(SCHEMA_TEXT);
    expect(JSON.stringify(properties)).not.toContain(PROMPT_TEXT);
  });
});
