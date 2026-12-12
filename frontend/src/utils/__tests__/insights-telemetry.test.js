import {
  afterAll,
  afterEach,
  beforeAll,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import {
  INSIGHTS_API_PREFIXES,
  failClosed,
  insightsRouteName,
  insightsSelector,
  insightsUrlPrivacyIntegration,
  isInsightsApi,
  isInsightsContext,
  isInsightsPage,
  scrubInsightsBreadcrumb,
  scrubInsightsEvent,
  scrubInsightsRecordingEvent,
  scrubInsightsSpan,
  stripQuery,
} from "../insights-telemetry";

// Distinctive fixtures that must never reach Sentry from an Insights page.
const title = "zzAcmePricingObjectionsQq";
const split = "zzSplitLabelQq";
const splitJson = JSON.stringify({ model: "gpt-x", label: split });
const runQuery = `?run=r1&split=${encodeURIComponent(splitJson)}`;
const askRun = `/dashboard/observe/p1/ask${runQuery}`;
const app = "https://app.example.invalid";
const api = "https://api.example.invalid";

const visit = (path) => window.history.replaceState(null, "", path);
afterEach(() => visit("/"));

// A fixed clock, so a Replay frame can be made before or after the last time
// an Insights page was open.
const NOW = Date.parse("2026-06-01T12:00:00.000Z");
beforeAll(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
});
afterAll(() => vi.useRealTimers());

const leaks = (value, ...secrets) =>
  secrets.some((secret) => JSON.stringify(value).includes(secret));

function element(tag, attributes) {
  const node = document.createElement(tag);
  Object.entries(attributes).forEach(([key, value]) =>
    node.setAttribute(key, value),
  );
  return node;
}

describe("Insights pages and APIs", () => {
  it.each([
    "/dashboard/insights",
    "/dashboard/insights/",
    "/dashboard/topics/p1?view=map",
    "/dashboard/topics/p1/changes/e1",
    "/dashboard/Insights/p1/ASK",
    "/dashboard/insights/p1/reports/",
    "/dashboard/insights/p1/topics/failures/t1",
    "/dashboard/observe/p1/ask",
    "/dashboard/observe/p1/ask/?run=r1#chart",
    "/dashboard/observe/p1/Insights/",
    "/Dashboard/Observe/P1/INSIGHTS",
    "/dashboard/%69nsights/p1/ask",
    `${app}/dashboard/observe/p1/ask${runQuery}`,
  ])("treats %s as an Insights page", (path) => {
    expect(isInsightsPage(path)).toBe(true);
  });

  it.each([
    "/dashboard/observe/p1/llm-tracing",
    "/dashboard/observe/p1/insightsx",
    "/dashboard/observe/insights",
    "/dashboard/insightsx",
    "/dashboard/tasks",
    "/tracer/insights/configs/",
    "/",
    "",
    undefined,
    42,
  ])("does not treat %s as an Insights page", (path) => {
    expect(isInsightsPage(path)).toBe(false);
  });

  it("reads the pathname of a location", () => {
    expect(isInsightsPage({ pathname: "/dashboard/observe/p1/ask/" })).toBe(
      true,
    );
  });

  it("pins private analysis API namespaces", () => {
    expect(INSIGHTS_API_PREFIXES).toEqual([
      "/tracer/insights/",
      "/tracer/internal/insights/",
      "/tracer/instant-eval/",
      "/tracer/why/",
      "/tracer/topics/",
    ]);
  });

  it.each([
    `${api}/tracer/insights/configs/?x=1`,
    "/tracer/insights/runs/r1/units/",
    "/tracer/internal/insights/evidence/quotes",
    `GET ${api}/tracer/instant-eval/summary/?split=${split}`,
    "/tracer/instant-eval",
    "/tracer/why/behaviour/",
    "/tracer/why.json",
    "/TRACER/Insights/draft/",
    `${api}/api/tracer/instant-eval/rows/`,
  ])("treats %s as an Insights API", (url) => {
    expect(isInsightsApi(url)).toBe(true);
  });

  it.each([
    "/tracer/eval-task/list_eval_tasks/?name=x",
    "/tracer/insightsx/",
    "/tracer/trace/?next=/tracer/why/",
    "/dashboard/insights/p1/ask",
    null,
  ])("does not treat %s as an Insights API", (url) => {
    expect(isInsightsApi(url)).toBe(false);
  });

  it("counts the current Insights page or an Insights API as context", () => {
    visit("/dashboard/tasks");
    expect(isInsightsContext("/tracer/eval-task/")).toBe(false);
    expect(isInsightsContext("/tracer/why/events/")).toBe(true);
    visit("/dashboard/insights/p1/reports");
    expect(isInsightsContext("/tracer/eval-task/")).toBe(true);
  });

  it.each([
    ["/dashboard/insights", "/dashboard/insights"],
    [
      "/dashboard/topics/p1/topic/want/refunds",
      "/dashboard/topics/:observeId/topic/:lens/:topicId",
    ],
    [
      "/dashboard/topics/p1/changes/e1",
      "/dashboard/topics/:observeId/changes/:explanationId",
    ],
    ["/dashboard/insights/ask", "/dashboard/insights/ask"],
    ["/dashboard/insights/p1/ask/", "/dashboard/insights/:observeId/ask"],
    [
      "/dashboard/insights/p1/topics/failures/t1",
      "/dashboard/insights/:observeId/topics/:lens/:topicId",
    ],
    [
      "/dashboard/insights/p1/reports/why/e1",
      "/dashboard/insights/:observeId/reports/*",
    ],
    ["/dashboard/observe/p1/ask", "/dashboard/observe/:observeId/ask"],
    [
      "/Dashboard/Observe/p1/Insights",
      "/dashboard/observe/:observeId/insights",
    ],
  ])("names %s by its route %s", (path, name) => {
    expect(insightsRouteName(path)).toBe(name);
  });
});

