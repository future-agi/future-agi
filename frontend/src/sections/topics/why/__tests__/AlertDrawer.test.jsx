import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const state = vi.hoisted(() => ({ query: null }));

vi.mock("react-apexcharts", () => ({ default: () => <div /> }));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
// Only the transport is mocked: the path goes through the real apiPath,
// which refuses one the generated contract does not list.
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: false }),
}));
vi.mock("../whyApi", async (importOriginal) => ({
  ...(await importOriginal()),
  useWhyExplanation: () => state.query,
  usePromptVersion: () => ({ data: undefined }),
}));

import { enqueueSnackbar } from "notistack";
import axios from "src/utils/axios";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { Events, trackEvent } from "src/utils/Mixpanel";
import { setTopicsTabOverride } from "../../topicsTabFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import { countWords } from "../whyApi";
import { CHECKED_EVERY } from "../whyAlerts";
import WhyPage from "../WhyPage";
import { explanation } from "./whyFixtures";

const theme = createTheme({ palette: palette("light") });
const URL = "/dashboard/insights/p1/reports/why/e1";
const EVAL_ID = "7d9f3c1e-0000-4000-8000-000000000001";
// Alerts' list of the project's evals, the one its own form reads.
const EVALS_URL = "/tracer/trace/get_eval_names/";

const loaded = (data) => ({
  data,
  error: null,
  isError: false,
  isPending: false,
  refetch: vi.fn(),
});

// The eval as that list returns it: a pass/fail eval whose labels include
// Passed, unless the test says otherwise.
const listed = (over = {}) => ({
  id: EVAL_ID,
  name: "Task completion",
  output_type: "Pass/Fail",
  choices: ["Passed", "Failed"],
  ...over,
});

function listEvals(evals) {
  vi.mocked(axios.get).mockImplementation(async (url) =>
    url === EVALS_URL
      ? { data: { status: true, result: evals } }
      : { data: { status: true, result: null } },
  );
}

const evalReads = () =>
  vi.mocked(axios.get).mock.calls.filter(([url]) => url === EVALS_URL);

// With a role or a user, the page is rendered for someone signed in (a user
// alone: before the role is known); with neither, before anyone is (as
// WhyPage.test renders it).
function renderPage({ role, user = null } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const page = (
    <MemoryRouter initialEntries={[URL]}>
      <Routes>
        <Route
          path="/dashboard/insights/:observeId/reports/why/:explanationId"
          element={<WhyPage />}
        />
        <Route path="/dashboard/alerts" element={<div>alerts page</div>} />
        <Route path="/404" element={<div>not found page</div>} />
      </Routes>
    </MemoryRouter>
  );
  return render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        {role || user ? (
          <AuthContext.Provider value={{ authenticated: true, role, user }}>
            {page}
          </AuthContext.Provider>
        ) : (
          page
        )}
      </QueryClientProvider>
    </ThemeProvider>,
  );
}

const openMenu = () =>
  fireEvent.click(screen.getByRole("button", { name: "More actions" }));
const alertItems = () =>
  screen
    .queryAllByRole("menuitem")
    .filter((item) => /^Alert/.test(item.textContent));

// Opens the menu, waits for the eval list to confirm the alert, and opens
// its drawer.
async function openAlert(label) {
  openMenu();
  fireEvent.click(await screen.findByRole("menuitem", { name: label }));
  return screen.getByRole("dialog", { name: label });
}

// Lets the eval list's `reads`-th answer reach the menu before asserting
// what it does not show.
async function settle(reads = 1) {
  await waitFor(() => expect(evalReads()).toHaveLength(reads));
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 20));
  });
}

const closeMenu = async () => {
  fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
  await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
};

const createButton = (drawer) =>
  within(drawer).getByRole("button", { name: "Create alert" });
const create = (drawer) => fireEvent.click(createButton(drawer));
const closed = (label) =>
  waitFor(() =>
    expect(screen.queryByRole("dialog", { name: label })).toBeNull(),
  );

const toasts = (variant) =>
  vi
    .mocked(enqueueSnackbar)
    .mock.calls.filter(([, options]) => options?.variant === variant);

const withChange = (over) => {
  const base = explanation().result.change;
  return { ...base, onset: { ...base.onset, ...over } };
};

const noiseResult = (band) => ({
  family: "noise",
  verdict: { kind: "noise", headline: "Not a real change" },
  change: {
    ...explanation().result.change,
    is_noise: true,
    normal_band: band,
  },
  cause_event_id: null,
  confidence: null,
});

