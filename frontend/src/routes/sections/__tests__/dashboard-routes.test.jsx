import { execFileSync } from "node:child_process";
import process from "node:process";
import { Suspense } from "react";
import {
  act,
  cleanup,
  configure,
  getConfig,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { CAPABILITIES_QUERY_KEY } from "src/hooks/useCapabilities";
import MetricsGate from "src/sections/derived-metrics/MetricsGate";
import {
  MemoryRouter,
  Navigate,
  Route,
  RouterProvider,
  Routes,
  createMemoryRouter,
  matchRoutes,
  useLocation,
} from "react-router-dom";
import { afterAll, afterEach, beforeAll, describe, expect, it } from "vitest";
import { paths } from "../../paths";

import CapabilityGate from "src/components/capability-gate";
import HarnessToEnvironment from "../../components/harness-to-environment";
import LegacyMetricsRedirect from "../../components/legacy_metrics_redirect";
import RoleProtection from "../../components/role-protection";
import { dashboardRoutes } from "../dashboard";
import InsightsHubGate from "src/sections/insights-hub/InsightsHubGate";
import ObserveToHub from "src/sections/insights-hub/ObserveToHub";
import InsightsHubLanding from "src/sections/insights-hub/InsightsHubLanding";

function findChildRoute(route, path) {
  return route?.children?.find((child) => child.path === path);
}

describe("dashboard route registry", () => {
  it("keeps the retained dashboard and metric list imports resolvable", () => {
    // Bundle in Node, not jsdom, so esbuild uses one typed-array realm. Keep
    // packages external: this checks local removal ordering, not vendor code.
    const output = execFileSync(
      process.execPath,
      [
        "--input-type=module",
        "-e",
        `import { build } from "esbuild";
        for (const entryPoint of [
          "src/sections/dashboards/DerivedMetricCardContext.jsx",
          "src/sections/derived-metrics/MetricList.jsx",
        ]) {
          await build({
            entryPoints: [entryPoint],
            bundle: true,
            write: false,
            packages: "external",
            logLevel: "silent",
          });
        }
        process.stdout.write("2 local dependency graphs resolved");`,
      ],
      {
        cwd: process.cwd(),
        encoding: "utf8",
        timeout: 10000,
      },
    );
    expect(output).toBe("2 local dependency graphs resolved");
  });

  it("keeps the model list/detail route family reachable", () => {
    const [dashboardRoute] = dashboardRoutes(null, null, { isCloud: true });
    const modelsRoute = findChildRoute(dashboardRoute, "models");
    const detailRoute = findChildRoute(modelsRoute, ":id");
    const datasetsRoute = findChildRoute(detailRoute, "datasets");
    const optimizeRoute = findChildRoute(detailRoute, "optimize");

    expect(modelsRoute).toBeTruthy();
    expect(modelsRoute.children.some((child) => child.index)).toBe(true);
    expect(detailRoute).toBeTruthy();
    expect(detailRoute.children.some((child) => child.index)).toBe(true);
    expect(findChildRoute(detailRoute, "performance")).toBeTruthy();
    expect(findChildRoute(detailRoute, "custom-metrics")).toBeTruthy();
    expect(findChildRoute(detailRoute, "report")).toBeTruthy();
    expect(findChildRoute(detailRoute, "config")).toBeTruthy();
    expect(datasetsRoute?.children.some((child) => child.index)).toBe(true);
    expect(findChildRoute(datasetsRoute, ":dataset")).toBeTruthy();
    expect(optimizeRoute?.children.some((child) => child.index)).toBe(true);
    expect(findChildRoute(optimizeRoute, ":optimizeId")).toBeTruthy();
  });

  // Enterprise, as Error Feed: without the capability the route shows the
  // upgrade gate instead of the page.
  it.each([
    ["ask", "instant_eval"],
    ["insights", "insights"],
  ])("gates the observe %s route on %s", (path, feature) => {
    const [dashboardRoute] = dashboardRoutes(null, null, { isCloud: false });
    const observeRoute = findChildRoute(dashboardRoute, "observe/:observeId");
    const element = findChildRoute(observeRoute, path)?.element;
    expect(element?.type).toBe(CapabilityGate);
    expect(element.props.feature).toBe(feature);
  });

  // With the Insights hub on, a project's Ask and Insights open the hub. The
  // redirect wraps the project page, so it runs before that page mounts.
  it("wraps the observe project page in the hub redirect", () => {
    const [dashboardRoute] = dashboardRoutes(null, null, { isCloud: false });
    const observeRoute = findChildRoute(dashboardRoute, "observe/:observeId");
    expect(observeRoute?.element?.type).toBe(ObserveToHub);
  });

  // A link somebody was sent opens the session, not the project's tabs.
  it("gives a session a page of its own beside the project page", () => {
    const [dashboardRoute] = dashboardRoutes(null, null, { isCloud: false });
    const address = paths.dashboard.observeSession("p-1", "s-1");
    expect(address).toBe("/dashboard/observe/p-1/session/s-1");
    expect(
      paths.dashboard.observeSession("p-1", "s-1", {
        traceId: "t-1",
        turn: 12,
      }),
    ).toBe(`${address}?trace=t-1&turn=12`);
    const matched = matchRoutes([dashboardRoute], address);
    expect(matched?.at(-1)?.route.path).toBe(
      "observe/:observeId/session/:sessionId",
    );
    expect(matched?.at(-1)?.params).toMatchObject({
      observeId: "p-1",
      sessionId: "s-1",
    });
  });

  // The Insights hub mounts the same pages in the same gates as Observe.
  it("puts every Insights hub route behind the hub flag gate", () => {
    const [dashboardRoute] = dashboardRoutes(null, null, { isCloud: false });
    const hubRoute = findChildRoute(dashboardRoute, "insights");
    expect(hubRoute?.element?.type).toBe(InsightsHubGate);
    expect(hubRoute.children.find((child) => child.index)?.element?.type).toBe(
      InsightsHubLanding,
    );
  });

  it.each([
    ["topics", "insights"],
    ["topics/:lens/:topicId", "insights"],
    ["ask", "instant_eval"],
    ["reports", "insights"],
  ])("gates the hub's %s tab on %s, as Observe does", (path, feature) => {
    const [dashboardRoute] = dashboardRoutes(null, null, { isCloud: false });
    const projectRoute = findChildRoute(
      findChildRoute(dashboardRoute, "insights"),
      ":observeId",
    );
    const element = findChildRoute(projectRoute, path)?.element;
    expect(element?.type).toBe(CapabilityGate);
    expect(element.props.feature).toBe(feature);
  });
});

describe("Insights hub routes", () => {
  const hubMatch = (url) => {
    const routes = [
      ...dashboardRoutes(null, null, { isCloud: true }),
      { path: "*" },
    ];
    return matchRoutes(routes, url)?.map((match) => match.route.path);
  };

  it.each(["topics", "ask", "reports"])(
    "matches /dashboard/insights/%s as the pick-a-project page, not a project",
    (tab) => {
      expect(hubMatch(`/dashboard/insights/${tab}`)).toEqual([
        "dashboard",
        "insights",
        tab,
      ]);
    },
  );

  it.each([
    [
      "/dashboard/insights/p1/ask",
      ["dashboard", "insights", ":observeId", "ask"],
    ],
    [
      "/dashboard/insights/p1/reports",
      ["dashboard", "insights", ":observeId", "reports"],
    ],
    ["/dashboard/insights/p1", ["dashboard", "insights", ":observeId"]],
    [
      "/dashboard/insights/p1/topics/short/t1",
      ["dashboard", "insights", ":observeId", "topics/:lens/:topicId"],
    ],
  ])("matches %s as a project's hub", (url, expected) => {
    expect(hubMatch(url)).toEqual(expected);
  });

  it("leaves the Observe project's Insights tab where it is", () => {
    expect(hubMatch("/dashboard/observe/p1/insights")).toEqual([
      "dashboard",
      "observe/:observeId",
      "insights",
    ]);
  });
});

// TH-8602: orgs created after the cutoff see only Environments in Simulate.
const RESTRICTED = {
  organization_role: "Owner",
  restrict_simulate_to_environments: true,
};
const UNRESTRICTED = {
  organization_role: "Owner",
  restrict_simulate_to_environments: false,
};
// A backend from before the flag existed leaves it out.
const WITHOUT_FLAG = { organization_role: "Owner" };

// The 404 catch-all lives beside the dashboard routes (routes/sections/index.jsx).
const CATCH_ALL = { path: "*" };

function leafRoute(user, url) {
  const routes = [...dashboardRoutes(user, null, { isCloud: true }), CATCH_ALL];
  const matches = matchRoutes(routes, url);
  return matches?.[matches.length - 1]?.route;
}

function redirectTarget(route) {
  return route?.element?.type === Navigate ? route.element.props.to : null;
}

const SIMULATE = "/dashboard/simulate";

const HIDDEN_SIMULATE_URLS = [
  // Agent Definition (its list link opens Connected agents for every org)
  `${SIMULATE}/agent-definitions/create-new-agent-definition`,
  `${SIMULATE}/agent-definitions/agent-1`,
  // Scenarios
  `${SIMULATE}/scenarios`,
  `${SIMULATE}/scenarios/create`,
  `${SIMULATE}/scenarios/scenario-1`,
  // Run Simulation
  `${SIMULATE}/test`,
  `${SIMULATE}/test/test-1`,
  `${SIMULATE}/test/test-1/runs`,
  `${SIMULATE}/test/test-1/call-logs`,
  `${SIMULATE}/test/test-1/analytics`,
  `${SIMULATE}/test/test-1/exec-1`,
  `${SIMULATE}/test/test-1/exec-1/call-details`,
  `${SIMULATE}/test/test-1/exec-1/performance`,
  `${SIMULATE}/test/test-1/exec-1/analytics`,
  `${SIMULATE}/test/test-1/exec-1/optimization_runs`,
  `${SIMULATE}/test/test-1/exec-1/opt-1`,
  `${SIMULATE}/test/test-1/exec-1/opt-1/trial-1`,
];

const ENVIRONMENT_URLS = [
  `${SIMULATE}/environments`,
  `${SIMULATE}/environments/env-1`,
  `${SIMULATE}/environments/env-1/runs/test-1/exec-1`,
  `${SIMULATE}/environments/env-1/runs/test-1/exec-1/call-details`,
  `${SIMULATE}/environments/env-1/runs/test-1/exec-1/performance`,
  `${SIMULATE}/environments/env-1/runs/test-1/exec-1/analytics`,
  `${SIMULATE}/environments/env-1/runs/test-1/exec-1/optimization_runs`,
];

// The Prebuilt list has its own route, so "templates" is never read as an
// :envId. A template has no page of its own: prebuilt environments are adopted
// from released environments, so a template URL is a 404, not an environment.
const TEMPLATE_ROUTES = [
  [`${SIMULATE}/environments/templates`, "environments/templates"],
];
const TEMPLATE_DETAIL_URL = `${SIMULATE}/environments/templates/template-1`;

const ALWAYS_REDIRECTED = [
  [SIMULATE, `${SIMULATE}/environments`],
  [`${SIMULATE}/harness`, `${SIMULATE}/environments`],
  [`${SIMULATE}/environments/build`, `${SIMULATE}/environments?tab=build`],
  [`${SIMULATE}/harness/new`, `${SIMULATE}/environments?tab=build`],
  [`${SIMULATE}/harness/job-1/old`, `${SIMULATE}/environments`],
  [`${SIMULATE}/simulator-agent`, `${SIMULATE}/environments`],
  [`${SIMULATE}/personas`, `${SIMULATE}/environments?tab=personas`],
  [`${SIMULATE}/agent-definitions`, "/dashboard/agents/connected"],
];

describe("Simulate routes for an org restricted to Environments", () => {
  it.each(HIDDEN_SIMULATE_URLS)("%s falls through to the 404", (url) => {
    expect(leafRoute(RESTRICTED, url)).toBe(CATCH_ALL);
  });

  it.each(ENVIRONMENT_URLS)("%s still renders", (url) => {
    expect(leafRoute(RESTRICTED, url)).not.toBe(CATCH_ALL);
  });
});

describe.each([
  ["an unrestricted org", UNRESTRICTED],
  ["a user-info without the flag", WITHOUT_FLAG],
])("Simulate routes for %s", (_label, user) => {
  it.each([...HIDDEN_SIMULATE_URLS, ...ENVIRONMENT_URLS])(
    "%s renders",
    (url) => {
      expect(leafRoute(user, url)).not.toBe(CATCH_ALL);
    },
  );
});

describe.each([
  ["restricted", RESTRICTED],
  ["unrestricted", UNRESTRICTED],
])("Simulate routes for every org (%s)", (_label, user) => {
  it.each(ALWAYS_REDIRECTED)("%s redirects to %s", (url, target) => {
    expect(redirectTarget(leafRoute(user, url))).toBe(target);
  });

  it.each(TEMPLATE_ROUTES)("%s opens the %s page", (url, path) => {
    const route = leafRoute(user, url);
    expect(route.path).toBe(path);
    expect(redirectTarget(route)).toBeNull();
  });

  it("a template URL is a 404, not read as an environment", () => {
    expect(leafRoute(user, TEMPLATE_DETAIL_URL)).toBe(CATCH_ALL);
  });

  it("an old harness job link opens that environment", () => {
    const route = leafRoute(user, `${SIMULATE}/harness/job-1`);
    expect(route.element.type).toBe(HarnessToEnvironment);
  });
});

describe("existing Evals and Tasks routes", () => {
  it.each([
    ["/dashboard/evaluations/create", "create"],
    ["/dashboard/evaluations/create/draft-id", "create/:draftId"],
    ["/dashboard/evaluations/existing-evaluator", ":evalId"],
    ["/dashboard/evaluations/usage", "usage"],
    ["/dashboard/evaluations/groups", "groups"],
    ["/dashboard/evaluations/groups/group-id", "groups/:id"],
    [
      "/dashboard/tasks/create?projectId=p&returnTo=%2Fdashboard%2Fobserve",
      "create",
    ],
    ["/dashboard/tasks/task-id", ":taskId"],
  ])("%s retains its static/detail destination", (url, path) => {
    expect(leafRoute(WITHOUT_FLAG, url).path).toBe(path);
  });
  it("no longer mounts Metrics under Evals", () => {
    const [dashboardRoute] = dashboardRoutes(WITHOUT_FLAG, null, {
      isCloud: true,
    });
    const evals = findChildRoute(dashboardRoute, "evaluations");
    expect(
      evals.children.some((route) => route.path?.startsWith("metrics")),
    ).toBe(false);
  });
});

// Every dashboard link Falcon's system prompts (PAGE_LINKS in
// futureagi/ee/falcon_ai/prompt_builder.py) ask the model to write, <..._id>
// standing for an id. test_prompt_builder.py checks that the prompts write
// exactly these links and that each one is listed here.
const FALCON_PROMPT_LINKS = [
  "/dashboard/develop/<dataset_id>",
  "/dashboard/develop/experiment/<experiment_id>",
  "/dashboard/workbench/create/<prompt_id>",
  "/dashboard/evaluations/<template_id>",
  "/dashboard/tasks/<task_id>",
  "/dashboard/observe/<project_id>",
  "/dashboard/observe/<project_id>/trace/<trace_id>",
  "/dashboard/observe/<project_id>/session/<session_id>",
  "/dashboard/error-feed/<cluster_id>",
  "/dashboard/dashboards/<dashboard_id>",
  "/dashboard/simulate/agent-definitions/<agent_id>",
  "/dashboard/simulate/environments/<environment_id>",
  "/dashboard/annotations/queues/<queue_id>",
  "/dashboard/knowledge/<knowledge_base_id>",
];

describe("Falcon-recommended dashboard links", () => {
  const DATASET_ID = "55555555-5555-4555-8555-555555555555";

  it.each(FALCON_PROMPT_LINKS)("serves %s", (link) => {
    const route = leafRoute(
      WITHOUT_FLAG,
      link.replaceAll(/<[a-z_]+>/g, DATASET_ID),
    );
    expect(route).toBeTruthy();
    expect(route).not.toBe(CATCH_ALL);
  });

  it("opens a dataset at /dashboard/develop/<id>", () => {
    const routes = [
      ...dashboardRoutes(WITHOUT_FLAG, null, { isCloud: true }),
      CATCH_ALL,
    ];
    const matches = matchRoutes(routes, `/dashboard/develop/${DATASET_ID}`);
    expect(matches.map((match) => match.route.path)).toEqual([
      "dashboard",
      "develop",
      ":dataset",
    ]);
    expect(matches.at(-1).params.dataset).toBe(DATASET_ID);
  });

  it("opens the trace list at /dashboard/observe", () => {
    const route = leafRoute(WITHOUT_FLAG, "/dashboard/observe");
    expect(route).not.toBe(CATCH_ALL);
    expect(route.index).toBe(true);
  });

  it("serves nothing at the old /dashboard/data/<id>, so it hits the 404", () => {
    expect(leafRoute(WITHOUT_FLAG, `/dashboard/data/${DATASET_ID}`)).toBe(
      CATCH_ALL,
    );
  });
});

// Exercise the production route entries and lazy page imports without mounting
// the unrelated authenticated dashboard shell and its network providers.
let metricsRouter;
let metricsQueryClient;
afterEach(() => {
  cleanup();
  metricsRouter?.dispose();
  metricsRouter = undefined;
  metricsQueryClient?.clear();
  metricsQueryClient = undefined;
});
function renderMetricsRoute(url, capabilities = { metrics_enabled: true }) {
  const [{ path, children }] = dashboardRoutes(WITHOUT_FLAG, null, {
    isCloud: true,
  });
  // Keep the production hook/query/provider path, with an explicit rollout
  // response rather than a global mock that would bypass MetricsGate.
  metricsQueryClient = new QueryClient();
  metricsQueryClient.setQueryData(CAPABILITIES_QUERY_KEY, {
    data: capabilities,
  });
  metricsRouter = createMemoryRouter(
    [
      { path: "/before-metrics", element: <div>Previous page</div> },
      { path: "/404", element: <div>Not found</div> },
      { path, children },
    ],
    { initialEntries: ["/before-metrics", url], initialIndex: 1 },
  );
  render(
    <QueryClientProvider client={metricsQueryClient}>
      <Suspense fallback={<div>Loading page</div>}>
        <RouterProvider router={metricsRouter} />
      </Suspense>
    </QueryClientProvider>,
  );
  return metricsRouter;
}

const METRIC_ID = "44444444-4444-4444-8444-444444444444";

describe("Metrics routes in Observe", () => {
  // These pages load their chunk on first render, which can take longer than
  // the default one-second wait on a busy shard.
  let asyncUtilTimeout;
  beforeAll(() => {
    asyncUtilTimeout = getConfig().asyncUtilTimeout;
    configure({ asyncUtilTimeout: 10000 });
  });
  afterAll(() => {
    configure({ asyncUtilTimeout });
  });

  it("defines canonical list, create, detail and edit path helpers", () => {
    expect(paths.dashboard.metrics.root).toBe("/dashboard/metrics");
    expect(paths.dashboard.metrics.new).toBe("/dashboard/metrics/new");
    expect(paths.dashboard.metrics.detail(METRIC_ID)).toBe(
      `/dashboard/metrics/${METRIC_ID}`,
    );
    expect(paths.dashboard.metrics.edit(METRIC_ID)).toBe(
      `/dashboard/metrics/${METRIC_ID}/edit`,
    );
    expect(paths.dashboard).not.toHaveProperty("evalMetrics");
  });

  it.each([
    ["/dashboard/metrics", undefined, "Metrics", undefined],
    ["/dashboard/metrics/new", "new", "New metric", undefined],
    [`/dashboard/metrics/${METRIC_ID}`, ":metricId", "Metric", METRIC_ID],
    [
      `/dashboard/metrics/${METRIC_ID}?tab=overview`,
      ":metricId",
      "Metric",
      METRIC_ID,
    ],
    [
      `/dashboard/metrics/${METRIC_ID}?tab=history`,
      ":metricId",
      "Metric",
      METRIC_ID,
    ],
    [
      `/dashboard/metrics/${METRIC_ID}?tab=definition`,
      ":metricId",
      "Metric",
      METRIC_ID,
    ],
    [
      `/dashboard/metrics/${METRIC_ID}/edit`,
      ":metricId/edit",
      "Edit metric",
      METRIC_ID,
    ],
  ])("%s renders its own page", async (url, path, heading, metricId) => {
    const route = leafRoute(WITHOUT_FLAG, url);
    expect(route.path).toBe(path);
    if (!path) expect(route.index).toBe(true);
    const router = renderMetricsRoute(url);
    expect(
      await screen.findByRole("heading", { name: heading }, { timeout: 5000 }),
    ).toBeInTheDocument();
    expect(router.state.matches.at(-1).params.metricId).toBe(metricId);
    expect(router.state.location.pathname + router.state.location.search).toBe(
      url,
    );
  });

  it("redirects the case-insensitive legacy route accepted by the router", async () => {
    const url = `/DASHBOARD/Derived-Metrics/${METRIC_ID}?metric=kept#x`;
    const route = leafRoute(WITHOUT_FLAG, url);
    expect(route.element.type).toBe(MetricsGate);
    expect(route.element.props.children.type).toBe(LegacyMetricsRedirect);
    const router = renderMetricsRoute(url);
    await waitFor(() =>
      expect(router.state.location).toMatchObject({
        pathname: `/dashboard/metrics/${METRIC_ID}`,
        search: "?metric=kept",
        hash: "#x",
      }),
    );
    expect(router.state.historyAction).toBe("REPLACE");
  });

  it.each([
    "",
    "/",
    "/new",
    `/${METRIC_ID}`,
    `/${METRIC_ID}/edit`,
    "/metric%20id/edit",
  ])(
    "legacy suffix '%s' replace-redirects, preserving search and hash",
    async (suffix) => {
      const search = `?metric=${METRIC_ID}&project=a%2Fb&project=second&tab=history&empty=`;
      const hash = "#x";
      const legacyUrl = `/dashboard/derived-metrics${suffix}${search}${hash}`;
      const route = leafRoute(WITHOUT_FLAG, legacyUrl);
      expect(route.element.type).toBe(MetricsGate);
      expect(route.element.props.children.type).toBe(LegacyMetricsRedirect);
      const router = renderMetricsRoute(legacyUrl);
      await waitFor(() =>
        expect(router.state.location).toMatchObject({
          pathname: `/dashboard/metrics${suffix}`,
          search,
          hash,
        }),
      );
      expect(router.state.historyAction).toBe("REPLACE");
      await act(async () => router.navigate(-1));
      expect(await screen.findByText("Previous page")).toBeInTheDocument();
      expect(router.state.location.pathname).toBe("/before-metrics");
    },
  );
});

describe.each([
  ["disabled", { metrics_enabled: false }],
  ["missing from an older capability response", {}],
])("Metrics routes when rollout is %s", (_label, capabilities) => {
  it.each([
    "/dashboard/metrics",
    "/dashboard/metrics/new",
    `/dashboard/metrics/${METRIC_ID}?tab=history`,
    `/dashboard/metrics/${METRIC_ID}/edit`,
    "/dashboard/derived-metrics",
    "/dashboard/derived-metrics/",
    "/dashboard/derived-metrics/new",
    `/dashboard/derived-metrics/${METRIC_ID}?metric=kept#x`,
    `/dashboard/derived-metrics/${METRIC_ID}/edit`,
    `/DASHBOARD/Derived-Metrics/${METRIC_ID}?metric=kept#x`,
  ])("%s replace-navigates to not found", async (url) => {
    const router = renderMetricsRoute(url, capabilities);
    expect(await screen.findByText("Not found")).toBeInTheDocument();
    expect(screen.queryByRole("heading")).not.toBeInTheDocument();
    expect(router.state.location).toMatchObject({
      pathname: "/404",
      search: "",
      hash: "",
    });
    expect(router.state.historyAction).toBe("REPLACE");
    await act(async () => router.navigate(-1));
    expect(await screen.findByText("Previous page")).toBeInTheDocument();
    expect(router.state.location.pathname).toBe("/before-metrics");
  });
});

describe("old Agent Definition link", () => {
  it("opens Connected agents, and keeps the old agent pages under it", () => {
    const [dashboardRoute] = dashboardRoutes(null, null, { isCloud: true });
    const simulate = findChildRoute(dashboardRoute, "simulate");
    const list = findChildRoute(simulate, "agent-definitions");
    expect(list.element.props.to).toBe("/dashboard/agents/connected");
    expect(list.element.props.replace).toBe(true);
    expect(
      findChildRoute(simulate, "agent-definitions/:agentDefinitionId"),
    ).toBeTruthy();
  });
});

describe("New agent", () => {
  it("opens the connect page under Agents, outside the tabs", () => {
    const [dashboardRoute] = dashboardRoutes(null, null, { isCloud: true });
    const agents = findChildRoute(dashboardRoute, "agents");
    expect(findChildRoute(agents, "connect")).toBeTruthy();
    expect(findChildRoute(agents.children[0], "connect")).toBeUndefined();
  });
});

// The change explainer is registered only while its flag is on (the Router
// passes useWhyExplainerRoute()); with it off its URLs reach the 404 as
// before the page existed.
describe("The change explainer route", () => {
  const URL = "/dashboard/insights/p1/reports/why/e1";
  const leaf = (options) => {
    const routes = [
      ...dashboardRoutes(null, null, { isCloud: true, ...options }),
      CATCH_ALL,
    ];
    const matches = matchRoutes(routes, URL);
    return matches?.[matches.length - 1]?.route;
  };

  it.each([
    ["off", { whyExplainer: false }],
    ["not passed", {}],
  ])("falls through to the 404 when the flag is %s", (_label, options) => {
    expect(leaf(options)).toBe(CATCH_ALL);
  });

  it("opens the explainer under Reports, in the Insights gate, when on", () => {
    const route = leaf({ whyExplainer: true });
    expect(route.path).toBe("reports/why/:explanationId");
    expect(route.element.type).toBe(CapabilityGate);
    expect(route.element.props.feature).toBe("insights");
    expect(paths.dashboard.insightsHub.why("p1", "e1")).toBe(URL);
  });

  it.each([
    ["off", { whyExplainer: false }],
    ["not passed", {}],
  ])("has no list of explanations when the flag is %s", (_label, options) => {
    const routes = [
      ...dashboardRoutes(null, null, { isCloud: true, ...options }),
      CATCH_ALL,
    ];
    const matches = matchRoutes(routes, "/dashboard/insights/p1/reports/why");
    expect(matches?.[matches.length - 1]?.route).toBe(CATCH_ALL);
  });

  it("opens the list of explanations under Reports, in the Insights gate, when on", () => {
    const routes = [
      ...dashboardRoutes(null, null, { isCloud: true, whyExplainer: true }),
      CATCH_ALL,
    ];
    const matches = matchRoutes(routes, "/dashboard/insights/p1/reports/why");
    const route = matches?.[matches.length - 1]?.route;
    expect(route.path).toBe("reports/why");
    expect(route.element.type).toBe(CapabilityGate);
    expect(route.element.props.feature).toBe("insights");
    expect(paths.dashboard.insightsHub.whyList("p1")).toBe(
      "/dashboard/insights/p1/reports/why",
    );
    // One explanation still opens its own page.
    expect(leaf({ whyExplainer: true }).path).toBe(
      "reports/why/:explanationId",
    );
  });

  it("leaves the Reports tab where it is when on", () => {
    const routes = [
      ...dashboardRoutes(null, null, { isCloud: true, whyExplainer: true }),
      CATCH_ALL,
    ];
    expect(
      matchRoutes(routes, "/dashboard/insights/p1/reports")?.map(
        (match) => match.route.path,
      ),
    ).toEqual(["dashboard", "insights", ":observeId", "reports"]);
  });
});

// The navbar hides Epochs without the capability; a direct URL must not reach
// the page either, and the gate names the feature, not its key.
describe("The Epochs page route", () => {
  const url = paths.dashboard.simulate.epochs;

  it("is gated on fix_my_agent", () => {
    const element = leafRoute(UNRESTRICTED, url)?.element;
    expect(element?.type).toBe(CapabilityGate);
    expect(element.props.feature).toBe("fix_my_agent");
  });

  it("shows the upgrade gate, not the page, without the capability", async () => {
    renderMetricsRoute(url, {
      features: { fix_my_agent: { allowed: false, reason_code: "plan" } },
    });
    expect(
      await screen.findByText("Epoch is not available on this deployment"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/fix_my_agent/)).not.toBeInTheDocument();
    expect(
      screen.queryByRole("heading", { name: "Epochs" }),
    ).not.toBeInTheDocument();
  });
});

describe("Settings AI Providers routes", () => {
  it("routes org and workspace settings ai-providers directly without redirecting to gateway providers", () => {
    const routes = dashboardRoutes(null, null, { isCloud: true });

    const orgMatches = matchRoutes(routes, "/dashboard/settings/ai-providers");
    const orgLeaf = orgMatches?.at(-1)?.route;
    expect(orgLeaf).toBeTruthy();
    expect(orgLeaf.path).toBe("ai-providers");
    expect(orgLeaf.element?.type).not.toBe(Navigate);
    expect(orgLeaf.element?.props?.to).not.toBe("/dashboard/gateway/providers");

    const wsMatches = matchRoutes(
      routes,
      "/dashboard/settings/workspace/ws-123/ai-providers",
    );
    const wsLeaf = wsMatches?.at(-1)?.route;
    expect(wsLeaf).toBeTruthy();
    expect(wsLeaf.path).toBe("ai-providers");
    expect(wsLeaf.element?.type).not.toBe(Navigate);
    expect(wsLeaf.element?.props?.to).not.toBe("/dashboard/gateway/providers");
  });
});

describe("Gateway billing redirect route", () => {
  it("redirects /dashboard/gateway/billing to /dashboard/settings/billing only when billing route is registered", () => {
    const cloudAdminRoutes = dashboardRoutes(null, null, { isCloud: true });
    const cloudAdminLeaf = matchRoutes(
      cloudAdminRoutes,
      "/dashboard/gateway/billing",
    )?.at(-1)?.route;
    expect(cloudAdminLeaf?.element?.props?.to).toBe(
      "/dashboard/settings/billing",
    );

    const standaloneRoutes = dashboardRoutes(null, null, { isCloud: false });
    const standaloneLeaf = matchRoutes(
      standaloneRoutes,
      "/dashboard/gateway/billing",
    )?.at(-1)?.route;
    expect(standaloneLeaf?.element?.props?.to).toBe("/dashboard/gateway");

    const cloudMemberRoutes = dashboardRoutes(
      {
        organization_role: "Member",
        default_workspace_role: "workspace_member",
      },
      "workspace_member",
      { isCloud: true },
    );
    const cloudMemberLeaf = matchRoutes(
      cloudMemberRoutes,
      "/dashboard/gateway/billing",
    )?.at(-1)?.route;
    expect(cloudMemberLeaf?.element?.props?.to).toBe("/dashboard/gateway");
  });
});

// Usage & Billing, open to everybody, links to these pages.
describe("Billing pages for a member without a billing role", () => {
  const settingsLeaf = (path, isCloud) =>
    matchRoutes(
      dashboardRoutes(
        {
          organization_role: "Member",
          default_workspace_role: "workspace_member",
        },
        "workspace_member",
        { isCloud },
      ),
      path,
    )?.at(-1)?.route;

  it.each([paths.dashboard.settings.billing, paths.dashboard.settings.pricing])(
    "%s says whom to ask instead of a 404",
    (path) => {
      const { element } = settingsLeaf(path, true);
      expect(element.type).toBe(RoleProtection);
      expect(element.props.allowedRoles).toEqual([
        "Owner",
        "Admin",
        "workspace_admin",
      ]);
    },
  );

  it("does not exist on a self-hosted install", () => {
    expect(settingsLeaf(paths.dashboard.settings.billing, false)).toBe(
      undefined,
    );
  });
});

function LegacyMcpRedirectProbe() {
  const { pathname, search } = useLocation();
  return (
    <div data-testid="legacy-mcp-redirect-target">{`${pathname}${search}`}</div>
  );
}

function renderLegacyMcpRedirect(initialEntry) {
  const mcpRoute = leafRoute(WITHOUT_FLAG, "/dashboard/gateway/mcp");
  const mcpTabRoute = leafRoute(WITHOUT_FLAG, "/dashboard/gateway/mcp/calls");
  render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <Routes>
        <Route path="/dashboard/gateway/mcp" element={mcpRoute.element} />
        <Route
          path="/dashboard/gateway/mcp/:tab"
          element={mcpTabRoute.element}
        />
        <Route
          path={paths.dashboard.gateway.integrations}
          element={<LegacyMcpRedirectProbe />}
        />
      </Routes>
    </MemoryRouter>,
  );
  const target = screen.getByTestId("legacy-mcp-redirect-target").textContent;
  return new URL(target, "https://app.test");
}