describe("stripQuery", () => {
  it.each([
    [`/tracer/insights/runs/?split=${split}`, "/tracer/insights/runs/"],
    [`https://[broken/?split=${split}`, "https://[broken/"],
    [`/a#chart?split=${split}`, "/a"],
    [`?split=${split}`, ""],
    ["/plain/path", "/plain/path"],
  ])("cuts %s by string", (value, expected) => {
    expect(stripQuery(value)).toBe(expected);
  });

  it.each([null, undefined, 42, { url: `/x?split=${split}` }])(
    "returns a placeholder for the non-string %s",
    (value) => {
      expect(stripQuery(value)).toBe("[unparsed]");
    },
  );
});

describe("insightsSelector", () => {
  it("keeps the tag and test id of an element", () => {
    const button = element("button", {
      "aria-label": title,
      title,
      class: "MuiButton-root",
      "data-testid": "ask-run",
    });
    expect(insightsSelector(button)).toBe('button[data-testid="ask-run"]');
    expect(insightsSelector(element("th", { title }))).toBe("th");
  });

  it("reads a Replay node record", () => {
    expect(
      insightsSelector({
        tagName: "th",
        attributes: { title, "data-testid": "grid-header" },
      }),
    ).toBe('th[data-testid="grid-header"]');
  });

  it.each([
    [`div.MuiBox-root > button.MuiButton-root[title="${title}"]`, "button"],
    [
      `div#root > th[data-testid="grid-header"][title="${title}"]`,
      'th[data-testid="grid-header"]',
    ],
    // A separator inside a quoted value does not start an element.
    [`div > span[title="a > ${title}"]`, "span"],
    // Only a test id written straight after the tag is a key attribute.
    [`div > span[title="x"][data-testid="${title}"]`, "span"],
    [`div > ${title}`, "element"],
    ["", "element"],
  ])("reduces the selector %s to %s", (selector, expected) => {
    expect(insightsSelector(selector)).toBe(expected);
  });
});

