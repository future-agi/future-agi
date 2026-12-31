import { beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "src/utils/test-utils";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import {
  SimulateApiAgentFixIssuesCreateBody,
  SimulateApiAgentFixIssuesRunBody,
} from "src/generated/api-contracts/api.zod";

// The real endpoints (contracted paths) over a fake transport.
const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: api.get, post: api.post, put: api.put } };
});
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: () => ({ allowed: true }),
}));

// The toast the drawer hands over with, read without a provider.
const snack = vi.hoisted(() => ({ enqueue: vi.fn(), close: vi.fn() }));
vi.mock("src/components/snackbar", async (importOriginal) => ({
  ...(await importOriginal()),
  useSnackbar: () => ({
    enqueueSnackbar: snack.enqueue,
    closeSnackbar: snack.close,
  }),
}));

const { default: RunEpochDrawer } = await import("../RunEpochDrawer");

const CLUSTER = "S-1A2B3C4D";
const PROJECT = "11111111-1111-4111-8111-111111111111";
const ENV = "22222222-2222-4222-8222-222222222222";
const VOICE_ENV = "33333333-3333-4333-8333-333333333333";
const JOB = "44444444-4444-4444-8444-444444444444";
const CASE_A = "55555555-5555-4555-8555-555555555555";
const CASE_B = "66666666-6666-4666-8666-666666666666";
const ISSUES = "/simulate/api/agent-fix-issues/";
const TRACES = `/tracer/feed/issues/${CLUSTER}/traces/`;

const pick = (id, reason) => ({
  member_id: `m-${id}`,
  unit: "trace",
  source_id: `trace-${id}`,
  reason,
  started_at: "2026-11-18T10:00:00Z",
});
const DEFAULTS = {
  surfaces: [
    { id: "prompt", label: "Instructions", allowed: true, reason: null },
    { id: "code", label: "Code", allowed: false, reason: "Not in the repo" },
  ],
  budget_credits: 15,
  budget_credits_max: 500,
  max_minutes_max: 1440,
  reply_latency_margin_pct: 25,
  cost_margin_pct: 25,
};
// As the server plans it: with none picked, one of the caller's can run it.
const plan = (environment) => ({
  issue: { cluster_id: CLUSTER, project_id: PROJECT, title: "Quotes a fare" },
  environment,
  blocked: environment
    ? null
    : {
        code: "environment_not_picked",
        message: "Pick the environment that tests this issue's agent.",
      },
  ship: environment ? { path: "make_default", blocked: null } : null,
  sample: {
    unit: "trace",
    picks: [pick(1, "example"), pick(2, "cited")],
    alternates: [pick(3, "recent")],
  },
  open_job_id: null,
  issue_scenarios: { held: 4, limit: 36 },
  defaults: DEFAULTS,
});
// The server says which ones Run Epoch can pick; a hosted agent never.
const envRow = (id, name, sourceKind, pickable = true) => ({
  id,
  name,
  source_kind: sourceKind,
  agent_type: "chat",
  status: "completed",
  epoch_pickable: pickable,
});
const parts = { transcript: { status: "present", reason: "", turns: [] } };
const evidenceCase = (id, status, duplicateOf = null) => ({
  id,
  position: 0,
  source_id: `trace-${id}`,
  status,
  reason: "",
  source_available: true,
  changed_since_import: false,
  scenario_key: null,
  new_checks: [],
  duplicate_of: duplicateOf,
  ...parts,
});
// A repeat of a scenario the suite holds, and one whose original is gone.
const CASE_GONE = "88888888-8888-4888-8888-888888888888";
const original = {
  import_id: "99999999-9999-4999-8999-999999999999",
  case_id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
  scenario_name: "Late rebooking",
};
const reviewJob = {
  id: JOB,
  phase: "review",
  issue: { cluster_id: CLUSTER, project_id: PROJECT, title: "Quotes a fare" },
  environment: { id: ENV, name: "Support line" },
  sample: [],
  ending: null,
  baseline: null,
  epoch: null,
  created_at: "2026-11-19T09:00:00Z",
  defaults: DEFAULTS,
  evidence_import: {
    id: "77777777-7777-4777-8777-777777777777",
    project_id: PROJECT,
    source_kind: "trace",
    simulated: false,
    production: true,
    drafting: false,
    cases: [
      evidenceCase(CASE_A, "drafted"),
      evidenceCase(CASE_B, "duplicate", original),
      evidenceCase(CASE_GONE, "duplicate"),
    ],
  },
};
// The batch status lists the job without its import and defaults.
const summaryOf = ({ evidence_import: _i, defaults: _d, ...job }) => job;
const listed = (job) => [
  { cluster_id: CLUSTER, project_id: PROJECT, job: summaryOf(job) },
];

let jobs;
let plans;
let detail;
let traces;
const answer = (url, config) => {
  if (url === ISSUES) return Promise.resolve({ data: { results: jobs } });
  if (url === `${ISSUES}plan/`) {
    const env = config?.params?.environment_id;
    return Promise.resolve({ data: plans[env ?? "none"] });
  }
  if (url === `${ISSUES}${JOB}/`) return detail();
  if (url === TRACES) return traces();
  if (url === "/simulate/api/harness-environments/") {
    return Promise.resolve({
      data: {
        results: [
          envRow(ENV, "Support line", "github"),
          envRow(VOICE_ENV, "Phone line", "provider", false),
        ],
      },
    });
  }
  return Promise.reject(new Error(`unexpected GET ${url}`));
};