describe("Legacy MCP ?tab=calls redirect route", () => {
  it("redirects ?tab=calls&call=123 to ?hub=calls&sub=log&call=123", () => {
    const dest = renderLegacyMcpRedirect(
      "/dashboard/gateway/mcp?tab=calls&call=123",
    );
    expect(dest.pathname).toBe(paths.dashboard.gateway.integrations);
    expect(dest.searchParams.get("hub")).toBe("calls");
    expect(dest.searchParams.get("sub")).toBe("log");
    expect(dest.searchParams.get("call")).toBe("123");
    expect(dest.searchParams.has("tab")).toBe(false);
  });

  it("redirects ?tab=calls&server=s1 to ?hub=calls&sub=log&server=s1", () => {
    const dest = renderLegacyMcpRedirect(
      "/dashboard/gateway/mcp?tab=calls&server=s1",
    );
    expect(dest.pathname).toBe(paths.dashboard.gateway.integrations);
    expect(dest.searchParams.get("hub")).toBe("calls");
    expect(dest.searchParams.get("sub")).toBe("log");
    expect(dest.searchParams.get("server")).toBe("s1");
    expect(dest.searchParams.has("tab")).toBe(false);
  });

  it("redirects ?tab=calls&run=r1 to ?hub=calls&sub=log&run=r1", () => {
    const dest = renderLegacyMcpRedirect(
      "/dashboard/gateway/mcp?tab=calls&run=r1",
    );
    expect(dest.pathname).toBe(paths.dashboard.gateway.integrations);
    expect(dest.searchParams.get("hub")).toBe("calls");
    expect(dest.searchParams.get("sub")).toBe("log");
    expect(dest.searchParams.get("run")).toBe("r1");
    expect(dest.searchParams.has("tab")).toBe(false);
  });

  it("redirects path tab /mcp/calls?call=123 to ?hub=calls&sub=log&call=123", () => {
    const dest = renderLegacyMcpRedirect(
      "/dashboard/gateway/mcp/calls?call=123",
    );
    expect(dest.pathname).toBe(paths.dashboard.gateway.integrations);
    expect(dest.searchParams.get("hub")).toBe("calls");
    expect(dest.searchParams.get("sub")).toBe("log");
    expect(dest.searchParams.get("call")).toBe("123");
  });

  it("keeps ?tab=calls without call/server/run defaulted to ?hub=calls without sub=log", () => {
    const dest = renderLegacyMcpRedirect("/dashboard/gateway/mcp?tab=calls");
    expect(dest.pathname).toBe(paths.dashboard.gateway.integrations);
    expect(dest.searchParams.get("hub")).toBe("calls");
    expect(dest.searchParams.has("sub")).toBe(false);
    expect(dest.searchParams.has("tab")).toBe(false);
  });
});