describe("breadcrumbs (beforeBreadcrumb)", () => {
  const click = {
    category: "ui.click",
    message: `div.MuiStack-root > button.MuiButton-root[aria-label="${title}"][title="${title}"]`,
    timestamp: 1,
  };

  it("keeps only tag and test id of a click on an Insights page", () => {
    visit("/dashboard/insights/p1/reports");
    const target = element("button", {
      "aria-label": title,
      title,
      "data-testid": "ask-run",
    });
    const result = scrubInsightsBreadcrumb(click, { event: { target } });
    expect(result).toEqual({
      ...click,
      message: 'button[data-testid="ask-run"]',
    });
    expect(scrubInsightsBreadcrumb(click).message).toBe("button");
  });

  it("leaves a click on another page unchanged", () => {
    visit("/dashboard/observe/p1/llm-tracing");
    expect(scrubInsightsBreadcrumb(click)).toEqual(click);
  });

  it("cuts the query of a fetch to an Insights API from any page", () => {
    visit("/dashboard/observe/p1/llm-tracing");
    const fetch = {
      category: "fetch",
      type: "http",
      data: {
        method: "GET",
        url: `${api}/tracer/instant-eval/summary/?split=${split}`,
        status_code: 200,
      },
    };
    expect(scrubInsightsBreadcrumb(fetch)).toEqual({
      ...fetch,
      data: { ...fetch.data, url: `${api}/tracer/instant-eval/summary/` },
    });
    const other = {
      ...fetch,
      data: { ...fetch.data, url: `${api}/tracer/trace/?q=1` },
    };
    expect(scrubInsightsBreadcrumb(other)).toEqual(other);
  });

  it("cuts data.url of a debug breadcrumb on an Insights page", () => {
    visit(askRun);
    const result = scrubInsightsBreadcrumb({
      level: "debug",
      message: "DEBUG: API Error:",
      data: {
        status: 500,
        url: `/tracer/eval-task/list_eval_tasks/?name=${title}`,
      },
    });
    expect(result.data).toEqual({
      status: 500,
      url: "/tracer/eval-task/list_eval_tasks/",
    });
  });

  it("cuts URLs in console arguments and messages on an Insights page", () => {
    visit(askRun);
    const result = scrubInsightsBreadcrumb({
      category: "console",
      level: "log",
      message: `DEBUG: API Error: /tracer/eval-task/?name=${title} failed`,
      data: {
        logger: "console",
        arguments: [
          "DEBUG:",
          `${api}/tracer/eval-task/?name=${title}`,
          { status: 500, url: `/x?name=${title}`, params: { name: title } },
          new Error(`Request to /x?name=${title} failed`),
        ],
      },
    });
    expect(leaks(result, title)).toBe(false);
    expect(result.message).toBe("DEBUG: API Error: /tracer/eval-task/ failed");
    expect(result.data.arguments[1]).toBe(`${api}/tracer/eval-task/`);
  });

  it("cuts a navigation away from an Insights page", () => {
    visit("/dashboard/develop");
    const result = scrubInsightsBreadcrumb({
      category: "navigation",
      data: { from: askRun, to: "/dashboard/develop?keep=1" },
    });
    expect(result.data).toEqual({
      from: "/dashboard/observe/p1/ask",
      to: "/dashboard/develop?keep=1",
    });
  });
});