const withMetric = (metric, result = {}) =>
  explanation({
    request: { ...explanation().request, metric, label: "" },
    result,
  });

// The drop has recovered since, so a repeat can be watched for.
const recoveredExplanation = () =>
  explanation({
    truth_status: "recovered",
    recovered_at: "2026-12-03T05:00:00+00:00",
  });

beforeEach(() => {
  setTopicsTabOverride(true);
  setWhyExplainerOverride(true);
  state.query = loaded(recoveredExplanation());
  vi.mocked(axios.get).mockReset();
  vi.mocked(axios.post).mockReset();
  listEvals([listed()]);
  vi.mocked(enqueueSnackbar).mockClear();
  vi.mocked(trackEvent).mockClear();
});

afterEach(() => {
  setTopicsTabOverride(null);
  setWhyExplainerOverride(null);
});

describe("Alerts from an explanation", () => {
  it("creates an alert on a repeat of a drop, and confirms it in a toast", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { status: true, result: "created" },
    });
    renderPage();
    // The eval list is read only once the menu opens.
    expect(evalReads()).toHaveLength(0);
    const drawer = await openAlert("Alert on repeat");
    expect(evalReads()).toEqual([
      [EVALS_URL, { params: { project_id: "p1" } }],
    ]);
    expect(within(drawer).getByTestId("why-alert-name")).toHaveTextContent(
      "Task completion below 61%",
    );
    expect(within(drawer).getByText("Checked every hour")).toBeInTheDocument();
    // The alert's channels are set in Alerts.
    expect(within(drawer).queryByRole("textbox")).toBeNull();
    create(drawer);

    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post).toHaveBeenCalledWith("/tracer/user-alerts/", {
      name: "Task completion below 61%",
      project: "p1",
      metric_type: "evaluation_metrics",
      metric: EVAL_ID,
      threshold_metric_value: "Passed",
      threshold_type: "static",
      threshold_operator: "less_than",
      critical_threshold_value: 0.61,
      alert_frequency: 60,
      filters: {},
    });
    await waitFor(() => expect(toasts("success")).toHaveLength(1));
    const [message, options] = toasts("success")[0];
    expect(message).toBe("Alert created: Task completion below 61%");
    expect(toasts("error")).toHaveLength(0);
    await closed("Alert on repeat");

    // The toast's link goes to Alerts.
    const link = render(options.action());
    fireEvent.click(link.getByRole("button", { name: "View in Alerts" }));
    expect(await screen.findByText("alerts page")).toBeInTheDocument();
  });

  // An alert checks the interval before each check, which no explanation
  // read by the UTC calendar day matches.
  it("offers no alert for an explanation read by the day, and reads no list", () => {
    const base = recoveredExplanation();
    state.query = loaded({
      ...base,
      request: {
        ...base.request,
        window: { ...base.request.window, bucket: "day" },
      },
    });
    renderPage();
    openMenu();
    expect(
      screen.getByRole("menuitem", { name: "Mark a change" }),
    ).toBeInTheDocument();
    expect(alertItems()).toHaveLength(0);
    expect(evalReads()).toHaveLength(0);
  });

  it("records the click with ids and fixed words only", async () => {
    renderPage();
    await openAlert("Alert on repeat");
    expect(
      vi
        .mocked(trackEvent)
        .mock.calls.filter(([name]) => name === Events.whyActionClicked),
    ).toEqual([
      [
        Events.whyActionClicked,
        {
          project_id: "p1",
          explanation_id: "e1",
          action: "alert_repeat",
          verdict_kind: "cause",
        },
      ],
    ]);
  });

  it("offers an alert outside the normal range for normal ups and downs, with no primary button", async () => {
    vi.mocked(axios.post).mockResolvedValue({ data: { status: true } });
    state.query = loaded(
      explanation({
        family: "noise",
        result: noiseResult({ lo: 88.2, hi: 95 }),
      }),
    );
    renderPage();
    expect(screen.queryByTestId("why-verdict-action")).toBeNull();
    const drawer = await openAlert("Alert outside range");
    expect(within(drawer).getByTestId("why-alert-name")).toHaveTextContent(
      "Task completion below 88%",
    );
    create(drawer);
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post.mock.calls[0][1]).toMatchObject({
      threshold_operator: "less_than",
      critical_threshold_value: 0.88,
    });
    expect(axios.post.mock.calls[0][1]).not.toHaveProperty("slack_webhook_url");
  });

  it("offers an alert if a change for the better is reversed", async () => {
    vi.mocked(axios.post).mockResolvedValue({ data: { status: true } });
    state.query = loaded(
      explanation({
        result: { change: withChange({ direction: "up", delta: 5 }) },
      }),
    );
    renderPage();
    create(await openAlert("Alert if reversed"));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post.mock.calls[0][1]).toMatchObject({
      name: "Task completion below 92%",
      threshold_operator: "less_than",
      critical_threshold_value: 0.92,
    });
  });

  it("offers a score eval's alert when Alerts lists the eval as a score", async () => {
    vi.mocked(axios.post).mockResolvedValue({ data: { status: true } });
    listEvals([listed({ output_type: "score", choices: null })]);
    state.query = loaded(
      explanation({
        request: {
          ...explanation().request,
          metric: { type: "eval_metric", id: EVAL_ID, output: "SCORE" },
        },
        result: { change: withChange({ direction: "up", delta: 5 }) },
      }),
    );
    renderPage();
    create(await openAlert("Alert if reversed"));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post.mock.calls[0][1]).not.toHaveProperty(
      "threshold_metric_value",
    );
  });

  it.each([
    ["its labels have no Passed", [listed({ choices: ["Pass", "Fail"] })]],
    ["it has no labels", [listed({ choices: [] })]],
    // Alerts lists only the outputs it reads.
    ["Alerts does not list it", []],
  ])(
    "offers no pass-rate alert when %s, as Alerts would refuse it",
    async (_label, evals) => {
      listEvals(evals);
      renderPage();
      openMenu();
      await settle();
      expect(
        screen.getByRole("menuitem", { name: "Mark a change" }),
      ).toBeInTheDocument();
      expect(alertItems()).toHaveLength(0);
    },
  );

  it("offers it only from a list read since the menu opened, not one cached before", async () => {
    renderPage();
    openMenu();
    await screen.findByRole("menuitem", { name: "Alert on repeat" });
    await closeMenu();

    // The eval's labels changed since; the next read is still on its way.
    const held = {};
    vi.mocked(axios.get).mockImplementation((url) =>
      url === EVALS_URL
        ? new Promise((resolve, reject) => {
            held.reject = reject;
          })
        : Promise.resolve({ data: { status: true, result: null } }),
    );
    openMenu();
    await waitFor(() => expect(evalReads()).toHaveLength(2));
    expect(
      screen.getByRole("menuitem", { name: "Mark a change" }),
    ).toBeInTheDocument();
    expect(alertItems()).toHaveLength(0);

    // That read fails: the list read before still offers nothing.
    await act(async () => {
      held.reject({ statusCode: 503 });
    });
    await settle(2);
    expect(alertItems()).toHaveLength(0);
  });

  it("offers no alert while the eval list cannot be read", async () => {
    vi.mocked(axios.get).mockRejectedValue({ statusCode: 503 });
    renderPage();
    openMenu();
    await settle();
    expect(alertItems()).toHaveLength(0);
  });

  it("offers no alert for p95 latency, which Alerts watches only as an average", () => {
    // An hour where 2 calls in 20 take 5 s has a p95 far above the range's
    // 1,240 ms edge and an average of 860 ms under it, so an average alert
    // at that edge would stay silent through it (see whyAlerts.test).
    state.query = loaded(
      withMetric(
        { type: "system_metric", id: "latency_p95" },
        noiseResult({ lo: 800, hi: 1240 }),
      ),
    );
    renderPage();
    openMenu();
    expect(
      screen.getByRole("menuitem", { name: "Mark a change" }),
    ).toBeInTheDocument();
    expect(alertItems()).toHaveLength(0);
    expect(evalReads()).toHaveLength(0);
  });

  // Alerts' daily cost reads the project's spend over the last 24 hours, so
  // a day's normal range is watched with no eval list. An hour's range has
  // no 24-hour equivalent, so it offers none.
  it("offers a cost alert outside the normal range on the last 24 hours' spend", async () => {
    vi.mocked(axios.post).mockResolvedValue({ data: { status: true } });
    const cost = withMetric(
      { type: "system_metric", id: "cost" },
      noiseResult({ lo: 300, hi: 544.56 }),
    );
    state.query = loaded(cost);
    const { unmount } = renderPage();
    openMenu();
    expect(
      screen.getByRole("menuitem", { name: "Mark a change" }),
    ).toBeInTheDocument();
    expect(alertItems()).toHaveLength(0);
    unmount();

    state.query = loaded({
      ...cost,
      request: {
        ...cost.request,
        window: { ...cost.request.window, bucket: "day" },
      },
    });
    renderPage();
    const drawer = await openAlert("Alert outside range");
    expect(evalReads()).toHaveLength(0);
    expect(within(drawer).getByTestId("why-alert-name")).toHaveTextContent(
      "Cost above $544.56 a day",
    );
    const checked = within(drawer).getByText(
      "Checked every hour, on the last 24 hours",
    );
    expect(countWords(checked.textContent)).toBeLessThanOrEqual(8);
    expect(within(drawer).queryByRole("textbox")).toBeNull();
    create(drawer);
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post).toHaveBeenCalledWith("/tracer/user-alerts/", {
      name: "Cost above $544.56 a day",
      project: "p1",
      metric_type: "daily_cost",
      threshold_type: "static",
      threshold_operator: "greater_than",
      critical_threshold_value: 544.56,
      alert_frequency: 60,
      filters: {},
    });
    await waitFor(() => expect(toasts("success")).toHaveLength(1));
    expect(toasts("success")[0][0]).toBe(
      "Alert created: Cost above $544.56 a day",
    );
  });

  it("keeps the drawer open and says why when the create fails, with no success toast", async () => {
    vi.mocked(axios.post).mockRejectedValue({
      statusCode: 400,
      result: "An alert with this name already exists in this project.",
    });
    renderPage();
    const drawer = await openAlert("Alert on repeat");
    create(drawer);
    await waitFor(() => expect(toasts("error")).toHaveLength(1));
    expect(toasts("success")).toHaveLength(0);
    expect(
      screen.getByRole("dialog", { name: "Alert on repeat" }),
    ).toBeInTheDocument();
    await waitFor(() => expect(createButton(drawer)).toBeEnabled());
  });

  it("adds no second toast when the plan's limit already raised one", async () => {
    vi.mocked(axios.post).mockRejectedValue({
      statusCode: 402,
      upgrade_required: true,
    });
    renderPage();
    const button = createButton(await openAlert("Alert on repeat"));
    fireEvent.click(button);
    expect(button).toBeDisabled();
    // Settled: the request has failed and the form is usable again.
    await waitFor(() => expect(button).toBeEnabled());
    expect(axios.post).toHaveBeenCalledTimes(1);
    expect(toasts("error")).toHaveLength(0);
    expect(toasts("success")).toHaveLength(0);
  });

  it("closes on Cancel without creating anything", async () => {
    renderPage();
    const drawer = await openAlert("Alert on repeat");
    fireEvent.click(within(drawer).getByRole("button", { name: "Cancel" }));
    await closed("Alert on repeat");
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("leaves a drawer opened again open when the earlier create answers late", async () => {
    const held = {};
    vi.mocked(axios.post).mockReturnValueOnce(
      new Promise((resolve) => {
        held.resolve = resolve;
      }),
    );
    renderPage();
    const first = await openAlert("Alert on repeat");
    create(first);
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    fireEvent.click(within(first).getByRole("button", { name: "Cancel" }));
    await closed("Alert on repeat");

    const second = await openAlert("Alert on repeat");
    expect(createButton(second)).toBeEnabled();
    await act(async () => {
      held.resolve({ data: { status: true } });
    });
    await waitFor(() => expect(toasts("success")).toHaveLength(1));
    // The first alert was made, so it is still confirmed.
    expect(toasts("success")).toHaveLength(1);
    expect(
      screen.getByRole("dialog", { name: "Alert on repeat" }),
    ).toBeInTheDocument();
    expect(createButton(second)).toBeEnabled();
  });

  // Cost has Alerts' daily cost: a rise is watched for a repeat once it has
  // recovered, and not while it still stands, when the alert would fire at
  // once.
  it("offers a repeat of a rise in cost only once it has recovered", async () => {
    const cost = { type: "system_metric", id: "cost" };
    const change = withChange({ direction: "up", delta: 4 });
    state.query = loaded(withMetric(cost, { change }));
    const { unmount } = renderPage();
    openMenu();
    expect(
      screen.getByRole("menuitem", { name: "Mark a change" }),
    ).toBeInTheDocument();
    expect(alertItems()).toHaveLength(0);
    unmount();

    state.query = loaded({
      ...withMetric(cost, { change }),
      truth_status: "recovered",
    });
    renderPage();
    const drawer = await openAlert("Alert on repeat");
    expect(within(drawer).getByTestId("why-alert-name")).toHaveTextContent(
      "Cost averaging above $96 an hour",
    );
    expect(evalReads()).toHaveLength(0);
  });

  it.each([
    ["error rate", { type: "system_metric", id: "error_rate" }],
    ["span count", { type: "system_metric", id: "span_count" }],
  ])("offers no alert for %s, which no alert type watches", (_, metric) => {
    const change = withChange({ direction: "up", delta: 4 });
    state.query = loaded(withMetric(metric, { change }));
    renderPage();
    openMenu();
    expect(
      screen.getByRole("menuitem", { name: "Mark a change" }),
    ).toBeInTheDocument();
    expect(alertItems()).toHaveLength(0);
    expect(evalReads()).toHaveLength(0);
  });

  it("offers no repeat alert while the drop has not recovered", () => {
    state.query = loaded(explanation());
    renderPage();
    openMenu();
    expect(alertItems()).toHaveLength(0);
    expect(evalReads()).toHaveLength(0);
  });

  it("offers no alert to a Viewer", () => {
    renderPage({ role: "Viewer" });
    openMenu();
    expect(alertItems()).toHaveLength(0);
    expect(evalReads()).toHaveLength(0);
  });

  it("offers it to a Member", async () => {
    renderPage({ role: "Member" });
    openMenu();
    await screen.findByRole("menuitem", { name: "Alert on repeat" });
    expect(alertItems().map((item) => item.textContent)).toEqual([
      "Alert on repeat",
    ]);
  });

  it("keeps the menu item and the drawer's words within the budget", async () => {
    renderPage();
    openMenu();
    await screen.findByRole("menuitem", { name: "Alert on repeat" });
    for (const item of alertItems()) {
      expect(countWords(item.textContent)).toBeLessThanOrEqual(3);
    }
    fireEvent.click(screen.getByRole("menuitem", { name: "Alert on repeat" }));
    const drawer = screen.getByRole("dialog", { name: "Alert on repeat" });
    expect(
      countWords(within(drawer).getByRole("heading").textContent),
    ).toBeLessThanOrEqual(6);
    expect(
      countWords(within(drawer).getByTestId("why-alert-name").textContent),
    ).toBeLessThanOrEqual(8);
    for (const line of Object.values(CHECKED_EVERY)) {
      expect(countWords(line)).toBeLessThanOrEqual(8);
    }
    for (const button of within(drawer).getAllByRole("button")) {
      expect(countWords(button.textContent)).toBeLessThanOrEqual(3);
    }
    // The page keeps one primary button; the drawer has its own.
    expect(
      within(drawer).getAllByRole("button", { name: "Create alert" }),
    ).toHaveLength(1);
  });

  it("is not there with the flag off", () => {
    setWhyExplainerOverride(false);
    renderPage();
    expect(screen.getByText("not found page")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "More actions" })).toBeNull();
  });
});