describe("Retired legacy /dashboard/prompt routes", () => {
  it("redirects /dashboard/prompt to /dashboard/workbench", () => {
    const route = leafRoute(WITHOUT_FLAG, "/dashboard/prompt");
    expect(route).toBeTruthy();
    expect(route).not.toBe(CATCH_ALL);
    expect(route.element.props.to).toBe("/dashboard/workbench");
    expect(route.element.props.replace).toBe(true);
  });

  it("redirects /dashboard/prompt/add/:id to /dashboard/workbench/create/:id", () => {
    const routes = [
      ...dashboardRoutes(WITHOUT_FLAG, null, { isCloud: true }),
      CATCH_ALL,
    ];
    const matches = matchRoutes(routes, "/dashboard/prompt/add/prompt-123");
    const addRoute = matches.at(-1).route;
    let currentPathname = null;

    function LocationProbe() {
      const location = useLocation();
      currentPathname = location.pathname;
      return null;
    }

    render(
      <MemoryRouter initialEntries={["/dashboard/prompt/add/prompt-123"]}>
        <Routes>
          <Route path="/dashboard/prompt/add/:id" element={addRoute.element} />
          <Route path="*" element={<LocationProbe />} />
        </Routes>
      </MemoryRouter>,
    );

    expect(currentPathname).toBe("/dashboard/workbench/create/prompt-123");
  });
});