describe("Replay recording events (beforeAddRecordingEvent)", () => {
  const node = {
    id: 12,
    tagName: "th",
    textContent: title,
    attributes: {
      title,
      "aria-label": title,
      class: "MuiTableCell-root",
      "data-testid": "grid-header",
    },
  };
  // Replay times a frame in milliseconds and its breadcrumb in seconds.
  const domBreadcrumb = (category, extra = {}, time = NOW) => ({
    type: 5,
    timestamp: time,
    data: {
      tag: "breadcrumb",
      payload: {
        timestamp: time / 1000,
        type: "default",
        category,
        message: `div.MuiBox-root > th.MuiTableCell-root[title="${title}"]`,
        data: { nodeId: 12, node, ...extra },
      },
    },
  });

  it.each([
    ["ui.click", {}],
    ["ui.keyDown", { key: "Enter", metaKey: false }],
    ["ui.slowClickDetected", { url: `${app}${askRun}`, clickCount: 1 }],
    ["ui.multiClick", { url: `${app}${askRun}`, clickCount: 3 }],
  ])(
    "rebuilds a Replay %s breadcrumb on an Insights page",
    (category, extra) => {
      visit(askRun);
      const result = scrubInsightsRecordingEvent(
        domBreadcrumb(category, extra),
      );
      expect(leaks(result, title, split)).toBe(false);
      const { payload } = result.data;
      expect(payload.message).toBe('th[data-testid="grid-header"]');
      expect(payload.data.node).toEqual({
        id: 12,
        tagName: "th",
        textContent: "",
        attributes: {},
      });
      expect(payload.data.nodeId).toBe(12);
    },
  );

  it.each(["ui.slowClickDetected", "ui.multiClick"])(
    "rebuilds a Replay %s written after leaving the clicked Insights page",
    (category) => {
      visit(askRun);
      scrubInsightsRecordingEvent(domBreadcrumb("ui.click"));
      visit("/dashboard/develop");
      // Written later, with the click's time and the URL of the page now open.
      const result = scrubInsightsRecordingEvent(
        domBreadcrumb(category, {
          url: `${app}/dashboard/develop`,
          clickCount: 2,
        }),
      );
      expect(leaks(result, title)).toBe(false);
      const { payload } = result.data;
      expect(payload.message).toBe('th[data-testid="grid-header"]');
      expect(payload.data.node.attributes).toEqual({});
      expect(payload.data.url).toBe(`${app}/dashboard/develop`);
    },
  );

  it("leaves a Replay click on another page unchanged", () => {
    visit(askRun);
    scrubInsightsRecordingEvent(domBreadcrumb("ui.click"));
    visit("/dashboard/observe/p1/llm-tracing");
    // Made a second after the Insights page was last open.
    const event = domBreadcrumb("ui.click", {}, NOW + 1000);
    expect(scrubInsightsRecordingEvent(event)).toEqual(event);
  });

  it("cuts the navigation name and previous page", () => {
    visit(askRun);
    const result = scrubInsightsRecordingEvent({
      type: 5,
      timestamp: 1,
      data: {
        tag: "performanceSpan",
        payload: {
          op: "navigation.push",
          description: askRun,
          startTimestamp: 1,
          endTimestamp: 1,
          data: { previous: `/dashboard/insights/p1/ask${runQuery}` },
        },
      },
    });
    expect(leaks(result, split)).toBe(false);
    expect(result.data.payload.description).toBe("/dashboard/observe/p1/ask");
    expect(result.data.payload.data.previous).toBe(
      "/dashboard/insights/p1/ask",
    );
  });

  it("cuts the page href of a meta frame", () => {
    visit(askRun);
    const result = scrubInsightsRecordingEvent({
      type: 4,
      timestamp: 1,
      data: { href: `${app}${askRun}`, width: 1280, height: 720 },
    });
    expect(result).toEqual({
      type: 4,
      timestamp: 1,
      data: {
        href: `${app}/dashboard/observe/p1/ask`,
        width: 1280,
        height: 720,
      },
    });
  });

  it("cuts a network span to an Insights API from any page", () => {
    visit("/dashboard/tasks");
    const result = scrubInsightsRecordingEvent({
      type: 5,
      timestamp: 1,
      data: {
        tag: "performanceSpan",
        payload: {
          op: "resource.fetch",
          description: `${api}/tracer/instant-eval/summary/?split=${split}`,
          startTimestamp: 1,
          endTimestamp: 2,
          data: { method: "GET", statusCode: 200 },
        },
      },
    });
    expect(leaks(result, split)).toBe(false);
    expect(result.data.payload.data).toEqual({
      method: "GET",
      statusCode: 200,
    });
  });

  it("does not rewrite DOM snapshots", () => {
    visit(askRun);
    const snapshot = { type: 2, data: { node: { id: 1 } }, timestamp: 1 };
    expect(scrubInsightsRecordingEvent(snapshot)).toBe(snapshot);
  });
});

describe("events and transactions (beforeSend, beforeSendTransaction)", () => {
  it("cuts the request URL of an error on an Ask run", () => {
    visit(askRun);
    const result = scrubInsightsEvent({
      event_id: "1".repeat(32),
      exception: { values: [{ type: "TypeError", value: "boom" }] },
      request: {
        url: `${app}${askRun}`,
        headers: { "User-Agent": "agent", Referer: `${app}${askRun}` },
      },
    });
    expect(leaks(result, split)).toBe(false);
    expect(result.request).toEqual({
      url: `${app}/dashboard/observe/p1/ask`,
      headers: {
        "User-Agent": "agent",
        Referer: `${app}/dashboard/observe/p1/ask`,
      },
    });
    expect(result.exception.values[0].value).toBe("boom");
  });

  it("names an Ask transaction by route and cuts its spans, after leaving the page", () => {
    visit("/dashboard/develop");
    const result = scrubInsightsEvent({
      type: "transaction",
      transaction: "/dashboard/observe/p1/ask",
      transaction_info: { source: "url" },
      request: { url: `${app}${askRun}` },
      contexts: {
        trace: {
          op: "navigation",
          data: {
            "lcp.element": `div > span.MuiTypography-root[title="${title}"]`,
            "cls.source.1": `div > p[title="${title}"]`,
            "lcp.url": `${app}/chart.png?split=${split}`,
          },
        },
      },
      spans: [
        {
          op: "http.client",
          description: `GET ${api}/tracer/instant-eval/summary/?split=${split}`,
          data: {
            url: `${api}/tracer/instant-eval/summary/?split=${split}`,
            "http.query": `?split=${split}`,
            "http.method": "GET",
          },
        },
        { op: "browser.request", description: `${app}${askRun}` },
      ],
    });
    expect(leaks(result, title, split)).toBe(false);
    expect(result.transaction).toBe("/dashboard/observe/:observeId/ask");
    expect(result.transaction_info).toEqual({ source: "route" });
    expect(result.contexts.trace.data["lcp.element"]).toBe("span");
    expect(result.contexts.trace.data["cls.source.1"]).toBe("p");
    expect(result.spans[0].data["http.query"]).toBe("");
    expect(result.spans[0].data["http.method"]).toBe("GET");
  });

  it("leaves an event from another page unchanged", () => {
    visit("/dashboard/develop");
    const event = {
      type: "transaction",
      transaction: "/dashboard/develop",
      request: { url: `${app}/dashboard/develop?keep=1` },
      spans: [{ op: "http.client", description: `GET ${api}/x/?keep=1` }],
      breadcrumbs: [{ category: "ui.click", message: 'button[title="x"]' }],
    };
    expect(scrubInsightsEvent(event)).toEqual(event);
  });
});

