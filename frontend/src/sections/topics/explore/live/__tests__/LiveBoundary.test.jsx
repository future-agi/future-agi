import React from "react";
import { beforeEach, describe, it, expect, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, useLocation } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import LiveBoundary from "../LiveBoundary";
import LiveSettings from "../LiveSettings";
import TopicRowMenu from "../../TopicRowMenu";
import { readLiveTopics } from "../liveApi";

const state = vi.hoisted(() => ({
  reports: [],
  canWrite: true,
  config: null,
  get: vi.fn(),
  put: vi.fn(),
  post: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: state.get, put: state.put, post: state.post },
  readQuery: vi.fn(),
}));
vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => state.canWrite,
}));
// The environments read sits in the Simulate API module, which loads the
// whole generated schema file; the dashboard here only needs its answer.
vi.mock("../../topic/loop/useLoopSteps", () => ({
  useSimulateReady: () => true,
}));
vi.mock("src/sections/projects/Insights/insightsApi", () => ({
  useInsightsConfigs: () => ({ data: state.reports, isSuccess: true }),
}));
vi.mock("../../topicsApi", () => ({
  useTopicSources: () => ({ sources: {} }),
}));
vi.mock("../../../why/whyList", () => ({
  useWhyInTopics: () => ({ on: true }),
}));
vi.mock("src/sections/projects/LLMTracing/TraceFilterPanel", () => ({
  useTraceFilterProperties: () => ({ data: [] }),
  PropertyPicker: () => null,
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));

const theme = createTheme({ palette: palette("light"), typography });
const ok = (result) => Promise.resolve({ data: { status: true, result } });
function LocationProbe() {
  const { pathname, search } = useLocation();
  return <output data-testid="location">{`${pathname}${search}`}</output>;
}
const location = () => screen.getByTestId("location").textContent;
// Whether Topics was turned on: the enable call, not a preview's.
const enabled = () =>
  state.post.mock.calls.some(([url]) => url.endsWith("/setup/enable/"));
const setup = (entry = "/", preview = null) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, retryDelay: 0 } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[entry]}>
          <LiveBoundary projectId="one" preview={preview}>
            <div>Saved report data</div>
          </LiveBoundary>
          <LocationProbe />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
};
beforeEach(() => {
  state.reports = [];
  state.canWrite = true;
  state.config = {
    project_id: "one",
    status: "off",
    reading_mode: "basic",
    coverage_rate: 1,
    readiness_s: 600,
  };
  state.get.mockReset().mockImplementation((url) =>
    url.endsWith("/pricing/")
      ? ok({
          billed: true,
          per_1k: { topics: { fast: 4 } },
          cap: { used: 12 },
        })
      : ok(state.config),
  );
  state.post
    .mockReset()
    .mockResolvedValue({ data: { result: { status: "backfilling" } } });
  state.put
    .mockReset()
    .mockImplementation((url, body) => ok({ ...state.config, ...body }));
});
describe("Topics first visit", () => {
  it("requires an explicit switch if live processing was disabled after filtering", async () => {
    state.reports = [{ unit: "sessions", lens: "usage" }];
    setup("/?cohort=expired");
    expect(await screen.findByText(/Live selection unavailable/)).toBeVisible();
    expect(screen.queryByText("Saved report data")).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Open saved reports" }),
    ).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    // Not set up: the first-time page, as the design opens Topics.
    expect(
      await screen.findByText("What users want, where your AI falls short."),
    ).toBeVisible();
  });
  // Changed with the design: a project that is not set up opens on the
  // setup page even when it has a saved report (reports live under
  // Reports); before, it kept the report's view.
  it("opens a project that is not set up on setup, though it has a report", async () => {
    state.reports = [{ unit: "sessions", lens: "usage" }];
    setup();
    expect(
      await screen.findByRole("button", { name: "Set up Topics" }),
    ).toBeVisible();
    expect(screen.queryByText("Saved report data")).toBeNull();
  });
  it("keeps a report's view for a link that names its grouping", async () => {
    state.reports = [{ unit: "sessions", lens: "usage" }];
    setup("/?lens=usage");
    expect(await screen.findByText("Saved report data")).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Set up live Topics" }),
    ).toBeVisible();
    expect(screen.queryByText("Saved reports")).toBeNull();
    expect(
      screen.queryByRole("button", { name: "View live Topics" }),
    ).toBeNull();
  });
  it("shows a viewer the setup page's note, and a report's view no setup button", async () => {
    state.canWrite = false;
    state.reports = [{ unit: "sessions", lens: "usage" }];
    const view = setup();
    expect(await screen.findByText(/Ask an admin/)).toBeVisible();
    expect(screen.queryByText("Saved report data")).toBeNull();
    view.unmount();
    setup("/?lens=usage");
    expect(await screen.findByText("Saved report data")).toBeVisible();
    expect(
      screen.queryByRole("button", { name: "Set up live Topics" }),
    ).toBeNull();
  });
  // The design's first screen has one action, Set up Topics: no Run report.
  it("offers Set up Topics as the first screen's only action", async () => {
    setup();
    expect(
      await screen.findByRole("button", { name: "Set up Topics" }),
    ).toBeVisible();
    expect(screen.queryByRole("link", { name: "Run report" })).toBeNull();
  });
  it("sets Topics up in three steps and turns it on with Basic, never by itself", async () => {
    setup();
    expect(
      await screen.findByText("What users want, where your AI falls short."),
    ).toBeVisible();
    expect(state.put).not.toHaveBeenCalled();
    expect(enabled()).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Set up Topics" }));
    fireEvent.click(
      screen.getByRole("button", { name: "Next: preview topics" }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Next: turn on" }),
    );
    expect(screen.getByRole("radio", { name: "Basic" })).toBeChecked();
    expect(enabled()).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Turn on" }));
    await waitFor(() =>
      expect(state.post).toHaveBeenCalledWith("/tracer/topics/setup/enable/", {
        project_id: "one",
        confirm: true,
      }),
    );
    expect(state.put).toHaveBeenCalledWith("/tracer/topics/config/", {
      project_id: "one",
      reading_mode: "basic",
    });
  });
  it("preserves an existing report and requires an explicit assisted model choice", async () => {
    state.reports = [{ unit: "sessions", lens: "usage" }];
    setup("/?lens=usage");
    expect(await screen.findByText("Saved report data")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Set up live Topics" }));
    fireEvent.click(screen.getByRole("radio", { name: "AI-assisted" }));
    // 4 of the server's credits of $0.01.
    expect(await screen.findByText(/\$0\.04 \/ 1,000/)).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Preview sample" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Turn on Topics" }),
    ).toBeDisabled();
    expect(state.post).not.toHaveBeenCalled();
  });
  // The server reads a preview's sample as the saved settings say: unsaved,
  // a sample confirmed as AI-assisted was read without the model.
  it("saves what is on screen before it asks for a sample", async () => {
    const calls = [];
    state.put.mockImplementation((url, body) => {
      calls.push(["put", body.reading_mode, body.redact_pii]);
      state.config = { ...state.config, ...body, project_id: "one" };
      return ok(state.config);
    });
    state.post.mockImplementation((url) => {
      calls.push(["post", url]);
      return ok({ preview_id: "preview-1" });
    });
    state.reports = [{ unit: "sessions", lens: "usage" }];
    setup("/?lens=usage");
    fireEvent.click(
      await screen.findByRole("button", { name: "Set up live Topics" }),
    );
    fireEvent.click(screen.getByRole("radio", { name: "AI-assisted" }));
    fireEvent.click(
      await screen.findByRole("checkbox", { name: /use AI credits/ }),
    );
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Preview sample" }),
      ).toBeEnabled(),
    );
    fireEvent.click(screen.getByRole("button", { name: "Preview sample" }));
    await waitFor(() =>
      expect(calls).toEqual([
        ["put", "model", true],
        ["post", "/tracer/topics/setup/preview/"],
      ]),
    );
  });
  it("does not enable when the backend ignores the requested mode", async () => {
    state.put.mockImplementation(() =>
      ok({ ...state.config, reading_mode: "model" }),
    );
    setup();
    fireEvent.click(
      await screen.findByRole("button", { name: "Set up Topics" }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Next: preview topics" }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Next: turn on" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Turn on" }));
    expect(
      await screen.findByText(/Reading mode was not confirmed/),
    ).toBeVisible();
    expect(enabled()).toBe(false);
  });
  it("leaves disabled deployments on saved reports", async () => {
    state.get.mockRejectedValue({ statusCode: 404 });
    setup();
    expect(await screen.findByText("Saved report data")).toBeVisible();
    expect(screen.queryByText("Set up live Topics")).toBeNull();
  });
  // ?state= on a live project previews live Topics' own states, never the
  // report-based view with its Run report.
  it("previews live Topics' own empty, loading and error states", async () => {
    state.config = { ...state.config, status: "live" };
    const view = setup("/?state=empty", "empty");
    // The setup page, read-only even for an admin: nothing in a preview
    // reads a sample or changes the project's Topics.
    expect(await screen.findByText(/Ask an admin/)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Set up Topics" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Turn on" })).toBeNull();
    expect(screen.queryByText("Saved report data")).toBeNull();
    expect(screen.queryByText("Run report")).toBeNull();
    expect(state.post).not.toHaveBeenCalled();
    expect(state.put).not.toHaveBeenCalled();
    view.unmount();
    setup("/?state=loading", "loading");
    expect(screen.getByLabelText("Loading live Topics")).toBeInTheDocument();
    cleanup();
    setup("/?state=error", "error");
    expect(screen.getByText("Live Topics unavailable")).toBeVisible();
    expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();
  });
  it("keeps a viewer out of setup and shows no fabricated sample", async () => {
    state.canWrite = false;
    setup();
    expect(await screen.findByText(/Ask an admin/)).toBeVisible();
    expect(screen.queryByText("Run report")).toBeNull();
    expect(screen.queryByText("Set up live Topics")).toBeNull();
    expect(state.post).not.toHaveBeenCalled();
  });
  // The hub's "How Topics counts" links here with ?settings=1.
  it("opens Settings once from ?settings=1 and takes it out of the URL", async () => {
    state.reports = [{ unit: "sessions", lens: "usage" }];
    setup("/?lens=want&settings=1");
    expect(
      await screen.findByRole("dialog", { name: "Live Topics" }),
    ).toBeVisible();
    await waitFor(() => expect(location()).toBe("/?lens=want"));
    expect(state.post).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(screen.queryByRole("dialog", { name: "Live Topics" })).toBeNull(),
    );
    // Closed, it stays closed: the link opened it once.
    expect(await screen.findByText("Saved report data")).toBeVisible();
    expect(screen.queryByRole("dialog", { name: "Live Topics" })).toBeNull();
  });
  it("ignores ?settings=1 for a viewer", async () => {
    state.canWrite = false;
    state.reports = [{ unit: "sessions", lens: "usage" }];
    setup("/?lens=usage&settings=1");
    expect(await screen.findByText("Saved report data")).toBeVisible();
    expect(screen.queryByRole("dialog", { name: "Live Topics" })).toBeNull();
    expect(location()).toBe("/?lens=usage&settings=1");
  });
  it("serializes filters once and routes Explore and Split through generated contracts", async () => {
    const filters = [{ column_id: "provider" }];
    const signal = new AbortController().signal;
    await readLiveTopics(
      "explore",
      { project_id: "one", view: "spend", filters },
      signal,
    );
    expect(state.get).toHaveBeenCalledWith("/tracer/topics/explore/spend/", {
      params: { project_id: "one", filters: JSON.stringify(filters) },
      signal,
    });
    await readLiveTopics("split", { project_id: "one", filters }, signal);
    expect(state.post).toHaveBeenCalledWith(
      "/tracer/topics/split/",
      { project_id: "one", filters },
      { signal },
    );
  });
});