describe("A topic's alert from its explanation", () => {
  const TOPIC_ID = "5b1e7c2a-0000-4000-8000-0000000000a1";
  const TOPIC_ALERTS = "/tracer/topics/alerts/";
  const NAME = "Resolution rate on Refund status drops 10+ points";

  // A live topic's daily resolution rate that dropped and has recovered
  // since, so a repeat can be watched for whatever the day.
  const topicExplanation = () => {
    const base = explanation();
    const metric = {
      type: "topic_measure",
      id: "resolution_rate",
      topic_id: TOPIC_ID,
      lens: "want",
      name: "Refund status",
      unit: "sessions",
      higher_is_better: true,
      measure_label: "Resolution rate",
    };
    return explanation({
      metric,
      truth_status: "recovered",
      request: {
        ...base.request,
        metric,
        label: "Resolution rate",
        window: { ...base.request.window, bucket: "day" },
      },
    });
  };

  function listTopicAlerts(alerts) {
    vi.mocked(axios.get).mockImplementation(async (url) =>
      url === TOPIC_ALERTS
        ? { data: { status: true, result: { alerts } } }
        : { data: { status: true, result: null } },
    );
  }

  const topicReads = () =>
    vi.mocked(axios.get).mock.calls.filter(([url]) => url === TOPIC_ALERTS);

  beforeEach(() => {
    state.query = loaded(topicExplanation());
    listTopicAlerts([]);
    vi.mocked(axios.post).mockResolvedValue({
      data: { status: true, result: { alert: { id: "a1" } } },
    });
  });

  it("creates Topics' own drop alert, sent to the email given", async () => {
    renderPage({ user: { email: "ana@example.com" } });
    const drawer = await openAlert("Alert on repeat");
    // No eval list: a topic's alert is Topics' own.
    expect(evalReads()).toHaveLength(0);
    expect(within(drawer).getByTestId("why-alert-name")).toHaveTextContent(
      NAME,
    );
    expect(
      within(drawer).getByText("Checked every hour, on the last 24 hours"),
    ).toBeInTheDocument();
    const email = await within(drawer).findByRole("textbox", {
      name: /Email recipient/,
    });
    expect(email).toHaveValue("ana@example.com");
    expect(topicReads()[0][1]).toMatchObject({
      params: { project_id: "p1", topic_id: TOPIC_ID },
    });
    create(drawer);

    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post).toHaveBeenCalledWith(TOPIC_ALERTS, {
      project_id: "p1",
      topic_id: TOPIC_ID,
      lens: "want",
      kind: "measure_drop_points",
      measure: "resolution_rate",
      threshold: 0.1,
      name: NAME,
      emails: ["ana@example.com"],
    });
    await waitFor(() => expect(toasts("success")).toHaveLength(1));
    expect(toasts("success")[0][0]).toBe(`Alert created: ${NAME}`);
    await closed("Alert on repeat");
  });

  it("confirms and closes on the save, not once the lists refresh", async () => {
    renderPage({ user: { email: "ana@example.com" } });
    const drawer = await openAlert("Alert on repeat");
    await within(drawer).findByRole("textbox", { name: /Email recipient/ });
    // Every read after the save hangs, as a slow refresh would.
    vi.mocked(axios.get).mockImplementation(() => new Promise(() => {}));
    create(drawer);
    await waitFor(() => expect(toasts("success")).toHaveLength(1));
    expect(toasts("success")[0][0]).toBe(`Alert created: ${NAME}`);
    await closed("Alert on repeat");
  });

  it("asks for an email before creating one", async () => {
    renderPage();
    const drawer = await openAlert("Alert on repeat");
    const email = await within(drawer).findByRole("textbox", {
      name: /Email recipient/,
    });
    expect(createButton(drawer)).toBeDisabled();
    fireEvent.change(email, { target: { value: "ops@example.com" } });
    expect(createButton(drawer)).toBeEnabled();
  });

  it("says it changes the topic's alert already watching a drop, and keeps where it sends", async () => {
    listTopicAlerts([
      {
        id: "old",
        name: "Topic · Refund status · resolution rate drops 5 points",
        topic_id: TOPIC_ID,
        lens: "want",
        kind: "measure_drop_points",
        measure: "resolution_rate",
      },
    ]);
    renderPage({ user: { email: "ana@example.com" } });
    const drawer = await openAlert("Alert on repeat");
    const replaces = await within(drawer).findByTestId("why-alert-replaces");
    expect(replaces).toHaveTextContent(
      "Topic · Refund status · resolution rate drops 5 points",
    );
    expect(within(drawer).queryByRole("textbox")).toBeNull();
    fireEvent.click(
      within(drawer).getByRole("button", { name: "Update alert" }),
    );
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post.mock.calls[0][1]).not.toHaveProperty("emails");
    await waitFor(() => expect(toasts("success")).toHaveLength(1));
    expect(toasts("success")[0][0]).toBe(`Alert updated: ${NAME}`);
  });

  it("creates a new alert, with its own recipient, when the same condition watches another measure", async () => {
    listTopicAlerts([
      {
        id: "other-measure",
        name: "Topic · Refund status · satisfied share drops 5 points",
        topic_id: TOPIC_ID,
        lens: "want",
        kind: "measure_drop_points",
        measure: "satisfied_share",
      },
    ]);
    renderPage({ user: { email: "ana@example.com" } });
    const drawer = await openAlert("Alert on repeat");
    await within(drawer).findByRole("textbox", { name: /Email recipient/ });
    expect(within(drawer).queryByTestId("why-alert-replaces")).toBeNull();
    fireEvent.click(createButton(drawer));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post.mock.calls[0][1]).toMatchObject({
      measure: "resolution_rate",
      emails: ["ana@example.com"],
    });
    await waitFor(() => expect(toasts("success")).toHaveLength(1));
    expect(toasts("success")[0][0]).toBe(`Alert created: ${NAME}`);
  });
});