describe("spans (beforeSendSpan)", () => {
  it("cuts an http.client span to an Insights API, overwriting the query", () => {
    visit("/dashboard/tasks");
    const result = scrubInsightsSpan({
      op: "http.client",
      description: `GET ${api}/tracer/insights/runs/r1/units/?split=${split}`,
      data: {
        url: `${api}/tracer/insights/runs/r1/units/?split=${split}`,
        "http.query": `?split=${split}`,
        "http.fragment": "#top",
        "http.method": "GET",
        "server.address": "api.example.invalid",
      },
    });
    expect(result).toEqual({
      op: "http.client",
      description: `GET ${api}/tracer/insights/runs/r1/units/`,
      data: {
        url: `${api}/tracer/insights/runs/r1/units/`,
        "http.query": "",
        "http.fragment": "",
        "http.method": "GET",
        "server.address": "api.example.invalid",
      },
    });
  });

  it("reduces an INP span name and lcp.element on an Insights page", () => {
    visit("/dashboard/insights/p1/reports");
    const inp = scrubInsightsSpan({
      op: "ui.interaction.click",
      description: `div.MuiBox-root > th[data-testid="grid-header"][title="${title}"]`,
      data: { "sentry.op": "ui.interaction.click" },
    });
    expect(inp.description).toBe('th[data-testid="grid-header"]');
    const root = scrubInsightsSpan({
      op: "pageload",
      description: "/dashboard/insights/p1/reports",
      data: { "lcp.element": `div > img[alt="x"][title="${title}"]` },
    });
    expect(root.data["lcp.element"]).toBe("img");
    expect(leaks([inp, root], title)).toBe(false);
  });

  it("reduces an INP span sent after leaving its Insights page", () => {
    visit("/dashboard/develop");
    const result = scrubInsightsSpan({
      op: "ui.interaction.click",
      description: `div > button[aria-label="${title}"]`,
      data: { transaction: "/dashboard/observe/p1/insights" },
    });
    expect(result.description).toBe("button");
  });

  it("overwrites http.query of a root span instead of deleting it", () => {
    visit("/dashboard/develop");
    const result = scrubInsightsSpan({
      op: "pageload",
      description: "/dashboard/observe/p1/ask",
      data: { "http.query": runQuery, url: `${app}${askRun}` },
    });
    expect(result.data).toEqual({
      "http.query": "",
      url: `${app}/dashboard/observe/p1/ask`,
    });
  });

  it("returns a span from another page as it is", () => {
    visit("/dashboard/develop");
    const span = {
      op: "ui.interaction.click",
      description: 'button[title="x"]',
      data: { url: `${api}/x/?keep=1` },
    };
    expect(scrubInsightsSpan(span)).toBe(span);
  });
});