const renderDrawer = ({ onClose = () => {} } = {}) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <RunEpochDrawer
        open
        onClose={onClose}
        clusterId={CLUSTER}
        projectId={PROJECT}
        issueTitle="Quotes a fare"
      />
    </QueryClientProvider>,
  );
  return client;
};
const planReads = () =>
  api.get.mock.calls.filter(([url]) => url === `${ISSUES}plan/`);

beforeEach(() => {
  api.get.mockReset().mockImplementation(answer);
  api.post.mockReset();
  snack.enqueue.mockReset();
  snack.close.mockReset();
  jobs = [];
  detail = () => Promise.resolve({ data: reviewJob });
  traces = () =>
    Promise.resolve({
      data: {
        result: {
          traces: [
            { id: "m-1", input: "Can you refund my last order?" },
            { id: "m-2", input: "Process the refund for order 4471." },
            { id: "m-3", input: "I'd like a refund for Tuesday." },
          ],
          total: 3,
        },
      },
    });
  plans = {
    none: plan(null),
    [ENV]: plan({ id: ENV, name: "Support line" }),
  };
});

describe("RunEpochDrawer: the plan", () => {
  it("asks where it runs the first time, listing code-agent environments only", async () => {
    const user = userEvent.setup();
    renderDrawer();
    const list = await screen.findByTestId("epoch-environments");
    expect(within(list).getByText("Support line")).toBeInTheDocument();
    expect(within(list).queryByText("Phone line")).toBeNull();
    await user.click(within(list).getByRole("radio"));
    await user.click(screen.getByRole("button", { name: "Continue" }));
    expect(await screen.findByTestId("epoch-plan")).toBeInTheDocument();
    const planCalls = api.get.mock.calls.filter(
      ([url]) => url === `${ISSUES}plan/`,
    );
    expect(planCalls.map(([, c]) => c.params)).toEqual([
      { cluster_id: CLUSTER, project_id: PROJECT },
      { cluster_id: CLUSTER, project_id: PROJECT, environment_id: ENV },
    ]);
  });

  it("splits the picker by agent type, with counts, and keeps search within the tab", async () => {
    const VOICE_CODE = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";
    api.get.mockImplementation((url, config) =>
      url === "/simulate/api/harness-environments/"
        ? Promise.resolve({
            data: {
              results: [
                envRow(ENV, "Support line", "github"),
                {
                  ...envRow(VOICE_CODE, "Booking line", "archive"),
                  agent_type: "voice",
                },
              ],
            },
          })
        : answer(url, config),
    );
    const user = userEvent.setup();
    renderDrawer();
    const list = await screen.findByTestId("epoch-environments");
    const types = screen.getByRole("group", { name: "Agent type" });
    expect(
      within(types)
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["All2", "Chat1", "Voice1"]);
    expect(within(list).getAllByRole("radio")).toHaveLength(2);
    await user.click(within(types).getByRole("button", { name: /Voice/ }));
    const radios = within(list).getAllByRole("radio");
    expect(radios).toHaveLength(1);
    expect(radios[0]).toHaveAccessibleName("Booking line");
  });

  it("searches many environments, shows a no-match message and drops a hidden pick", async () => {
    const many = Array.from({ length: 9 }, (_, i) => ({
      ...envRow(
        `00000000-0000-4000-8000-00000000000${i}`,
        `Line ${i}`,
        "github",
      ),
      agent_type: i === 0 ? "voice" : "chat",
    }));
    api.get.mockImplementation((url, config) =>
      url === "/simulate/api/harness-environments/"
        ? Promise.resolve({ data: { results: many } })
        : answer(url, config),
    );
    const user = userEvent.setup();
    renderDrawer();
    const list = await screen.findByTestId("epoch-environments");
    const search = screen.getByRole("textbox", { name: "Search environments" });
    const cont = screen.getByRole("button", { name: "Continue" });
    expect(within(list).getAllByRole("radio")).toHaveLength(9);

    await user.type(search, "Line 3");
    const radios = within(list).getAllByRole("radio");
    expect(radios).toHaveLength(1);
    expect(radios[0]).toHaveAccessibleName("Line 3");
    await user.click(radios[0]);
    expect(cont).toBeEnabled();

    // Searching the pick away clears it.
    await user.clear(search);
    await user.type(search, "Line 4");
    expect(within(list).getAllByRole("radio")).toHaveLength(1);
    expect(cont).toBeDisabled();

    await user.clear(search);
    await user.type(search, "zzz");
    expect(
      screen.getByText('No environment matches "zzz".'),
    ).toBeInTheDocument();

    // Switching the tab does the same.
    await user.clear(search);
    await user.click(within(list).getByRole("radio", { name: "Line 1" }));
    expect(cont).toBeEnabled();
    const types = screen.getByRole("group", { name: "Agent type" });
    await user.click(within(types).getByRole("button", { name: /Voice/ }));
    expect(cont).toBeDisabled();
  });

  it("shows no type tabs when every environment is one type", async () => {
    renderDrawer();
    await screen.findByTestId("epoch-environments");
    expect(
      screen.queryByRole("group", { name: "Agent type" }),
    ).not.toBeInTheDocument();
  });

  it("drafts the picks after a swap, with no launch settings, as the contract takes them", async () => {
    plans.none = plans[ENV];
    api.post.mockResolvedValue({ data: { ...reviewJob, phase: "drafting" } });
    const user = userEvent.setup();
    renderDrawer();
    const rows = await screen.findAllByTestId("epoch-pick");
    expect(rows).toHaveLength(2);
    expect(
      screen.getByText("One builder turn, billed as authoring credits."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Holds 4 of at most 36 scenarios from issues."),
    ).toBeInTheDocument();
    await user.click(within(rows[0]).getByRole("button", { name: "Swap" }));
    await user.click(screen.getByTestId("epoch-draft-scenarios"));
    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    const [url, body] = api.post.mock.calls[0];
    expect(url).toBe(ISSUES);
    expect(body).toEqual({
      cluster_id: CLUSTER,
      project_id: PROJECT,
      environment_id: ENV,
      member_ids: ["m-3", "m-2"],
    });
    expect(() => SimulateApiAgentFixIssuesCreateBody.parse(body)).not.toThrow();
  });

  it("lists each trace by the user's message, which opens the trace, with no reason on the row", async () => {
    plans.none = plans[ENV];
    renderDrawer();
    const link = await screen.findByRole("link", {
      name: "Can you refund my last order?",
    });
    expect(link).toHaveAttribute(
      "href",
      `/dashboard/observe/${PROJECT}/trace/trace-1`,
    );
    expect(link).toHaveAttribute("target", "_blank");
    expect(screen.getAllByTestId("epoch-pick").map((r) => r.textContent)).toEqual(
      ["Can you refund my last order?", "Process the refund for order 4471."],
    );
    expect(
      api.get.mock.calls.filter(([url]) => url === TRACES),
    ).toEqual([[TRACES, { params: { limit: 100 } }]]);
  });

  it("says why a trace was picked on hover", async () => {
    plans.none = plans[ENV];
    const user = userEvent.setup();
    renderDrawer();
    await user.hover(await screen.findByText("Can you refund my last order?"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Picked because it's a typical example of this issue",
    );
    await user.hover(screen.getByText("Process the refund for order 4471."));
    expect(
      await screen.findByText("Picked because the root cause analysis cites it"),
    ).toBeInTheDocument();
  });

  it("shows the message of the trace swapped in, and no Swap once none is left", async () => {
    plans.none = plans[ENV];
    const user = userEvent.setup();
    renderDrawer();
    await screen.findByText("Can you refund my last order?");
    await user.click(screen.getAllByRole("button", { name: "Swap" })[0]);
    expect(
      screen.getByText("I'd like a refund for Tuesday."),
    ).toBeInTheDocument();
    expect(screen.queryByText("Can you refund my last order?")).toBeNull();
    expect(screen.queryByRole("button", { name: "Swap" })).toBeNull();
  });

  it("names a trace by its id when it has no message or the messages can't be read", async () => {
    plans.none = plans[ENV];
    traces = () =>
      Promise.resolve({
        data: { result: { traces: [{ id: "m-1", input: null }], total: 1 } },
      });
    renderDrawer();
    expect(
      await screen.findByRole("link", { name: "trace-1" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "trace-2" })).toBeInTheDocument();
    cleanup();
    traces = () => Promise.reject(new Error("network down"));
    renderDrawer();
    expect(
      await screen.findByRole("link", { name: "trace-1" }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("epoch-draft-scenarios")).toBeEnabled();
  });

  it("marks a trace another epoch reviews on its row", async () => {
    plans.none = plans[ENV];
    api.post.mockRejectedValue({
      statusCode: 409,
      code: "issue_epoch_picks_in_review",
      message: "Some traces are in review for another epoch.",
      details: { member_ids: ["m-2"] },
      member_ids: ["m-2"],
    });
    const user = userEvent.setup();
    renderDrawer();
    await screen.findByText("Process the refund for order 4471.");
    await user.click(screen.getByTestId("epoch-draft-scenarios"));
    const marked = await screen.findByText("In review for another epoch");
    expect(screen.getAllByTestId("epoch-pick")[1]).toContainElement(marked);
  });

  it("says the environments could not be read, instead of offering to build one", async () => {
    const reads = answer;
    api.get.mockImplementation((url, config) =>
      url === "/simulate/api/harness-environments/"
        ? Promise.reject(new Error("network down"))
        : reads(url, config),
    );
    renderDrawer();
    expect(
      await screen.findByText("Could not load your environments."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(
      screen.queryByText("No environment can run an epoch yet"),
    ).toBeNull();
  });

  it("says why nothing can be drafted when no trace is left to pick, and offers another environment", async () => {
    plans.none = {
      ...plans[ENV],
      sample: { unit: "trace", picks: [], alternates: [] },
    };
    const user = userEvent.setup();
    renderDrawer();
    expect(
      await screen.findByText(
        "No trace of this issue can be drafted in this environment.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByTestId("epoch-draft-scenarios")).toBeDisabled();
    await user.click(
      screen.getByRole("button", { name: "Pick another environment" }),
    );
    expect(await screen.findByTestId("epoch-environments")).toBeInTheDocument();
  });

  it("says why a code-agent environment can't take it, and drafts nothing", async () => {
    plans.none = {
      ...plans[ENV],
      blocked: {
        code: "fix_draft_open",
        message: "This environment has unsaved changes.",
      },
    };
    renderDrawer();
    expect(
      await screen.findByText("This environment has unsaved changes."),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Review unsaved changes" }),
    ).toHaveAttribute(
      "href",
      `/dashboard/simulate/environments/${ENV}?tab=scenarios`,
    );
    expect(screen.getByTestId("epoch-draft-scenarios")).toBeDisabled();
  });

  it("offers to build an environment when the plan says none can run an epoch, without listing them", async () => {
    plans.none = {
      ...plan(null),
      blocked: { code: "environment_none", message: "No environment yet." },
    };
    renderDrawer();
    expect(
      await screen.findByText("No environment can run an epoch yet"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("epoch-build-environment")).toBeInTheDocument();
    expect(
      api.get.mock.calls.some(
        ([url]) => url === "/simulate/api/harness-environments/",
      ),
    ).toBe(false);
  });

  it("keeps non-ready environments visible and labels them Not ready", async () => {
    const reads = answer;
    api.get.mockImplementation((url, config) =>
      url === "/simulate/api/harness-environments/"
        ? Promise.resolve({
            data: {
              results: [
                envRow(ENV, "Ready line", "github"),
                {
                  ...envRow(VOICE_ENV, "Building line", "github"),
                  status: "building",
                },
              ],
            },
          })
        : reads(url, config),
    );
    renderDrawer();
    const list = await screen.findByTestId("epoch-environments");
    expect(within(list).getByText("Ready line")).toBeInTheDocument();
    expect(within(list).getByText("Building line")).toBeInTheDocument();
    expect(within(list).getByTestId("environment-not-ready")).toHaveTextContent(
      "Not ready",
    );
  });

  it("paginates past the first 100 environments when page 1 has no pickable rows", async () => {
    const reads = answer;
    api.get.mockImplementation((url, config) => {
      if (url === "/simulate/api/harness-environments/") {
        const page = config?.params?.page ?? 1;
        if (page === 1) {
          return Promise.resolve({
            data: {
              count: 101,
              next: "/simulate/api/harness-environments/?page=2",
              results: [
                {
                  ...envRow(VOICE_ENV, "Non-pickable page 1", "github"),
                  epoch_pickable: false,
                },
              ],
            },
          });
        }
        return Promise.resolve({
          data: {
            count: 101,
            next: null,
            results: [envRow(ENV, "Page two environment", "github")],
          },
        });
      }
      return reads(url, config);
    });
    renderDrawer();
    const list = await screen.findByTestId("epoch-environments");
    expect(within(list).getByText("Page two environment")).toBeInTheDocument();
  });

  it("shows a retryable error instead of empty state when a later environment page fails", async () => {
    const reads = answer;
    api.get.mockImplementation((url, config) => {
      if (url === "/simulate/api/harness-environments/") {
        const page = config?.params?.page ?? 1;
        if (page === 1) {
          return Promise.resolve({
            data: {
              count: 101,
              next: "/simulate/api/harness-environments/?page=2",
              results: [],
            },
          });
        }
        return Promise.reject(new Error("page 2 failed"));
      }
      return reads(url, config);
    });
    renderDrawer();
    expect(
      await screen.findByText("Could not load your environments."),
    ).toBeInTheDocument();
  });

  it("stores return context in sessionStorage when Build an environment is clicked", async () => {
    window.sessionStorage.clear();
    plans.none = {
      ...plan(null),
      blocked: { code: "environment_none", message: "No environment yet." },
    };
    const user = userEvent.setup();
    renderDrawer();
    await user.click(await screen.findByTestId("epoch-build-environment"));
    const stored = JSON.parse(
      window.sessionStorage.getItem("fagi:epoch:returnToIssue") || "null",
    );
    expect(stored).toEqual({
      clusterId: CLUSTER,
      projectId: PROJECT,
      title: "Quotes a fare",
    });
    window.sessionStorage.clear();
  });

  it("shows drafts-from-picked-of-total failing traces summary on the plan", async () => {
    plans.none = {
      ...plans[ENV],
      sample: { ...plans[ENV].sample, total: 14 },
    };
    renderDrawer();
    expect(
      await screen.findByText("2 drafts from 2 of 14 failing traces"),
    ).toBeInTheDocument();
  });

  it("lists only the environments the server says Run Epoch can pick", async () => {
    const reads = answer;
    api.get.mockImplementation((url, config) =>
      url === "/simulate/api/harness-environments/"
        ? Promise.resolve({
            data: {
              results: [
                envRow(ENV, "Support line", "github"),
                // A GitHub source whose agent runs elsewhere: the server says no.
                envRow(VOICE_ENV, "Mirror line", "github", false),
              ],
            },
          })
        : reads(url, config),
    );
    renderDrawer();
    const list = await screen.findByTestId("epoch-environments");
    expect(within(list).getByText("Support line")).toBeInTheDocument();
    expect(within(list).queryByText("Mirror line")).toBeNull();
  });

  it("says an environment with no saved agent version needs a new one, and links to build it", async () => {
    plans.none = {
      ...plans[ENV],
      blocked: {
        code: "environment_agent_unversioned",
        message: "This environment has no saved version of its agent.",
      },
      ship: null,
    };
    renderDrawer();
    expect(
      await screen.findByText(
        "This environment has no saved version of its agent.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Build an environment" }),
    ).toHaveAttribute("href", "/dashboard/simulate/environments");
    // Nothing to ship from an agent with no version: no row says how.
    expect(screen.queryByText("Ships as")).toBeNull();
    expect(screen.getByTestId("epoch-draft-scenarios")).toBeDisabled();
  });

  it("says the environment is still being built and links to it, and drafts nothing", async () => {
    plans.none = {
      ...plans[ENV],
      blocked: {
        code: "environment_not_built",
        message: "This environment is still being built.",
      },
    };
    renderDrawer();
    expect(
      await screen.findByText("This environment is still being built."),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Open the environment" }),
    ).toHaveAttribute("href", `/dashboard/simulate/environments/${ENV}`);
    expect(screen.getByTestId("epoch-draft-scenarios")).toBeDisabled();
  });

  it("says how the winner ships, and where to connect GitHub for a pull request", async () => {
    plans.none = {
      ...plans[ENV],
      ship: {
        path: "pull_request",
        blocked: {
          code: "fix_github_not_connected",
          message: "Connect the agent's repository to get a pull request.",
        },
      },
    };
    renderDrawer();
    // Until a pull request can open, the winner ships as a patch.
    expect(await screen.findByText("A patch to download")).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Connect GitHub" }),
    ).toHaveAttribute("href", "/dashboard/settings/integrations");
    // A pull request it can't open yet does not stop drafting.
    expect(screen.getByTestId("epoch-draft-scenarios")).toBeEnabled();
  });
});

describe("RunEpochDrawer: the plan's spacing", () => {
  // One step of the test theme's spacing.
  const STEP = "0.25rem";

  it("gives every row the same space above and below, and the trace list too", async () => {
    plans.none = {
      ...plans[ENV],
      project_linked: true,
      linked_agent: {
        id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        name: "Airline Rebooking Assistant",
        source_kind: "github",
        editable: true,
      },
      agent_editable: true,
      diagnosis: { description: "Reuses a stale tool result." },
    };
    renderDrawer();
    const sheet = (await screen.findByText("Agent")).parentElement
      .parentElement;
    for (const label of [
      "Agent",
      "Runs in",
      "Diagnosis",
      "Traces",
      "Drafting",
      "Budget",
      "Ships as",
    ]) {
      const row = within(sheet).getByText(label).parentElement;
      // No minimum height: it would leave a one-line row its spare space below.
      expect(row, label).toHaveStyle({
        paddingTop: STEP,
        paddingBottom: STEP,
        minHeight: "0",
        alignItems: "baseline",
      });
    }
    // Nothing added outside the first and last rows.
    expect(sheet).toHaveStyle({ paddingTop: "0rem", paddingBottom: "0rem" });
    expect(screen.getByTestId("epoch-picks")).toHaveStyle({
      marginBottom: STEP,
    });
  });
});

describe("RunEpochDrawer: the review", () => {
  beforeEach(() => {
    jobs = listed(reviewJob);
  });

  it("waits for the job's own read instead of a review with no drafts or defaults", async () => {
    let land;
    detail = () =>
      new Promise((resolve) => {
        land = () => resolve({ data: reviewJob });
      });
    renderDrawer();
    expect(await screen.findByTestId("run-epoch-drawer")).toHaveTextContent(
      "Review the drafted scenarios",
    );
    expect(screen.queryByTestId("epoch-step-review")).toBeNull();
    expect(screen.queryByRole("checkbox")).toBeNull();
    await waitFor(() => expect(land).toBeDefined());
    land();
    expect(await screen.findByTestId("epoch-step-review")).toBeInTheDocument();
  });

  it("offers a repeat only while the scenario it repeats is still there", async () => {
    renderDrawer();
    const boxes = await screen.findAllByRole("checkbox", {
      name: "Keep this scenario",
    });
    expect(boxes).toHaveLength(2);
    expect(screen.getByTestId("epoch-step-review")).toHaveTextContent(
      "2 scenarios to review.",
    );
  });

  it("shows how the job ended when Run Epoch's refusal ended it, and reads no plan", async () => {
    api.post.mockRejectedValue({
      statusCode: 409,
      error: "evidence_draft_stale",
      message: "raw",
      retryable: false,
    });
    const ended = {
      ...reviewJob,
      phase: "ended",
      ending: { code: "evidence_draft_stale", message: "raw" },
    };
    const user = userEvent.setup();
    renderDrawer();
    const run = await screen.findByTestId("epoch-run");
    // The server ended the job as it refused; review isn't polled, so only the
    // refusal's own refresh can read that.
    jobs = listed(ended);
    detail = () => Promise.resolve({ data: ended });
    await user.click(run);
    expect(
      await screen.findByText(
        /changed after the drafts were reviewed.*Nothing changed/,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Run Epoch again" }),
    ).toBeInTheDocument();
    expect(planReads()).toEqual([]);
  });

  it("shows the ending when measuring ends with the drawer open, and plans only on a click", async () => {
    const measuring = { ...reviewJob, phase: "measuring" };
    jobs = listed(measuring);
    detail = () => Promise.resolve({ data: measuring });
    const user = userEvent.setup();
    const client = renderDrawer();
    expect(
      await screen.findByTestId("epoch-step-measuring"),
    ).toBeInTheDocument();
    const ended = {
      ...reviewJob,
      phase: "ended",
      ending: { code: "fix_targets_passed", message: "raw" },
    };
    jobs = listed(ended);
    detail = () => Promise.resolve({ data: ended });
    await client.refetchQueries();
    expect(await screen.findByText("Could not reproduce")).toBeInTheDocument();
    expect(planReads()).toEqual([]);
    await user.click(screen.getByRole("button", { name: "Run Epoch again" }));
    await waitFor(() => expect(planReads()).toHaveLength(1));
  });

  const EPOCH = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
  const withEpoch = (state) => ({
    ...reviewJob,
    phase: "launched",
    epoch: {
      id: EPOCH,
      number: 4,
      environment_id: ENV,
      state,
      step: null,
      failure_code: null,
      retryable: false,
      limited_validation: false,
    },
  });
  const measureThen = async (next) => {
    const measuring = { ...reviewJob, phase: "measuring" };
    jobs = listed(measuring);
    detail = () => Promise.resolve({ data: measuring });
    const onClose = vi.fn();
    const client = renderDrawer({ onClose });
    expect(
      await screen.findByTestId("epoch-step-measuring"),
    ).toBeInTheDocument();
    jobs = listed(next);
    detail = () => Promise.resolve({ data: next });
    await client.refetchQueries();
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    return onClose;
  };

  it("hands over to the epoch when it starts with the drawer open: closes, toasts a link, never navigates", async () => {
    await measureThen(withEpoch("running"));
    expect(snack.enqueue).toHaveBeenCalledTimes(1);
    const [message, options] = snack.enqueue.mock.calls[0];
    expect(message).toBe("Epoch 4 started.");
    expect(options.variant).toBe("success");
    render(options.action("toast-1"));
    expect(
      screen.getByRole("button", { name: "View Epoch 4" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Epoch 4 started")).not.toBeInTheDocument();
    expect(planReads()).toEqual([]);
  });

  it("hands over once, not on every read of the same epoch", async () => {
    const running = withEpoch("running");
    const onClose = await measureThen(running);
    await waitFor(() => expect(snack.enqueue).toHaveBeenCalledTimes(1));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("toasts how the epoch ended when it ends with the drawer open", async () => {
    await measureThen(withEpoch("ready"));
    const [message, options] = snack.enqueue.mock.calls[0];
    expect(message).toMatch(/^Epoch 4/);
    expect(options.variant).toBe("info");
    expect(screen.queryByText("Run Epoch again")).not.toBeInTheDocument();
  });

  it("runs the kept scenarios with the launch rows, as the contract takes them", async () => {
    api.post.mockResolvedValue({ data: { ...reviewJob, phase: "measuring" } });
    const user = userEvent.setup();
    renderDrawer();
    const boxes = await screen.findAllByRole("checkbox", {
      name: "Keep this scenario",
    });
    expect(boxes).toHaveLength(2);
    expect(screen.getByTestId("epoch-run")).toHaveTextContent(
      "Use 2 and run Epoch",
    );
    await user.click(boxes[1]);
    expect(screen.getByTestId("epoch-run")).toHaveTextContent(
      "Use 1 and run Epoch",
    );
    expect(screen.getByTestId("epoch-launch-form")).toHaveTextContent(
      "Locked to the models the current version calls",
    );
    await user.click(screen.getByTestId("epoch-run"));
    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    const [url, body] = api.post.mock.calls[0];
    expect(url).toBe(`${ISSUES}${JOB}/run/`);
    expect(body).toEqual({
      case_ids: [CASE_A],
      surfaces: ["prompt"],
      locked_paths: [],
      budget_credits: 15,
      reply_latency_margin_pct: 25,
      cost_margin_pct: 25,
      notify_me: true,
    });
    expect(() => SimulateApiAgentFixIssuesRunBody.parse(body)).not.toThrow();
  });

  it("names the cap of scenarios from issues and where to make room", async () => {
    api.post.mockRejectedValue({
      statusCode: 409,
      error: "issue_scenarios_limit",
      message: "raw",
      retryable: false,
      held: 36,
      limit: 36,
    });
    const user = userEvent.setup();
    renderDrawer();
    await user.click(await screen.findByTestId("epoch-run"));
    expect(
      await screen.findByText(
        "This environment already holds 36 of at most 36 scenarios from issues. Remove some on its Scenarios tab, then run the epoch.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Open scenarios" }),
    ).toHaveAttribute(
      "href",
      `/dashboard/simulate/environments/${ENV}?tab=scenarios`,
    );
  });

  it.each([
    [
      "issue_epoch_measuring",
      { cluster_id: "S-OTHER-1" },
      "Open that issue",
      "/dashboard/error-feed/S-OTHER-1",
    ],
    [
      "conversation_workspace_not_ready",
      {},
      "Open the environment",
      `/dashboard/simulate/environments/${ENV}`,
    ],
    [
      "fix_variations_source_moved",
      {},
      "Open its runs",
      `/dashboard/simulate/environments/${ENV}?tab=runs`,
    ],
  ])(
    "links a %s refusal to where it is fixed",
    async (code, details, label, href) => {
      api.post.mockRejectedValue({
        statusCode: 409,
        error: code,
        message: "Refused.",
        retryable: false,
        ...details,
      });
      const user = userEvent.setup();
      renderDrawer();
      await user.click(await screen.findByTestId("epoch-run"));
      expect(await screen.findByText("Refused.")).toBeInTheDocument();
      expect(screen.getByRole("link", { name: label })).toHaveAttribute(
        "href",
        href,
      );
    },
  );
});

describe("RunEpochDrawer: T24 linked agent, diagnosis override, fit warnings, and hosted agents", () => {
  it("shows linked agent chip, stored diagnosis, fit warnings, and submits diagnosis_override when edited", async () => {
    const user = userEvent.setup();
    plans.none = {
      ...plan({ id: ENV, name: "Support line" }),
      project_linked: true,
      linked_agent: {
        id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        name: "Airline Rebooking Assistant",
        source_kind: "github",
        editable: true,
      },
      agent_editable: true,
      diagnosis: {
        description: "Reuses stale tool result after caller changes request.",
        fix_hypothesis: "Call get_booking again after request changes.",
        falsifier: "Old quotes still appear after calling get_booking again.",
      },
      fit_warnings: [
        {
          code: "missing_tools",
          message:
            "This issue references tool(s) not declared in this environment: get_booking.",
        },
      ],
    };
    api.post.mockResolvedValue({ data: { ...reviewJob, phase: "drafting" } });

    renderDrawer();

    expect(await screen.findByTestId("epoch-linked-agent")).toHaveTextContent(
      "Airline Rebooking Assistant",
    );
    expect(screen.getByTestId("epoch-plan-diagnosis")).toHaveTextContent(
      "Reuses stale tool result after caller changes request.",
    );
    expect(screen.getByTestId("epoch-fit-warnings")).toHaveTextContent(
      "get_booking",
    );

    await user.click(screen.getByTestId("epoch-edit-plan"));
    await user.type(
      screen.getByLabelText("Diagnosis override"),
      "Force fresh get_booking call on rebook.",
    );
    await user.click(screen.getByTestId("epoch-draft-scenarios"));

    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    const [, body] = api.post.mock.calls[0];
    expect(body.diagnosis_override).toBe(
      "Force fresh get_booking call on rebook.",
    );
    expect(SimulateApiAgentFixIssuesCreateBody.parse(body)).toBeTruthy();
  });

  it("explains why Epoch cannot edit hosted Vapi/Retell agents and hides budget controls", async () => {
    plans.none = {
      ...plan({ id: VOICE_ENV, name: "Customer Support Line" }),
      project_linked: true,
      linked_agent: {
        id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        name: "Voice Support Bot",
        source_kind: "vapi",
        editable: false,
      },
      agent_editable: false,
      blocked: {
        code: "fix_agent_not_editable",
        message: "Hosted agents cannot be edited.",
      },
    };

    renderDrawer();

    const alert = await screen.findByTestId("epoch-agent-not-editable");
    expect(alert).toHaveTextContent("Voice Support Bot");
    expect(alert).toHaveTextContent("Vapi");
    expect(alert).toHaveTextContent("Verify a change");
    expect(screen.queryByTestId("epoch-plan-budget")).toBeNull();
    expect(screen.getByTestId("epoch-draft-scenarios")).toBeDisabled();
  });

  it("shows Link agent banner in picker when project is unlinked", async () => {
    plans.none = {
      ...plan(null),
      project_linked: false,
      linked_agent: null,
      agent_editable: true,
    };

    renderDrawer();

    expect(
      await screen.findByTestId("epoch-link-agent-banner"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("epoch-picker-link-agent")).toHaveTextContent(
      "Link agent",
    );
  });

  it("starts the suggested change from the root-cause fix, editable, and falls back to the grouping suggestion without one", async () => {
    const user = userEvent.setup();
    const grouping = {
      description: "Reuses stale tool result after caller changes request.",
      fix_hypothesis: "Call get_booking again after request changes.",
      falsifier: null,
    };
    const rcaFix = "Re-read the booking before quoting a fare.";
    plans.none = {
      ...plan({ id: ENV, name: "Support line" }),
      diagnosis: grouping,
      rca_fix: rcaFix,
    };
    api.post.mockResolvedValue({ data: { ...reviewJob, phase: "drafting" } });
    renderDrawer();

    // Open without "Edit plan", holding the root-cause fix instead of the
    // grouping suggestion.
    const field = await screen.findByLabelText("Suggested change");
    expect(field).toHaveValue(rcaFix);
    expect(screen.getByTestId("epoch-plan-diagnosis")).not.toHaveTextContent(
      grouping.fix_hypothesis,
    );
    await user.type(field, " Then quote once.");
    await user.click(screen.getByTestId("epoch-draft-scenarios"));
    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    const [, body] = api.post.mock.calls[0];
    expect(body.diagnosis_override).toBe(`${rcaFix} Then quote once.`);
    expect(SimulateApiAgentFixIssuesCreateBody.parse(body)).toBeTruthy();

    // Without one: today's read-only grouping suggestion, and no override sent.
    cleanup();
    api.post.mockClear();
    plans.none = {
      ...plan({ id: ENV, name: "Support line" }),
      diagnosis: grouping,
      rca_fix: null,
    };
    const again = userEvent.setup();
    renderDrawer();
    expect(await screen.findByTestId("epoch-plan-diagnosis")).toHaveTextContent(
      `Suggested change: ${grouping.fix_hypothesis}`,
    );
    expect(screen.queryByLabelText("Suggested change")).toBeNull();
    expect(screen.queryByLabelText("Diagnosis override")).toBeNull();
    await again.click(screen.getByTestId("epoch-draft-scenarios"));
    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    expect(api.post.mock.calls[0][1].diagnosis_override).toBeUndefined();
  });

  it("clears diagnosis_override when hidden in PlanForm", async () => {
    const user = userEvent.setup();
    plans.none = plan({ id: ENV, name: "Refund desk" });
    api.post.mockResolvedValue({ data: { ...reviewJob, phase: "drafting" } });

    renderDrawer();
    await user.click(await screen.findByTestId("epoch-edit-plan"));
    await user.type(
      screen.getByLabelText("Diagnosis override"),
      "Temporary note",
    );
    // Hide diagnosis clears the override so it is not submitted silently.
    await user.click(screen.getByTestId("epoch-edit-plan"));
    await user.click(screen.getByTestId("epoch-draft-scenarios"));
    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    expect(api.post.mock.calls[0][1].diagnosis_override).toBeUndefined();
  });

  it("shows Step-1 diagnosis_override in ReviewStep and sends blank when cleared", async () => {
    const user = userEvent.setup();
    api.post.mockResolvedValue({
      data: { ...reviewJob, phase: "measuring", diagnosis_override: null },
    });
    const prevJob = reviewJob.diagnosis_override;
    reviewJob.diagnosis_override = "Step 1 diagnosis hint";
    jobs = listed(reviewJob);
    try {
      renderDrawer();
      const field = await screen.findByLabelText("Diagnosis override");
      expect(field).toHaveValue("Step 1 diagnosis hint");
      await user.click(screen.getByTestId("epoch-review-edit-diagnosis"));
      await user.click(screen.getByTestId("epoch-run"));
      await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
      expect(api.post.mock.calls[0][1].diagnosis_override).toBe("");
    } finally {
      reviewJob.diagnosis_override = prevJob;
    }
  });

  describe("Viewer read-only drawer locks", () => {
    const withViewer = async (fn) => {
      vi.mocked(useSimulationAccess).mockReturnValue({
        canEdit: false,
        canRun: false,
      });
      api.post.mockClear();
      api.put.mockClear();
      try {
        await fn();
      } finally {
        vi.mocked(useSimulationAccess).mockReturnValue({
          canEdit: true,
          canRun: true,
        });
      }
    };

    it("shows drafted scenarios in review while locking Discard and Run Epoch", async () => {
      await withViewer(async () => {
        jobs = listed(reviewJob);
        renderDrawer();
        const runBtn = await screen.findByTestId("epoch-run");
        expect(runBtn).toBeDisabled();
        expect(screen.getByRole("button", { name: "Discard" })).toBeDisabled();
        expect(api.post).not.toHaveBeenCalled();
      });
    });

    it("shows baseline progress when measuring while locking Stop with viewer.stop copy", async () => {
      await withViewer(async () => {
        const measuringJob = {
          ...reviewJob,
          phase: "measuring",
          baseline: { completed_count: 1, scenarios: 3, failed_count: 1 },
        };
        jobs = listed(measuringJob);
        detail = () => Promise.resolve({ data: measuringJob });
        renderDrawer();
        expect(
          await screen.findByText(/Ran 1 of 3 scenarios on the current version/),
        ).toBeInTheDocument();
        const stopBtn = screen.getByRole("button", { name: "Stop" });
        expect(stopBtn).toBeDisabled();
        await userEvent.setup().hover(stopBtn.parentElement);
        expect(
          await screen.findByText("You don't have permission to stop runs."),
        ).toBeInTheDocument();
        expect(api.post).not.toHaveBeenCalled();
      });
    });

    it("locks Draft scenarios and plan Link agent for a Viewer with no job", async () => {
      await withViewer(async () => {
        plans.none = {
          ...plan({ id: ENV, name: "Support line" }),
          project_linked: false,
        };
        renderDrawer();
        expect(await screen.findByTestId("epoch-draft-scenarios")).toBeDisabled();
        const linkBtn = screen.getByTestId("epoch-plan-link-agent");
        expect(linkBtn).toBeDisabled();
        expect(api.put).not.toHaveBeenCalled();
      });
    });

    it("locks Link agent in NoEnvironment and picker banner for a Viewer", async () => {
      await withViewer(async () => {
        plans.none = {
          ...plan(null),
          project_linked: false,
          blocked: { code: "environment_none", message: "No environments" },
        };
        renderDrawer();
        expect(
          await screen.findByTestId("epoch-no-env-link-agent"),
        ).toBeDisabled();
        expect(api.put).not.toHaveBeenCalled();

        cleanup();
        plans.none = {
          ...plan(null),
          project_linked: false,
        };
        renderDrawer();
        expect(
          await screen.findByTestId("epoch-picker-link-agent"),
        ).toBeDisabled();
        expect(api.put).not.toHaveBeenCalled();
      });
    });

    it("locks Link agent after clicking Run Epoch again from an ended job", async () => {
      await withViewer(async () => {
        const measuringJob = { ...reviewJob, phase: "measuring" };
        jobs = listed(measuringJob);
        detail = () => Promise.resolve({ data: measuringJob });
        plans.none = {
          ...plan({ id: ENV, name: "Support line" }),
          project_linked: false,
        };
        const user = userEvent.setup();
        const client = renderDrawer();
        expect(
          await screen.findByTestId("epoch-step-measuring"),
        ).toBeInTheDocument();

        const endedJob = {
          ...reviewJob,
          phase: "ended",
          ending: { code: "fix_targets_passed", message: "raw" },
        };
        jobs = listed(endedJob);
        detail = () => Promise.resolve({ data: endedJob });
        await client.refetchQueries();

        await user.click(
          await screen.findByRole("button", { name: "Run Epoch again" }),
        );
        expect(await screen.findByTestId("epoch-plan-link-agent")).toBeDisabled();
        expect(screen.getByTestId("epoch-draft-scenarios")).toBeDisabled();
        expect(api.put).not.toHaveBeenCalled();
      });
    });
  });
});