describe("Live Topics workspace", () => {
  it("does not offer a viewer an action menu whose target is write-only", () => {
    state.canWrite = false;
    render(
      <TopicRowMenu
        live
        topic={{ id: "r1", name: "Refunds", sessions: 1 }}
        onOpen={vi.fn()}
        onCheck={vi.fn()}
        onExplain={vi.fn()}
      />,
    );
    expect(screen.queryByRole("button")).toBeNull();
  });
  const measure = {
    id: "error_share",
    unit: "pct",
    label: "Hit an error",
    higher_is_better: false,
  };
  const row = {
    id: "refunds",
    lens: "want",
    name: "Refunds",
    sessions: 508,
    users: 11,
    measure: { value: 0.2, previous: 0.1, delta: 0.1 },
    outcomes: { resolved: 0, unclear: 508 },
    sparkline: [
      { date: "2026-11-01", value: 45 },
      { date: "2026-11-02", value: 47 },
    ],
  };
  // A live project with one topic. Only the reads the page needs answer;
  // any other read fails the test.
  const serveLive = (patch = {}) => {
    state.config = {
      ...state.config,
      status: "live",
      enabled: true,
      lenses: [
        { id: "want", name: "What users want" },
        { id: "did", map_only: true },
      ],
      coverage: { sessions_sorted: 508, sessions_total: 1200 },
      ...patch,
    };
    state.get.mockImplementation((path) => {
      if (path.endsWith("/measures/"))
        return ok({
          groups: [
            {
              items: [
                { id: "resolution_rate", label: "Resolution rate" },
                measure,
              ],
            },
          ],
        });
      // The read counts the same week the coverage sorted; the status line
      // reads the read's own total.
      if (path.endsWith("/overview/"))
        return ok({
          topics: [row],
          measure,
          totals: { sessions: state.config.coverage?.sessions_sorted ?? 508 },
        });
      if (path.endsWith("/changes/")) return ok({ cards: [] });
      if (path.endsWith("/config/")) return ok(state.config);
      if (path.endsWith("/review/")) return ok({ items: [] });
      if (path.endsWith("/pricing/"))
        return ok({ billed: false, per_1k: { topics: {} }, cap: {} });
      if (path.endsWith("/edits/")) return ok({ version: 2, edits: [] });
      if (path.endsWith("/alerts/")) return ok({ alerts: [] });
      throw new Error("Unexpected eager request " + path);
    });
  };
  // The last batch was read without a model (none answered), while the saved
  // choice is AI-assisted: saving another setting must not turn that off.
  it("keeps the saved reading choice when the last sessions were read basic", async () => {
    serveLive({ reading_mode: "basic", basic_only: false });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, retryDelay: 0 } },
    });
    render(
      <QueryClientProvider client={client}>
        <ThemeProvider theme={theme}>
          <LiveSettings projectId="one" config={state.config} onClose={vi.fn()} />
        </ThemeProvider>
      </QueryClientProvider>,
    );
    expect(
      await screen.findByRole("radio", { name: "AI-assisted" }),
    ).toBeChecked();
    fireEvent.change(screen.getByLabelText("Quiet time (minutes)"), {
      target: { value: "5" },
    });
    fireEvent.click(
      screen.getByRole("checkbox", { name: /may charge for model calls/ }),
    );
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Save settings" }),
      ).toBeEnabled(),
    );
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
    await waitFor(() =>
      expect(state.put).toHaveBeenCalledWith(
        "/tracer/topics/config/",
        expect.objectContaining({ reading_mode: "model", readiness_s: 300 }),
      ),
    );
  });
  const ready = () =>
    screen.findByRole(
      "button",
      { name: "View: Session bars" },
      { timeout: 8000 },
    );
  const MORE = { name: "More topic actions" };
  const openMenu = () => fireEvent.click(screen.getByRole("button", MORE));
  // Each item by its name: an item with a line under it is named by its
  // label alone.
  const itemName = (item) =>
    item.getAttribute("aria-label") ?? item.textContent;
  const menuItems = () => screen.getAllByRole("menuitem").map(itemName);
  const gone = (name) =>
    expect(screen.queryByRole("button", { name })).toBeNull();
  it("keeps report data out of a live project and fetches expensive views only on selection", async () => {
    serveLive();
    setup();
    expect(
      await screen.findByRole(
        "button",
        { name: "View: Session bars" },
        { timeout: 8000 },
      ),
    ).toBeVisible();
    expect(
      await screen.findByRole("button", { name: "Measure: Hit an error" }),
    ).toBeVisible();
    expect(
      await screen.findByRole("heading", { name: "Refunds" }),
    ).toBeVisible();
    expect(
      screen.getByRole("link", { name: /^Refunds/ }).getAttribute("href"),
    ).toContain("source=live");
    expect(screen.queryByText("Saved report data")).toBeNull();
    expect(screen.queryByText("Resolved")).toBeNull();
    // Basic error counts are already on the overview. No second, costly
    // change-analysis read is needed to select the most affected subject.
    expect(
      state.get.mock.calls.some(([url]) => url.endsWith("/changes/")),
    ).toBe(false);
    // The changes pill beside the live status first asks the app's
    // capabilities whether the explainer is licensed, and only then reads
    // the cached count of the two weeks' changes (a summary, not a view).
    // Nothing here grants it, so no count is read.
    expect(new Set(state.get.mock.calls.map(([url]) => url))).toEqual(
      new Set([
        "/tracer/topics/config/",
        "/tracer/topics/overview/",
        "/tracer/topics/measures/",
        "/api/capabilities/",
      ]),
    );
    expect(state.post).not.toHaveBeenCalled();
    // Topics on a live project is the live view only: no switch to the
    // saved reports, which sit under the Reports tab.
    gone("Saved reports");
    gone("View live Topics");
  });
  it("ignores a saved-reports link on a live project", async () => {
    serveLive();
    setup("/?source=report");
    expect(await ready()).toBeVisible();
    expect(screen.queryByText("Saved report data")).toBeNull();
  });
  it("shows the status as one quiet line with its detail in a tooltip", async () => {
    serveLive();
    setup();
    await ready();
    expect(screen.getByTestId("topics-status")).toHaveTextContent(
      /^508 sessions · 692 not read$/,
    );
    expect(screen.getByTestId("topics-status")).toHaveAccessibleDescription(
      /^Live: 508 of 1,200 sessions this week counted\. Counts update about every 10 minutes; new topics are proposed once a night and wait for your review\. · .*Basic/,
    );
    // The old status row and its buttons are gone.
    gone("Refresh topics");
    gone("Topics settings");
    gone("Review suggestions");
  });
  it("says that a model adds topics at night by itself", async () => {
    serveLive({
      reading_mode: "model",
      lenses: [{ id: "want", name: "What users want" }],
    });
    setup();
    expect(
      await screen.findByTestId("topics-status", {}, { timeout: 8000 }),
    ).toHaveAccessibleDescription(
      /every 10 minutes; at night topics are added while many sessions are in none, and a single group that grows waits for your review\. · /,
    );
  });
  it("shortens a large session count", async () => {
    serveLive({
      coverage: { sessions_sorted: 184000, sessions_total: 184000 },
    });
    setup();
    await ready();
    expect(screen.getByTestId("topics-status")).toHaveTextContent(
      /^184k sessions$/,
    );
  });
  it("holds New topics, Edit topics, Settings, Alerts, Export CSV and Copy API call in one ⋯ menu", async () => {
    serveLive();
    setup();
    await ready();
    // Export needs the topics on screen.
    await screen.findAllByRole("link", { name: /^Refunds/ });
    expect(screen.getAllByRole("button", MORE)).toHaveLength(1);
    openMenu();
    // Each with what it does under its name; the design's ⋯ also copies the
    // list's API call. It has no Refresh: the page reads again on its own.
    expect(menuItems()).toEqual([
      "New topics",
      "Edit topics",
      "Settings",
      "Alerts",
      "Export CSV",
      "Copy API call",
    ]);
    // Each opens with a line saying what it is for.
    expect(
      screen.getByRole("menuitem", { name: "Settings" }),
    ).toHaveTextContent("What to read, coverage, groupings, privacy");
    expect(
      screen.getByRole("menuitem", { name: /^Export CSV/ }),
    ).not.toHaveAttribute("aria-disabled", "true");
    expect(
      screen.getByRole("menuitem", { name: /^Copy API call/ }),
    ).not.toHaveAttribute("aria-disabled", "true");
    // An item is named by its label alone; its line describes it.
    expect(
      screen.getByRole("menuitem", { name: "Export CSV" }),
    ).toHaveAccessibleDescription("This grouping, with the current measure");
    expect(screen.queryByRole("menuitem", { name: "Refresh" })).toBeNull();
  });
  it("opens the review of new topics from the ⋯ menu, with its count", async () => {
    serveLive({ review_count: 3 });
    setup();
    await ready();
    openMenu();
    const review = screen.getByRole("menuitem", { name: /^New topics/ });
    expect(review).toHaveTextContent("3");
    fireEvent.click(review);
    expect(
      await screen.findByRole("dialog", { name: "Review new topics (0)" }),
    ).toBeVisible();
    expect(await screen.findByText("All caught up")).toBeVisible();
  });
  it("opens Settings from the ⋯ menu", async () => {
    serveLive();
    setup();
    await ready();
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: /^Settings/ }));
    expect(
      await screen.findByRole("dialog", { name: "Topics settings" }),
    ).toBeVisible();
    expect(screen.getByText("Coverage and cost")).toBeVisible();
    expect(
      screen.getByRole("checkbox", { name: "Redact personal data" }),
    ).not.toBeChecked();
  });
  // The base re-read the live page's overview and alerts once Topics was
  // off, and each answered 409: the page goes to setup with no such read.
  it("turns Topics off without the live page reading again", async () => {
    serveLive();
    setup();
    await ready();
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: /^Settings/ }));
    const drawer = await screen.findByRole("dialog", {
      name: "Topics settings",
    });
    fireEvent.click(
      within(drawer).getByRole("checkbox", { name: "Topics for this project" }),
    );
    state.post.mockImplementation((url) => {
      if (url.endsWith("/setup/disable/")) {
        state.config = { ...state.config, status: "off", enabled: false };
        return ok({ status: "off" });
      }
      return ok({ status: "running" });
    });
    const before = state.get.mock.calls.length;
    fireEvent.click(
      within(drawer).getByRole("button", { name: /Turn off Topics/ }),
    );
    expect(
      await screen.findByText("What users want, where your AI falls short."),
    ).toBeVisible();
    const after = state.get.mock.calls.slice(before).map(([url]) => url);
    const reread = after.filter((url) => /\/(overview|alerts)\/$/.test(url));
    expect(reread).toEqual([]);
  });
  // The design's Alerts toast passes section "alerts": Change in Settings
  // opens Settings at its Alerts section, not at the top.
  it("opens Settings at Alerts from the ⋯ menu's Alerts toast", async () => {
    serveLive();
    setup();
    await ready();
    vi.mocked(enqueueSnackbar).mockClear();
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: /^Alerts/ }));
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalled());
    const [text, options] = vi.mocked(enqueueSnackbar).mock.calls.at(-1);
    expect(text).toMatch(/^No Topics alerts are on/);
    render(options.action("k1"));
    fireEvent.click(screen.getByRole("button", { name: "Change in Settings" }));
    expect(
      await screen.findByRole("dialog", { name: "Topics settings" }),
    ).toBeVisible();
    const heading = document.getElementById("settings-alerts");
    await waitFor(() => expect(heading).toHaveFocus());
  });
  it("turns the list into Edit topics from the ⋯ menu, and leaves it on Done", async () => {
    serveLive();
    setup();
    await ready();
    await screen.findAllByRole("link", { name: /^Refunds/ });
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Edit topics" }));
    expect(
      await screen.findByRole("region", { name: "Edit topics" }),
    ).toBeVisible();
    expect(screen.getByText("Editing What users want")).toBeVisible();
    expect(
      screen.getByRole("checkbox", { name: "Select Refunds" }),
    ).toBeInTheDocument();
    // In edit mode a row selects; it no longer opens the topic.
    expect(screen.queryByRole("link", { name: /^Refunds/ })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(
      await screen.findAllByRole("link", { name: /^Refunds/ }),
    ).not.toHaveLength(0);
    expect(screen.queryByRole("region", { name: "Edit topics" })).toBeNull();
  });
  it("says that turning Topics off does not remove what was sorted", async () => {
    serveLive();
    setup();
    await ready();
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Settings" }));
    const drawer = await screen.findByRole("dialog", {
      name: "Topics settings",
    });
    fireEvent.click(
      within(drawer).getByRole("checkbox", { name: "Topics for this project" }),
    );
    expect(
      within(drawer).getByText(
        /Nothing more is read; what was sorted is kept\.$/,
      ),
    ).toBeInTheDocument();
    expect(state.post).not.toHaveBeenCalled();
  });
  it("leaves Settings out of a viewer's ⋯ menu", async () => {
    state.canWrite = false;
    serveLive();
    setup();
    await ready();
    openMenu();
    expect(menuItems()).toEqual([
      "New topics",
      "Alerts",
      "Export CSV",
      "Copy API call",
    ]);
  });
  it("keeps New topics waiting and says Paused while sorting is paused", async () => {
    serveLive({ status: "paused_credits" });
    setup();
    await ready();
    expect(screen.getByTestId("topics-status")).toHaveTextContent(
      /^Paused · 508 sessions · 692 not read$/,
    );
    expect(screen.getByText(/Sorting paused/)).toBeVisible();
    openMenu();
    expect(
      screen.getByRole("menuitem", { name: /^New topics/ }),
    ).toHaveAttribute("aria-disabled", "true");
  });
  it("offers no saved reports when a live period has no topics", async () => {
    serveLive();
    const served = state.get.getMockImplementation();
    state.get.mockImplementation((path) =>
      path.endsWith("/overview/")
        ? ok({ topics: [], measure, totals: { sessions: 0 } })
        : served(path),
    );
    setup();
    expect(
      await screen.findByText("No topics in this period", undefined, {
        timeout: 8000,
      }),
    ).toBeVisible();
    gone("Open saved reports");
    openMenu();
    expect(
      screen.getByRole("menuitem", { name: /^Export CSV/ }),
    ).toHaveAttribute("aria-disabled", "true");
  });
});