describe("Replay metadata (insightsUrlPrivacyIntegration)", () => {
  it("drops a replay segment that lists an Insights page", () => {
    visit("/dashboard/develop");
    const integration = insightsUrlPrivacyIntegration();
    expect(integration.name).toBe("InsightsUrlPrivacy");
    expect(
      integration.processEvent({
        type: "replay_event",
        urls: [`${app}/dashboard/develop?keep=1`, `${app}${askRun}`],
      }),
    ).toBe(null);
  });

  it("drops a replay segment sent while an Insights page is open", () => {
    visit(askRun);
    expect(
      insightsUrlPrivacyIntegration().processEvent({
        type: "replay_event",
        urls: [],
      }),
    ).toBe(null);
  });

  it("drops a replay segment whose only Insights page is its request URL", () => {
    visit("/dashboard/develop");
    expect(
      insightsUrlPrivacyIntegration().processEvent({
        type: "replay_event",
        urls: [],
        request: { url: `${app}${askRun}` },
      }),
    ).toBe(null);
  });

  it.each([`${app}/saml2_auth/acs/?SAMLResponse=example`, `${app}/saml2_auth`])(
    "drops a replay segment that lists the sign-in protocol page %s",
    (url) => {
      visit("/dashboard/develop");
      expect(
        insightsUrlPrivacyIntegration().processEvent({
          type: "replay_event",
          urls: [url],
        }),
      ).toBe(null);
    },
  );

  it("drops a replay segment sent while a sign-in protocol page is open", () => {
    visit("/saml2_auth/acs/");
    expect(
      insightsUrlPrivacyIntegration().processEvent({
        type: "replay_event",
        urls: [],
      }),
    ).toBe(null);
  });

  it("drops a replay segment it cannot read", () => {
    visit("/dashboard/develop");
    const unreadable = {
      type: "replay_event",
      get urls() {
        throw new Error("no urls");
      },
    };
    expect(insightsUrlPrivacyIntegration().processEvent(unreadable)).toBe(null);
  });

  it("keeps a replay segment from other pages, with its URLs as they were", () => {
    visit("/dashboard/develop");
    const result = insightsUrlPrivacyIntegration().processEvent({
      type: "replay_event",
      urls: [`${app}/dashboard/develop?keep=1`],
      request: { url: `${app}/dashboard/develop?keep=1` },
    });
    expect(result.urls).toEqual([`${app}/dashboard/develop?keep=1`]);
    expect(result.request.url).toBe(`${app}/dashboard/develop?keep=1`);
  });

  it("passes other events through", () => {
    visit(askRun);
    const event = { type: "transaction", transaction: "/x" };
    expect(insightsUrlPrivacyIntegration().processEvent(event)).toBe(event);
  });
});

describe("failure rules", () => {
  it("cuts an unparseable Insights API URL", () => {
    visit("/dashboard/tasks");
    const result = scrubInsightsSpan({
      op: "http.client",
      description: `GET https://[broken/tracer/insights/?split=${split}`,
      data: { url: `https://[broken/tracer/insights/?split=${split}` },
    });
    expect(result.description).toBe("GET https://[broken/tracer/insights/");
    expect(result.data.url).toBe("https://[broken/tracer/insights/");
  });

  it("returns a cut copy, never the input, when a scrubber throws", () => {
    const input = {
      category: "ui.click",
      message: `button[title="${title}"]`,
      data: { url: askRun, nested: { href: `${app}${askRun}` } },
    };
    const scrub = failClosed(() => {
      throw new Error("scrubber failed");
    });
    const result = scrub(input);
    expect(result).not.toBe(input);
    expect(result).toEqual({
      category: "ui.click",
      message: "[unparsed]",
      data: {
        url: "/dashboard/observe/p1/ask",
        nested: { href: `${app}/dashboard/observe/p1/ask` },
      },
    });
  });

  it("returns a cut copy when a field cannot be read", () => {
    visit("/dashboard/insights/p1/reports");
    const breadcrumb = { category: "ui.click", data: { url: askRun } };
    Object.defineProperty(breadcrumb, "message", {
      enumerable: true,
      get() {
        throw new Error("unreadable");
      },
    });
    expect(scrubInsightsBreadcrumb(breadcrumb)).toEqual({
      category: "ui.click",
      data: { url: "/dashboard/observe/p1/ask" },
      message: "[unparsed]",
    });
  });

  it("returns an object when a scrubber returns nothing", () => {
    const result = failClosed(() => null)({
      op: "http.client",
      description: `GET ${api}/tracer/why/?split=${split}`,
    });
    expect(result).toEqual({
      op: "http.client",
      description: `GET ${api}/tracer/why/`,
    });
  });

  it.each([null, undefined, "span", 42])(
    "returns an object for the non-object %s",
    (value) => {
      expect(scrubInsightsSpan(value)).toEqual({});
      expect(scrubInsightsEvent(value)).toEqual({});
      expect(scrubInsightsBreadcrumb(value)).toEqual({});
      expect(scrubInsightsRecordingEvent(value)).toEqual({});
    },
  );
});