it("waits for the initial sort before mounting any live result requests", async () => {
  state.config = {
    ...state.config,
    status: "backfilling",
    enabled: true,
    lenses: [{ id: "want", name: "What users want" }],
    backfill: { done: 8, total: 50 },
  };
  setup();
  expect(await screen.findByText("Finding your first topics")).toBeVisible();
  expect(
    screen.getByRole("progressbar", { name: "Sorting progress" }),
  ).toHaveAttribute("aria-valuenow", "16");
  expect(screen.queryByText("Could not read live topics")).toBeNull();
  expect(state.get.mock.calls.every(([url]) => url.endsWith("/config/"))).toBe(
    true,
  );
  // A spinner and how far the first sort has got.
  expect(screen.getByTestId("topics-status")).toHaveTextContent(
    /^Sorting 16%$/,
  );
  // The design's words for the first sort, with how far it has got.
  expect(
    screen.getByText(
      "Topics is on. Sorting the last 30 days; this page fills in as it goes.",
    ),
  ).toBeVisible();
  expect(screen.getByTestId("backfill-progress")).toHaveTextContent(
    "Sorting the last 30 days · 16% · 8 of 50 sessions",
  );
  // Group by stays reachable while the first sort runs.
  expect(
    screen.getByRole("button", { name: "Group by: What users want" }),
  ).toBeVisible();
  // Settings works while sorting; New topics waits, and there is nothing to
  // export yet.
  fireEvent.click(screen.getByRole("button", { name: "More topic actions" }));
  const item = (name) => screen.getByRole("menuitem", { name });
  expect(item(/^New topics/)).toHaveAttribute("aria-disabled", "true");
  expect(item(/^Export CSV/)).toHaveAttribute("aria-disabled", "true");
  expect(item(/^Settings/)).not.toHaveAttribute("aria-disabled", "true");
});

// QA: the status said "Sorting 22%" while the line said 23% for the same
// 4,300 of 18,700; all three now round down alike.
it("rounds the first sort's progress the same way everywhere", async () => {
  state.config = {
    ...state.config,
    status: "backfilling",
    enabled: true,
    lenses: [{ id: "want", name: "What users want" }],
    backfill: { done: 4300, total: 18700 },
  };
  setup();
  expect(await screen.findByText("Finding your first topics")).toBeVisible();
  expect(screen.getByTestId("topics-status")).toHaveTextContent(
    /^Sorting 22%$/,
  );
  expect(screen.getByTestId("backfill-progress")).toHaveTextContent(
    "Sorting the last 30 days · 22% · 4,300 of 18,700 sessions",
  );
  expect(
    screen.getByRole("progressbar", { name: "Sorting progress" }),
  ).toHaveAttribute("aria-valuenow", "22");
});
